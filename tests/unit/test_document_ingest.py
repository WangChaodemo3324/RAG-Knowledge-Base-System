from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend import main
from backend.db.models import DocumentIngestJob
from backend.services import document_ingest
from backend.services import keyword_search_service as keyword_search


@pytest.fixture
def job_db(monkeypatch):
    engine = create_engine("sqlite://")
    DocumentIngestJob.__table__.create(engine)

    @contextmanager
    def session_scope():
        with Session(engine) as session, session.begin():
            yield session

    monkeypatch.setattr(document_ingest, "session_scope", session_scope)
    monkeypatch.setattr(document_ingest.pg_store, "lock_index_tasks", Mock())
    yield session_scope
    engine.dispose()


def _create_job(session_scope, name="guide.md", content=b"guide"):
    with session_scope() as session:
        job = DocumentIngestJob(
            file_name=name, file_size=len(content), file_hash=sha256(content).hexdigest(),
            object_key=f"documents/{name}/{len(content)}", available_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        session.add(job)
        session.flush()
        return job.id


def test_registration_uploads_object_and_persists_job(job_db, monkeypatch, tmp_path):
    source = tmp_path / "guide.md"
    source.write_bytes(b"policy")
    store = Mock()
    monkeypatch.setattr(document_ingest, "get_object_store", lambda: store)
    result = document_ingest._register_upload(source, 6)
    with job_db() as session:
        job = session.get(DocumentIngestJob, result["task_id"])
        assert job.status == "queued"
        assert job.file_hash == sha256(b"policy").hexdigest()
        store.upload.assert_called_once_with(job.object_key, source)


def test_failed_delivery_leaves_job_dispatchable(job_db):
    job_id = _create_job(job_db)
    with pytest.raises(RuntimeError):
        document_ingest.dispatch_one(Mock(side_effect=RuntimeError("Kafka unavailable")))
    sender = Mock()
    assert document_ingest.dispatch_one(sender)
    sender.assert_called_once_with(job_id, "guide.md")
    assert not document_ingest.dispatch_one(sender)


def test_publishing_newer_job_prevents_old_job_from_replacing_it(job_db):
    older = document_ingest.claim_job(_create_job(job_db, content=b"old"))
    latest = document_ingest.claim_job(_create_job(job_db, content=b"latest"))
    pipeline = Mock()
    document_ingest._publish(latest, pipeline, {})
    document_ingest._publish(older, pipeline, {})
    assert pipeline.publish_prepared.call_count == 1
    assert document_ingest.job_status(latest.id)["status"] == "published"
    assert document_ingest.job_status(older.id)["status"] == "superseded"
    assert document_ingest.claim_job(latest.id) is None


def test_expired_claim_cannot_publish_after_takeover(job_db, monkeypatch):
    now = datetime.now(timezone.utc)
    job_id = _create_job(job_db)
    monkeypatch.setattr(document_ingest, "_now", lambda: now)
    stale = document_ingest.claim_job(job_id)
    now += document_ingest.LEASE_DURATION + timedelta(seconds=1)
    current = document_ingest.claim_job(job_id)
    pipeline = Mock()
    document_ingest._publish(stale, pipeline, {})
    pipeline.publish_prepared.assert_not_called()
    document_ingest._publish(current, pipeline, {})
    pipeline.publish_prepared.assert_called_once()
    assert document_ingest.job_status(job_id)["attempts"] == 2


def test_failed_download_requeues_job_and_preserves_index(job_db, monkeypatch):
    job_id = _create_job(job_db)
    store = Mock()
    store.download.side_effect = OSError("object store unavailable")
    monkeypatch.setattr(document_ingest, "get_object_store", lambda: store)
    pipeline = Mock()
    document_ingest.process_job(job_id, pipeline)
    pipeline.publish_prepared.assert_not_called()
    result = document_ingest.job_status(job_id)
    assert result["status"] == "queued"
    assert result["attempts"] == 1
    assert not document_ingest.dispatch_one(Mock())


def test_async_upload_returns_job_id_without_initializing_retrieval(monkeypatch):
    monkeypatch.setattr(main, "ASYNC_INGEST_ENABLED", True)
    queue = AsyncMock(return_value={"task_id": 7, "filename": "guide.md", "status": "queued"})
    monkeypatch.setattr(main, "queue_upload", queue)
    monkeypatch.setattr(main, "get_rag_service", Mock(side_effect=AssertionError("Sync path called")))
    with TestClient(main.app) as client:
        response = client.post("/documents/upload", files={"file": ("guide.md", b"guide", "text/markdown")})
    assert response.status_code == 202
    assert response.json()["task_id"] == 7
    queue.assert_awaited_once()


def test_bm25_reloads_on_revision_change_without_a_chunk_count_change(monkeypatch):
    active = SimpleNamespace(id=7, content_revision=0)
    corpus = [{"content": "旧版"}]

    @contextmanager
    def session_scope():
        yield Mock()

    monkeypatch.setattr(keyword_search, "session_scope", session_scope)
    monkeypatch.setattr(keyword_search, "_SIGNATURE_CHECK_TTL_SECONDS", 0)
    monkeypatch.setattr(keyword_search.pg_store, "get_active_version", lambda session: active)
    monkeypatch.setattr(keyword_search.pg_store, "load_children_for_bm25", lambda session, version_id: list(corpus))
    search = keyword_search.KeywordSearchService()
    search.ensure_loaded()
    assert search.children == [{"content": "旧版"}]
    corpus[:] = [{"content": "新版"}]
    active.content_revision += 1
    search.ensure_loaded()
    assert search.children == [{"content": "新版"}]
