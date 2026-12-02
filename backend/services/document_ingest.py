from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from fastapi import UploadFile
from sqlalchemy import or_, select
from starlette.concurrency import run_in_threadpool

from backend.db import session_scope
from backend.db.models import DocumentIngestJob
from backend.indexing import pg_store
from backend.indexing.index_pipeline import IndexPipeline
from backend.services.document_service import DocumentUploadError, save_uploaded_document
from backend.services.object_store import get_object_store

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
LEASE_DURATION = timedelta(minutes=15)
REDISPATCH_DELAY = timedelta(minutes=2)


@dataclass(frozen=True)
class IngestClaim:
    id: int
    token: str
    file_name: str
    file_hash: str
    object_key: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ready(now: datetime):
    return or_(
        (DocumentIngestJob.status == "queued") & (DocumentIngestJob.available_at <= now),
        (DocumentIngestJob.status == "running") & (DocumentIngestJob.lease_until <= now),
    )


def _status(job: DocumentIngestJob) -> dict[str, Any]:
    return {
        "task_id": job.id, "filename": job.file_name, "size": job.file_size,
        "status": job.status, "attempts": job.attempts, "error": job.error,
    }


async def queue_upload(file: UploadFile) -> dict[str, Any]:
    with TemporaryDirectory() as directory:
        saved = await save_uploaded_document(file, Path(directory))
        try:
            return await run_in_threadpool(_register_upload, Path(saved["saved_to"]), saved["size"])
        except Exception as exc:
            logger.exception("Could not register document upload")
            raise DocumentUploadError("无法保存入库任务，请稍后重试。", status_code=503) from exc


def _register_upload(path: Path, size: int) -> dict[str, Any]:
    digest = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    object_key = f"documents/{uuid4().hex}/source{path.suffix.lower()}"
    get_object_store().upload(object_key, path)
    with session_scope() as session:
        job = DocumentIngestJob(
            object_key=object_key, file_name=path.name, file_hash=digest.hexdigest(), file_size=size,
        )
        session.add(job)
        session.flush()
        return _status(job)


def job_status(job_id: int) -> dict[str, Any] | None:
    with session_scope() as session:
        job = session.get(DocumentIngestJob, job_id)
        return _status(job) if job else None


def retry_failed_job(job_id: int) -> dict[str, Any] | None:
    with session_scope() as session:
        job = session.get(DocumentIngestJob, job_id, with_for_update=True)
        if job is None:
            return None
        if job.status != "failed":
            raise pg_store.VersionError("只能重试已失败的入库任务。")
        job.status, job.attempts, job.error = "queued", 0, ""
        job.available_at, job.dispatched_at = _now(), None
        return _status(job)


def dispatch_one(produce) -> bool:
    """A job row is the outbox. Dispatch before commit so a crash can only repeat delivery."""
    now = _now()
    with session_scope() as session:
        job = session.scalar(
            select(DocumentIngestJob)
            .where(
                _ready(now),
                or_(
                    DocumentIngestJob.dispatched_at.is_(None),
                    DocumentIngestJob.dispatched_at <= now - REDISPATCH_DELAY,
                ),
            )
            .order_by(DocumentIngestJob.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return False
        if job.attempts >= MAX_ATTEMPTS:
            job.status, job.error = "failed", "处理超时，已达到重试上限。"
            job.lease_until, job.claim_token = None, None
        else:
            produce(job.id, job.file_name)
            job.dispatched_at = _now()
    return True


def claim_job(job_id: int) -> IngestClaim | None:
    now = _now()
    with session_scope() as session:
        job = session.scalar(
            select(DocumentIngestJob)
            .where(DocumentIngestJob.id == job_id, _ready(now), DocumentIngestJob.attempts < MAX_ATTEMPTS)
            .with_for_update()
        )
        if job is None:
            return None
        job.status, job.claim_token = "running", uuid4().hex
        job.attempts += 1
        job.lease_until = now + LEASE_DURATION
        return IngestClaim(job.id, job.claim_token, job.file_name, job.file_hash, job.object_key)


def _publish(claim: IngestClaim, pipeline: IndexPipeline, prepared: dict[str, Any]) -> None:
    with session_scope() as session:
        pg_store.lock_index_tasks(session)
        job = session.scalar(
            select(DocumentIngestJob)
            .where(
                DocumentIngestJob.id == claim.id,
                DocumentIngestJob.status == "running",
                DocumentIngestJob.claim_token == claim.token,
                DocumentIngestJob.lease_until > _now(),
            )
            .with_for_update()
        )
        if job is None:
            return
        newer = session.scalar(
            select(DocumentIngestJob.id)
            .where(
                DocumentIngestJob.file_name == claim.file_name,
                DocumentIngestJob.id > claim.id,
                DocumentIngestJob.status == "published",
            )
            .limit(1)
        )
        if newer is not None:
            job.status = "superseded"
        else:
            pipeline.publish_prepared(session, claim.file_name, prepared, True, claim.object_key)
            job.status = "published"
        job.claim_token, job.lease_until, job.error = None, None, ""


def _record_failure(claim: IngestClaim) -> None:
    with session_scope() as session:
        job = session.get(DocumentIngestJob, claim.id, with_for_update=True)
        if job is None or job.status != "running" or job.claim_token != claim.token:
            return
        job.error = "文档入库失败，详情见服务日志。"
        job.status = "failed" if job.attempts >= MAX_ATTEMPTS else "queued"
        job.available_at = _now() + timedelta(seconds=10 * 2 ** (job.attempts - 1))
        job.claim_token, job.lease_until, job.dispatched_at = None, None, None


def process_job(job_id: int, pipeline: IndexPipeline) -> None:
    claim = claim_job(job_id)
    if claim is None:
        return
    try:
        with TemporaryDirectory() as directory:
            path = Path(directory) / claim.file_name
            get_object_store().download(claim.object_key, path)
            if pipeline.processor.fingerprint(path)["file_hash"] != claim.file_hash:
                raise ValueError("Document digest does not match its upload record")
            prepared = pipeline.prepare_file(path)
        _publish(claim, pipeline, prepared)
    except Exception:
        logger.exception("Document ingest job %d failed", claim.id)
        _record_failure(claim)
