from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.indexing import index_pipeline, pg_store
from backend.indexing.external_search import ExternalSearchError
from backend.knowledge import knowledge_base
from backend.services import hybrid_search_service


def test_failed_external_build_does_not_activate_new_generation(monkeypatch):
    pipeline = index_pipeline.IndexPipeline.__new__(index_pipeline.IndexPipeline)
    session = Mock()
    session.execute.return_value = []

    @contextmanager
    def scope():
        yield session

    pipeline._session_factory = scope
    pipeline.processor = Mock()
    pipeline.processor.supported_files.return_value = [Path("guide.md")]
    pipeline.embedding = SimpleNamespace(model_name="test")
    pipeline._index_file_into_version = Mock(return_value={"file_name": "guide.md"})
    pipeline._build_external_indexes = Mock(side_effect=ExternalSearchError("Elasticsearch failed"))
    monkeypatch.setattr(index_pipeline, "EXTERNAL_SEARCH_ENABLED", True)
    monkeypatch.setattr(pg_store, "start_task", Mock(return_value=SimpleNamespace(id=12)))
    monkeypatch.setattr(pg_store, "get_active_version", Mock(return_value=SimpleNamespace(id=1)))
    monkeypatch.setattr(pg_store, "create_building_version", Mock(return_value=SimpleNamespace(id=2)))
    activate, failed, finish = Mock(), Mock(), Mock()
    monkeypatch.setattr(pg_store, "activate_version", activate)
    monkeypatch.setattr(pg_store, "mark_version_failed", failed)
    monkeypatch.setattr(pg_store, "finish_task", finish)

    with pytest.raises(ExternalSearchError):
        pipeline.full_build()
    activate.assert_not_called()
    failed.assert_called_once_with(session, 2, "Elasticsearch failed")
    finish.assert_called_once_with(session, 12, succeeded=False, error="Elasticsearch failed")


def test_incremental_failure_happens_before_old_rows_are_replaced(monkeypatch):
    session = Mock()
    version = SimpleNamespace(id=5, external_search_ready=True, content_revision=10)
    pipeline = index_pipeline.IndexPipeline.__new__(index_pipeline.IndexPipeline)
    pipeline._write_external_document = Mock(side_effect=ExternalSearchError("index rejected new rows"))
    monkeypatch.setattr(index_pipeline, "EXTERNAL_SEARCH_ENABLED", True)
    monkeypatch.setattr(pg_store, "lock_index_tasks", Mock())
    monkeypatch.setattr(pg_store, "require_active_version", Mock(return_value=version))
    monkeypatch.setattr(pg_store, "start_task", Mock())
    monkeypatch.setattr(pg_store, "get_document", Mock(return_value=None))
    delete, upsert = Mock(), Mock()
    monkeypatch.setattr(pg_store, "delete_document_chunks", delete)
    monkeypatch.setattr(pg_store, "upsert_document", upsert)

    with pytest.raises(ExternalSearchError):
        pipeline.publish_prepared(session, "guide.md", {}, True)
    delete.assert_not_called()
    upsert.assert_not_called()
    assert version.content_revision == 10


def test_child_expansion_keeps_the_pinned_generation_and_removes_stale_ids(monkeypatch):
    base = knowledge_base.KnowledgeBase.__new__(knowledge_base.KnowledgeBase)
    session = Mock()
    session.get.return_value = SimpleNamespace(id=4)

    @contextmanager
    def scope():
        yield session

    monkeypatch.setattr(knowledge_base, "session_scope", scope)
    monkeypatch.setattr(knowledge_base, "canonical_children", Mock(return_value={"live": {}}))
    expand = Mock(return_value=[])
    monkeypatch.setattr(pg_store, "expand_children_to_parents", expand)
    live = {"generation_id": 4, "child_id": "live"}
    base.expand_child_candidates([live, {"generation_id": 4, "child_id": "stale"}])
    assert expand.call_args.args == (session, 4, [live])


def test_hybrid_uses_external_candidates_when_available_and_legacy_as_fallback(monkeypatch):
    monkeypatch.setattr(hybrid_search_service, "EXTERNAL_SEARCH_ENABLED", True)
    base, keyword = Mock(), Mock()
    service = hybrid_search_service.HybridSearchService(base, keyword)
    candidate = {"generation_id": 4, "child_id": "external"}
    base.external_hybrid_candidates.return_value = [candidate]
    assert service.search("query", 3, 4, 5, 60, "guide.md") == [candidate]
    base.external_hybrid_candidates.assert_called_once_with("query", 3, 4, 5, 60, "guide.md")
    base.search_children.assert_not_called()
    keyword.search.assert_not_called()

    base.external_hybrid_candidates.return_value = None
    base.search_children.return_value = [{"child_id": "legacy"}]
    keyword.search.return_value = []
    assert service.search("query")[0]["child_id"] == "legacy"


def test_restore_deactivates_current_before_activating_older_version(monkeypatch):
    session = Mock()
    current = SimpleNamespace(id=2, is_active=True)
    retired = SimpleNamespace(id=1, status="retired", is_active=False)
    session.get.return_value = retired
    monkeypatch.setattr(pg_store, "get_active_version", Mock(return_value=current))
    states = []
    session.flush.side_effect = lambda: states.append((current.is_active, retired.is_active))
    pg_store.activate_version(session, 1)
    assert states == [(False, False), (False, True)]
