from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any
from uuid import uuid4

from fastapi import UploadFile
from langchain_core.documents import Document
from sqlalchemy import or_, select
from starlette.concurrency import run_in_threadpool

from backend.core.config import EMBEDDING_MODEL_BACKEND
from backend.db import session_scope
from backend.db.models import EMBEDDING_DIM, DocumentIngestJob
from backend.indexing import pg_store
from backend.indexing.index_pipeline import EmptyDocumentError, IndexPipeline
from backend.indexing.ingest_artifacts import InvalidCheckpoint, file_digest, load_checkpoint, save_checkpoint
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
    stage: str
    checkpoints: dict[str, Any]


class LostIngestClaim(RuntimeError):
    pass


class SourceDigestMismatch(ValueError):
    pass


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
        "stage": job.stage, "stage_attempts": job.stage_attempts,
        "last_error_stage": job.last_error_stage, "last_error_code": job.last_error_code,
        "publication_elapsed_ms": job.publication_elapsed_ms,
        "checkpoint_elapsed_ms": {
            stage: entry["elapsed_ms"] for stage, entry in (job.checkpoints or {}).items()
        },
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
    object_key = f"documents/{uuid4().hex}/source{path.suffix.lower()}"
    digest = file_digest(path)
    get_object_store().upload(object_key, path)
    with session_scope() as session:
        job = DocumentIngestJob(
            object_key=object_key, file_name=path.name, file_hash=digest, file_size=size,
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
        job.stage_attempts, job.last_error_stage, job.last_error_code = 0, None, None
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
        if job.stage_attempts >= MAX_ATTEMPTS:
            job.status, job.error = "failed", "处理超时，已达到重试上限。"
            job.last_error_stage, job.last_error_code = job.stage, "lease_timeout"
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
            .where(DocumentIngestJob.id == job_id, _ready(now), DocumentIngestJob.stage_attempts < MAX_ATTEMPTS)
            .with_for_update()
        )
        if job is None:
            return None
        job.status, job.claim_token = "running", uuid4().hex
        job.attempts += 1
        job.stage_attempts += 1
        job.lease_until = now + LEASE_DURATION
        return IngestClaim(
            job.id, job.claim_token, job.file_name, job.file_hash, job.object_key, job.stage, job.checkpoints or {},
        )


def _owned_job(session, claim: IngestClaim, now: datetime) -> DocumentIngestJob | None:
    return session.scalar(
        select(DocumentIngestJob)
        .where(
            DocumentIngestJob.id == claim.id,
            DocumentIngestJob.status == "running",
            DocumentIngestJob.claim_token == claim.token,
            DocumentIngestJob.lease_until > now,
        )
        .with_for_update()
    )


def _advance(claim: IngestClaim, stage: str, checkpoints: dict[str, Any]) -> None:
    with session_scope() as session:
        now = _now()
        job = _owned_job(session, claim, now)
        if job is None:
            raise LostIngestClaim()
        if job.stage != stage:
            job.stage, job.stage_attempts = stage, 1
        job.checkpoints = checkpoints
        job.lease_until = now + LEASE_DURATION


def _heartbeat(claim: IngestClaim) -> None:
    with session_scope() as session:
        now = _now()
        job = _owned_job(session, claim, now)
        if job is None:
            raise LostIngestClaim()
        job.lease_until = now + LEASE_DURATION


def _publish(claim: IngestClaim, pipeline: IndexPipeline, prepared: dict[str, Any]) -> None:
    with session_scope() as session:
        pg_store.lock_index_tasks(session)
        job = _owned_job(session, claim, _now())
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
            started = monotonic()
            pipeline.publish_prepared(session, claim.file_name, prepared, True, claim.object_key)
            job.status = "published"
            job.publication_elapsed_ms = round((monotonic() - started) * 1000)
        job.claim_token, job.lease_until, job.error = None, None, ""
        job.last_error_stage, job.last_error_code = None, None


def _record_failure(claim: IngestClaim, error: Exception) -> None:
    with session_scope() as session:
        now = _now()
        job = _owned_job(session, claim, now)
        if job is None:
            return
        permanent = isinstance(error, (EmptyDocumentError, SourceDigestMismatch))
        if isinstance(error, EmptyDocumentError):
            job.error, job.last_error_code = "文档没有可入库的正文。", "empty_document"
        elif isinstance(error, SourceDigestMismatch):
            job.error, job.last_error_code = "原始文档校验失败。", "source_digest_mismatch"
        else:
            job.error, job.last_error_code = "文档入库失败，详情见服务日志。", "stage_execution_failed"
        job.last_error_stage = job.stage
        job.status = "failed" if permanent or job.stage_attempts >= MAX_ATTEMPTS else "queued"
        job.available_at = now + timedelta(seconds=10 * 2 ** (job.stage_attempts - 1))
        job.claim_token, job.lease_until, job.dispatched_at = None, None, None


def process_job(job_id: int, pipeline: IndexPipeline) -> None:
    claim = claim_job(job_id)
    if claim is None:
        return
    try:
        with TemporaryDirectory() as directory:
            prepared = _prepare_for_publication(claim, pipeline, Path(directory))
        _publish(claim, pipeline, prepared)
    except LostIngestClaim:
        logger.info("Ingest job %d is no longer owned by this worker", claim.id)
    except Exception as exc:
        logger.exception("Document ingest job %d failed", claim.id)
        _record_failure(claim, exc)


def _prepare_for_publication(claim: IngestClaim, pipeline: IndexPipeline, directory: Path) -> dict[str, Any]:
    store = get_object_store()
    stage = claim.stage
    checkpoints = dict(claim.checkpoints)
    parsed_signature = {
        "original_sha256": claim.file_hash, "document_loader": version("langchain-community"),
        "pdf_parser": version("pypdf"),
    }
    prepared_signature = {
        **parsed_signature, "chunk_settings": pipeline.processor.chunk_settings(),
        "embedding": getattr(pipeline.embedding, "model_name", "unknown"),
        "embedding_backend": EMBEDDING_MODEL_BACKEND,
        "model_revision": os.getenv("RAG_INGEST_MODEL_REVISION", ""), "dimension": EMBEDDING_DIM,
    }
    if stage == "publish":
        try:
            prepared = load_checkpoint(store, directory, checkpoints.get("prepared"), "prepared", prepared_signature)
            logger.info("Ingest job %d reused its prepared checkpoint", claim.id)
            return prepared
        except InvalidCheckpoint:
            checkpoints.pop("prepared", None)
            stage = "prepare"
            _advance(claim, stage, checkpoints.copy())

    parsed = None
    if stage == "prepare":
        try:
            parsed = load_checkpoint(store, directory, checkpoints.get("parsed"), "parsed", parsed_signature)
            logger.info("Ingest job %d reused its parsed checkpoint", claim.id)
        except InvalidCheckpoint:
            checkpoints.pop("parsed", None)
            _advance(claim, "parse", checkpoints.copy())
    if parsed is None:
        started = monotonic()
        path = directory / claim.file_name
        store.download(claim.object_key, path)
        fingerprint = pipeline.processor.fingerprint(path)
        if fingerprint["file_hash"] != claim.file_hash:
            raise SourceDigestMismatch("Invalid object digest")
        documents = pipeline.processor.load_file(path)
        if not any(document.page_content.strip() for document in documents):
            raise EmptyDocumentError("No readable text")
        parsed = {"fingerprint": fingerprint, "documents": [document.model_dump(mode="json") for document in documents]}
        checkpoints["parsed"] = save_checkpoint(
            store, directory, claim.id, claim.token, "parsed", parsed_signature, parsed,
            round((monotonic() - started) * 1000),
        )
        _advance(claim, "prepare", checkpoints.copy())

    started = monotonic()
    next_heartbeat = started + 60

    def heartbeat() -> None:
        nonlocal next_heartbeat
        now = monotonic()
        if now >= next_heartbeat:
            _heartbeat(claim)
            next_heartbeat = now + 60

    prepared = pipeline.prepare_documents(
        pipeline.processor.data_dir / claim.file_name, parsed["fingerprint"],
        [Document.model_validate(item) for item in parsed["documents"]], heartbeat=heartbeat,
    )
    checkpoints["prepared"] = save_checkpoint(
        store, directory, claim.id, claim.token, "prepared", prepared_signature, prepared,
        round((monotonic() - started) * 1000),
    )
    _advance(claim, "publish", checkpoints.copy())
    return prepared
