from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from backend.indexing.external_search import ElasticsearchIndex, ExternalSearchError, MilvusIndex
from backend.knowledge import external_retrieval


def test_milvus_passes_file_filter_and_strong_consistency():
    def handle(request):
        assert request.url.path == "/v2/vectordb/entities/search"
        assert b'"consistencyLevel":"Strong"' in request.content
        assert b'file_name == ' in request.content
        return httpx.Response(200, json={"code": 0, "data": [{"id": "child_1"}]})

    with httpx.Client(base_url="http://milvus.test", transport=httpx.MockTransport(handle)) as client:
        assert MilvusIndex(client, "rag_1").search([0.1], 4, 'article".md') == ["child_1"]


def test_elasticsearch_bulk_item_failure_aborts_backfill():
    def handle(request):
        assert request.url.params["refresh"] == "wait_for"
        return httpx.Response(200, json={"errors": True, "items": [{"index": {"status": 400}}]})

    with httpx.Client(base_url="http://elastic.test", transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ExternalSearchError):
            ElasticsearchIndex(client, "rag_1").write([
                {"child_id": "child_1", "content": "操作规范", "file_name": "manual.md"},
            ])


def test_backfill_requires_both_copies_to_be_searchable(monkeypatch):
    child = SimpleNamespace(child_id="one", embedding=[1.0], content="first")
    result = Mock()
    result.partitions.return_value = [[(child, "parent", "manual.md")]]
    monkeypatch.setattr(external_retrieval, "_snapshot_rows", lambda *args: result)
    milvus, es = Mock(), Mock()
    milvus.visible_ids.return_value = {"one"}
    es.visible_ids.return_value = set()
    with pytest.raises(ExternalSearchError, match="both engines"):
        external_retrieval.backfill_snapshot(Mock(), 7, milvus, es, 1)
    es.visible_ids.return_value = {"one"}
    assert external_retrieval.backfill_snapshot(Mock(), 7, milvus, es, 1) == 1


def test_keyword_only_degradation_filters_out_unknown_children(monkeypatch):
    child = SimpleNamespace(child_id="visible", content="verified", chunk_metadata={})
    canonical = Mock(return_value=[(child, "parent", "manual.md")])
    monkeypatch.setattr(external_retrieval, "_snapshot_rows", canonical)
    milvus, es, session = Mock(), Mock(), Mock()
    milvus.search.side_effect = httpx.ReadTimeout("timeout")
    es.search.return_value = [("unpublished", 10.0), ("visible", 3.0)]
    results, failed = external_retrieval.search_snapshot(
        session, 7, milvus, es, "问法", [1.0], 4, "manual.md",
    )
    canonical.assert_called_once_with(session, 7, "manual.md", {"visible", "unpublished"})
    assert failed == ["milvus"]
    assert [(result["child_id"], result["bm25_rank"]) for result in results] == [("visible", 1)]
