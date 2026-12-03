import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager, nullcontext
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.chat import knowledge_graph
from backend.chat.react_graph import GraphAgentService
from backend.db.models import DocumentRecord, IndexVersion, ParentChunk
from backend.indexing import pg_store
from backend.knowledge import index_read_view, knowledge_base
from backend.services import keyword_search_service, qa_service
from backend.services.memory_store import ShortTermMemory


def _assert_original_view(sources):
    assert len(sources) == 2
    assert {(item["generation_id"], item["content_revision"]) for item in sources} == {(1, 0)}
    assert all(item["content"].startswith("generation=1 revision=0") for item in sources)


@pytest.fixture
def switching_index(monkeypatch):
    initial = SimpleNamespace(id=1, content_revision=0, external_search_ready=False)
    newer = SimpleNamespace(id=2, content_revision=0, external_search_ready=False)
    versions = {1: initial, 2: newer}
    state = SimpleNamespace(active=1)
    first_read = Event()
    repository = object.__new__(knowledge_base.KnowledgeBase)
    session = Mock()
    session.begin.side_effect = nullcontext
    session.get.side_effect = lambda _model, version_id, **_kwargs: versions.get(version_id)

    @contextmanager
    def session_scope():
        yield session

    def expand(_session, version_id, candidates, **_kwargs):
        query = candidates[0]["query"]
        revision = candidates[0]["revision"]
        return [{
            "file_name": "test-guide.md",
            "parent_id": query,
            "content": f"generation={version_id} revision={revision} query={query}",
        }]

    def candidates(_session, version, vector, _top_k, _file_name, **_kwargs):
        return [{"query": vector[0], "revision": version.content_revision}]

    monkeypatch.setattr(knowledge_base, "session_scope", session_scope)
    monkeypatch.setattr(keyword_search_service, "session_scope", session_scope)
    monkeypatch.setattr(index_read_view, "Session", lambda _engine: session_scope())
    monkeypatch.setattr(pg_store, "require_active_version", lambda _session: versions[state.active])
    monkeypatch.setattr(pg_store, "lock_index_version_for_read", lambda *_args: None)
    monkeypatch.setattr(knowledge_base, "EXTERNAL_SEARCH_ENABLED", False)
    monkeypatch.setattr(knowledge_base.pg_store, "expand_children_to_parents", expand)
    monkeypatch.setattr(repository, "_query_embedding", lambda query: [query])
    monkeypatch.setattr(repository, "_vector_children", candidates)
    return repository, state, versions, first_read


@pytest.mark.parametrize("streamed", [False, True], ids=["chat", "sse"])
def test_chat_uses_one_version_across_subqueries(switching_index, monkeypatch, streamed):
    repository, state, _, first_read = switching_index

    def retrieve(query, top_k, _mode, file_name):
        if query == "第一条证据":
            result = repository.search(query, top_k, file_name)
            state.active = 2
            first_read.set()
            return result
        assert first_read.wait(3)
        return repository.search(query, top_k, file_name)

    planner = Mock()
    planner.invoke.return_value = SimpleNamespace(
        content='{"action":"search","queries":["第一条证据","第二条证据"]}',
    )
    monkeypatch.setattr(knowledge_graph, "build_llm", lambda *_args, **_kwargs: planner)
    llm = Mock()
    llm.invoke.return_value = SimpleNamespace(content="test")
    llm.stream.return_value = [SimpleNamespace(content="test")]
    monkeypatch.setattr(qa_service, "build_llm", lambda *_args, **_kwargs: llm)
    qa = qa_service.QAService({"model": "stub", "api_key": "stub"}, repository, ShortTermMemory())
    qa.read_view = index_read_view.index_read_view
    qa.query_workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    qa.query_workflow.read_view = index_read_view.index_read_view
    args = {"question": "有哪些步骤？如何验收？", "retrieval_mode": "vector", "use_memory": False}
    if streamed:
        events = list(qa.chat_stream(**args))
        sources = next(event["sources"] for event in events if event["type"] == "sources")
    else:
        sources = qa.chat(**args)["sources"]
    updated = repository.search("新请求", top_k=1)
    assert updated[0]["content"].startswith("generation=2 revision=0")
    _assert_original_view(sources)


def test_bm25_fallback_checks_pinned_signature_even_with_a_warm_newer_cache(switching_index, monkeypatch):
    _, state, versions, _ = switching_index
    monkeypatch.setattr(pg_store, "get_active_version", lambda _session: versions[state.active])
    monkeypatch.setattr(
        pg_store, "load_children_for_bm25",
        lambda _session, version_id: [{"content": f"version {version_id}"}],
    )
    keyword = keyword_search_service.KeywordSearchService()
    with ThreadPoolExecutor(max_workers=1) as executor:
        with index_read_view.index_read_view():
            state.active = 2
            executor.submit(keyword.ensure_loaded).result(timeout=3)
            assert keyword.children == [{"content": "version 2"}]
            keyword.ensure_loaded()
            assert keyword.children == [{"content": "version 1"}]
        keyword.ensure_loaded()
    assert keyword.children == [{"content": "version 2"}]


def test_agent_uses_one_generation_across_tool_calls(switching_index, monkeypatch):
    repository, state, _, _ = switching_index
    agent = GraphAgentService({"api_key": "stub"}, repository, ShortTermMemory())
    agent.read_view = index_read_view.index_read_view

    def action(_question, _sources, _history, step, _cap):
        if step == 2:
            state.active = 2
        return {"action": "local_search", "query": f"证据{step}", "reason": ""}

    monkeypatch.setattr(agent, "_choose_action", action)
    monkeypatch.setattr(agent, "_answer", lambda _question, _history, sources, *_args: sources)
    sources = agent.chat("请核对两个本地资料", use_memory=False, max_steps=2)
    assert repository.search("新请求", top_k=1)[0]["content"].startswith("generation=2 revision=0")
    _assert_original_view(sources)


@pytest.fixture
def pg_versions(monkeypatch):
    url = os.getenv("RAG_INDEX_VIEW_TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires PostgreSQL advisory locks")
    raw_engine = create_engine(url)
    schema = f"index_view_test_{uuid4().hex}"
    with raw_engine.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = raw_engine.execution_options(schema_translate_map={None: schema})
    try:
        for table in (IndexVersion.__table__, DocumentRecord.__table__, ParentChunk.__table__):
            table.create(engine)
        with Session(engine) as session, session.begin():
            for name in ("old", "new"):
                version = pg_store.create_building_version(session, name, "fixture", {}, "1")
                document = DocumentRecord(version_id=version.id, file_name="guide.md", file_hash=name)
                session.add(document)
                session.flush()
                session.add(ParentChunk(
                    version_id=version.id, document_id=document.id, parent_id="parent", content=f"{name} parent",
                ))
            pg_store.activate_version(session, 1)
        monkeypatch.setattr(index_read_view, "_view_engine", engine)

        @contextmanager
        def session_scope():
            with Session(engine) as session, session.begin():
                yield session

        monkeypatch.setattr(knowledge_base, "session_scope", session_scope)
        yield engine
    finally:
        with raw_engine.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        raw_engine.dispose()


def test_activation_can_publish_while_active_reader_prevents_pruning(pg_versions):
    def activate_and_try_prune():
        with Session(pg_versions) as session, session.begin():
            pg_store.activate_version(session, 2)
        with Session(pg_versions) as session, session.begin():
            return pg_store.prune_retired_versions(session, keep=0)

    repository = object.__new__(knowledge_base.KnowledgeBase)
    candidate = {"file_name": "guide.md", "parent_id": "parent", "child_id": "child"}
    with ThreadPoolExecutor(max_workers=1) as executor:
        with index_read_view.index_read_view():
            assert executor.submit(activate_and_try_prune).result(timeout=5) == {"removed": [], "kept": ["old"]}
            old_sources = repository.expand_child_candidates([{**candidate, "generation_id": 1}])
            assert old_sources[0]["content"] == "old parent"
            assert old_sources[0]["generation_id"] == 1
        with index_read_view.index_read_view():
            new_sources = repository.expand_child_candidates([{**candidate, "generation_id": 2}])
            assert new_sources[0]["content"] == "new parent"
            assert new_sources[0]["generation_id"] == 2
    with Session(pg_versions) as session, session.begin():
        assert pg_store.prune_retired_versions(session, keep=0) == {"removed": ["old"], "kept": []}


def test_pending_update_keeps_pinned_content_revision_stable(pg_versions):
    started = Event()

    def update():
        with Session(pg_versions) as session, session.begin():
            started.set()
            pg_store.lock_index_version_for_write(session, 1)
            session.get(IndexVersion, 1).content_revision += 1

    with ThreadPoolExecutor(max_workers=1) as executor:
        with index_read_view.index_read_view():
            future = executor.submit(update)
            assert started.wait(2)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.2)
            with Session(pg_versions) as session:
                assert index_read_view.require_search_version(session).content_revision == 0
        future.result(timeout=5)
        with index_read_view.index_read_view():
            assert index_read_view.current_read_view().content_revision == 1


def test_exception_releases_view_for_writers(pg_versions):
    with pytest.raises(ValueError, match="simulated read failure"), index_read_view.index_read_view():
        raise ValueError("simulated read failure")
    assert index_read_view.current_read_view() is None
    with Session(pg_versions) as session, session.begin():
        assert session.execute(text("SELECT pg_try_advisory_xact_lock(987654322, 1)")).scalar() is True
