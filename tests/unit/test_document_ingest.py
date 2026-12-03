import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langchain_core.documents import Document
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend import main
from backend.db.models import DocumentIngestJob
from backend.indexing import ingest_gc
from backend.indexing.index_pipeline import IndexPipeline
from backend.services import document_ingest
from backend.services import keyword_search_service as keyword_search


@pytest.fixture
def job_db(monkeypatch):
    url = os.getenv("RAG_INGEST_TEST_DATABASE_URL")
    source_engine = create_engine(url or "sqlite://")
    schema = f"ingest_test_{uuid4().hex}" if url else None
    engine = source_engine
    if schema:
        with source_engine.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
        engine = source_engine.execution_options(schema_translate_map={None: schema})
    DocumentIngestJob.__table__.create(engine)

    @contextmanager
    def session_scope():
        with Session(engine) as session, session.begin():
            yield session

    monkeypatch.setattr(document_ingest, "session_scope", session_scope)
    if not schema:
        monkeypatch.setattr(document_ingest.pg_store, "lock_index_tasks", Mock())
        monkeypatch.setattr(document_ingest.pg_store, "lock_index_version_for_write", Mock())
    try:
        yield session_scope
    finally:
        if schema:
            with source_engine.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        source_engine.dispose()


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


def test_delete_during_first_ingest_revokes_claim_without_resurrecting_document(job_db, monkeypatch, tmp_path):
    job_id = _create_job(job_db)
    worker = document_ingest.claim_job(job_id)
    active = SimpleNamespace(id=1, content_revision=0)
    store = document_ingest.pg_store
    indexed_delete = Mock(return_value=False)
    monkeypatch.setattr(store, "require_active_version", lambda _session: active)
    monkeypatch.setattr(store, "delete_document", indexed_delete)
    monkeypatch.setattr(store, "start_task", lambda *_args, **_kwargs: SimpleNamespace(id=1))
    monkeypatch.setattr(store, "finish_task", Mock())
    monkeypatch.setattr(store, "version_stats", lambda *_args: {})
    pipeline = object.__new__(IndexPipeline)
    pipeline._session_factory = job_db
    pipeline.processor = SimpleNamespace(data_dir=tmp_path)

    result = pipeline.delete_document(worker.file_name)
    writer = Mock()
    document_ingest._publish(worker, writer, {})
    writer.publish_prepared.assert_not_called()
    assert not result["deleted_from_index"]
    assert result["cancelled_ingest_jobs"] == 1
    assert document_ingest.job_status(job_id)["status"] == "superseded"
    assert document_ingest.claim_job(job_id) is None
    assert active.content_revision == 0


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


def _checkpoint_pipeline(monkeypatch, monkey_time, source=b"guide"):
    objects = {}

    def download(key, path):
        path.write_bytes(objects[key] if key.startswith("ingest-checkpoints/") else source)

    def upload(key, path):
        objects[key] = path.read_bytes()

    store = Mock()
    store.download.side_effect = download
    store.upload.side_effect = upload
    monkeypatch.setattr(document_ingest, "get_object_store", lambda: store)
    monkeypatch.setattr(document_ingest, "_now", monkey_time)
    pipeline = Mock()
    pipeline.processor.data_dir = Path("data")
    pipeline.processor.chunk_settings.return_value = {"size": 700}
    pipeline.processor.fingerprint.return_value = {"file_hash": sha256(source).hexdigest()}
    pipeline.processor.load_file.return_value = [Document(page_content="Policy text")]
    pipeline.embedding.model_name = "test"
    pipeline.prepare_documents.return_value = {"child_rows": [{"child_id": "one", "embedding": [0.25]}]}
    return pipeline, objects


def test_stale_worker_after_takeover_cannot_replace_current_checkpoint(job_db, monkeypatch):
    now = datetime.now(timezone.utc)
    job_id = _create_job(job_db)
    pipeline, objects = _checkpoint_pipeline(monkeypatch, lambda: now)
    prepared = {"child_rows": [{"child_id": "current", "embedding": [0.25]}]}
    checkpoint = None
    current_digest = None

    def prepare(*_args, **_kwargs):
        nonlocal now, checkpoint, current_digest
        pipeline.prepare_documents.side_effect = None
        pipeline.prepare_documents.return_value = prepared
        now += document_ingest.LEASE_DURATION + timedelta(seconds=1)
        document_ingest.process_job(job_id, pipeline)
        with job_db() as session:
            checkpoint = session.get(DocumentIngestJob, job_id).checkpoints["prepared"]
        current_digest = sha256(objects[checkpoint["key"]]).hexdigest()
        return {"child_rows": [{"child_id": "stale", "embedding": [1.0]}]}

    pipeline.prepare_documents.side_effect = prepare
    document_ingest.process_job(job_id, pipeline)
    pipeline.publish_prepared.assert_called_once()
    assert pipeline.publish_prepared.call_args.args[2] == prepared
    with job_db() as session:
        job = session.get(DocumentIngestJob, job_id)
        assert job.status == "published"
        assert job.checkpoints["prepared"] == checkpoint
    assert sha256(objects[checkpoint["key"]]).hexdigest() == current_digest
    assert any("/prepared-" in key and key != checkpoint["key"] for key in objects)


def test_publish_retry_reuses_embeddings_and_parsed_artifact(job_db, monkeypatch):
    now = datetime.now(timezone.utc)
    pipeline, _ = _checkpoint_pipeline(monkeypatch, lambda: now)
    pipeline.publish_prepared.side_effect = [RuntimeError("Elasticsearch unavailable"), None]
    job = _create_job(job_db)
    document_ingest.process_job(job, pipeline)
    state = document_ingest.job_status(job)
    assert (state["status"], state["stage"], state["last_error_stage"]) == ("queued", "publish", "publish")
    now += timedelta(seconds=11)
    document_ingest.process_job(job, pipeline)
    assert document_ingest.job_status(job)["status"] == "published"
    assert pipeline.publish_prepared.call_count == 2
    pipeline.processor.load_file.assert_called_once()
    pipeline.prepare_documents.assert_called_once()
    assert pipeline.publish_prepared.call_args_list[0].args[2] == pipeline.publish_prepared.call_args_list[1].args[2]


def test_bad_prepared_artifact_rebuilds_without_parsing_again(job_db, monkeypatch):
    now = datetime.now(timezone.utc)
    pipeline, objects = _checkpoint_pipeline(monkeypatch, lambda: now)
    pipeline.publish_prepared.side_effect = [RuntimeError("Elasticsearch unavailable"), None]
    job = _create_job(job_db)
    document_ingest.process_job(job, pipeline)
    prepared_key = next(key for key in objects if "/prepared-" in key)
    objects[prepared_key] = b"corrupt"
    now += timedelta(seconds=11)
    document_ingest.process_job(job, pipeline)
    pipeline.processor.load_file.assert_called_once()
    assert pipeline.prepare_documents.call_count == 2
    assert document_ingest.job_status(job)["status"] == "published"


def test_empty_document_is_permanent_parse_error(job_db, monkeypatch):
    pipeline, _ = _checkpoint_pipeline(monkeypatch, document_ingest._now)
    pipeline.processor.load_file.return_value = [Document(page_content=" ")]
    job = _create_job(job_db)
    document_ingest.process_job(job, pipeline)
    result = document_ingest.job_status(job)
    assert (result["status"], result["last_error_stage"], result["last_error_code"]) == (
        "failed", "parse", "empty_document",
    )
    pipeline.prepare_documents.assert_not_called()


def test_checkpoint_cleanup_only_selects_old_unreferenced_terminal_artifacts(job_db, monkeypatch, capsys):
    monkeypatch.setattr(ingest_gc, "session_scope", job_db)
    terminal_id = _create_job(job_db, content=b"terminal")
    pending_id = _create_job(job_db, content=b"pending")
    old = datetime.now(timezone.utc) - timedelta(days=2)
    cutoff = old + timedelta(days=1)
    token = "a" * 32
    prefix = f"ingest-checkpoints/{terminal_id}/{token}/"
    referenced = f"{prefix}parsed-{'b' * 32}.json.gz"
    orphan = f"{prefix}prepared-{'c' * 32}.json.gz"
    queued_key = f"ingest-checkpoints/{pending_id}/{token}/prepared-{'d' * 32}.json.gz"
    with job_db() as session:
        job = session.get(DocumentIngestJob, terminal_id)
        job.status = "failed"
        job.checkpoints = {"parsed": {"key": referenced}}
    store = Mock()
    store.client.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": key, "LastModified": old} for key in [referenced, orphan, queued_key, "documents/raw.pdf"]]},
    ]
    assert ingest_gc.collect_expired_checkpoints(store, cutoff, apply=False) == 1
    assert capsys.readouterr().out.strip() == orphan
    store.client.delete_object.assert_not_called()
    assert ingest_gc.collect_expired_checkpoints(store, cutoff, apply=True) == 1
    store.client.delete_object.assert_called_once_with(Bucket=store.bucket, Key=orphan)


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
