import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fakeredis import FakeRedis, FakeServer
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from backend import main
from backend.chat.knowledge_graph import KnowledgeQueryWorkflow
from backend.db.models import Conversation, ConversationMessage, ConversationRequest
from backend.schemas import ChatRequest
from backend.services import conversation_archive
from backend.services.conversation_requests import keep_generation_alive
from backend.services.qa_service import QAService


@pytest.fixture
def archives(monkeypatch):
    database_url = os.getenv("RAG_ARCHIVE_TEST_DATABASE_URL")
    source_engine = create_engine(database_url) if database_url else create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    schema = f"archive_test_{uuid4().hex}" if database_url else None
    if schema:
        with source_engine.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
        engine = source_engine.execution_options(schema_translate_map={None: schema})
    else:
        engine = source_engine
    for table in (Conversation.__table__, ConversationRequest.__table__, ConversationMessage.__table__):
        table.create(engine)
    queries = []
    event.listen(source_engine, "before_cursor_execute", lambda _a, _b, sql, *_: queries.append(sql))

    @contextmanager
    def session_scope():
        with Session(engine) as session, session.begin():
            yield session

    monkeypatch.setattr(conversation_archive, "session_scope", session_scope)
    server = FakeServer()
    yield (
        conversation_archive.ArchivedMemory(FakeRedis(server=server)),
        conversation_archive.ArchivedMemory(FakeRedis(server=server)),
        queries,
    )
    if schema:
        with source_engine.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    source_engine.dispose()


def test_cross_instance_replay_pagination_and_recovery_after_cache_loss(archives, monkeypatch):
    first, second, queries = archives
    service = SimpleNamespace(memory=first, chat=Mock(side_effect=[
        {"answer": "完整版" * 600, "sources": [{"parent_id": "source1"}]},
        {"answer": "第二个回答", "sources": []},
    ]))
    monkeypatch.setattr(main, "get_rag_service", lambda: service)
    session_id = str(uuid4())
    base = {"session_id": session_id, "request_id": "once", "question": "第一个问题"}
    with TestClient(main.app) as client:
        response = client.post("/chat", json=base)
        assert response.status_code == 200, response.text
        service.memory = second
        assert client.post("/chat", json=base).json() == response.json()
        assert client.post("/chat", json={**base, "question": "冲突"}).status_code == 409
        assert client.post("/chat", json={**base, "request_id": "second"}).status_code == 200
        assert service.chat.call_count == 2

        queries.clear()
        assert len(second.get_turns(session_id, 4)) == 2
        assert sum("conversation_messages" in sql for sql in queries) == 1
        queries.clear()
        assert len(first.get_turns(session_id, 4)) == 2
        assert not any("conversation_messages" in sql for sql in queries)
        second.cache.flushdb()
        assert len(first.get_turns(session_id, 4)) == 2
        assert second.cache.exists(f"rag:archive:{session_id}:2")
        current = client.get(f"/conversations/{session_id}/messages?limit=2").json()
        assert [item["sequence"] for item in current["messages"]] == [3, 4]
        old = client.get(f"/conversations/{session_id}/messages?before={current['next_before']}").json()
        assert old["messages"][1]["content"] == "完整版" * 600
        assert old["messages"][1]["sources"] == [{"parent_id": "source1"}]
        assert client.get(f"/conversations/{uuid4()}/messages").json()["messages"] == []
        assert client.get("/conversations/default/messages").status_code == 400


def test_sse_disconnect_saves_partial_generation_and_duplicate_replays(archives, monkeypatch):
    first, second, _ = archives
    closed = Mock()

    def model():
        try:
            yield {"type": "sources", "sources": [{"parent_id": "p1"}]}
            yield {"type": "token", "text": "已生成"}
            yield {"type": "token", "text": "断开后的内容"}
        finally:
            closed()

    service = SimpleNamespace(memory=first, chat_stream=Mock(side_effect=lambda *_: model()))
    monkeypatch.setattr(main, "get_rag_service", lambda: service)
    payload = ChatRequest(session_id=str(uuid4()), question="问题", request_id="stream-once")
    response = main.chat_stream(payload)

    async def send(message):
        if message["type"] == "http.response.body" and b'"token"' in message["body"]:
            raise OSError("client disconnected")

    with pytest.raises(OSError, match="disconnected"):
        asyncio.run(response.stream_response(send))
    closed.assert_called_once()
    archived = second.history(payload.session_id, None, 10)["messages"]
    assert [(m["role"], m["status"]) for m in archived] == [("user", "completed"), ("assistant", "interrupted")]
    assert archived[1]["content"] == "已生成"
    assert archived[1]["sources"] == [{"parent_id": "p1"}]
    service.memory = second
    with TestClient(main.app) as client:
        replay = client.post("/chat/stream", json=payload.model_dump(mode="json"))
    assert '"completed": false' in replay.text
    assert '"archive_status": "interrupted"' in replay.text
    service.chat_stream.assert_called_once()
    follow_up = second.begin(payload.session_id, "follow-up", {"question": "next"})
    second.finish(follow_up, "next", {}, "chat", "failed")


def test_query_clarification_is_replayed_without_retrieval_or_answer_generation(archives, monkeypatch):
    first, second, _ = archives
    qa = QAService({"api_key": "test", "model": "test"}, Mock(), first)
    retrieve = Mock()
    answer_model = Mock()
    qa.query_workflow = KnowledgeQueryWorkflow({}, retrieve)
    monkeypatch.setattr("backend.services.qa_service.build_llm", answer_model)
    service = SimpleNamespace(
        memory=first, chat_stream=qa.chat_stream, chat=lambda question, *_: qa.chat(question, use_memory=False),
    )
    monkeypatch.setattr(main, "get_rag_service", lambda: service)
    payload = {"session_id": str(uuid4()), "question": "它怎么复位？", "request_id": "clarify"}
    with TestClient(main.app) as client:
        response = client.post("/chat/stream", json=payload)
        live = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        service.memory = second
        response = client.post("/chat/stream", json=payload)
        replay = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        sync_response = client.post("/chat", json={**payload, "use_memory": False})
    assert [event["type"] for event in live] == ["sources", "token", "done"]
    assert live[-1]["needs_clarification"] and replay[-1]["needs_clarification"]
    assert replay[-1]["answer"] == live[-1]["answer"] == sync_response.json()["answer"]
    assert sync_response.json()["needs_clarification"]
    assert len(second.history(payload["session_id"], None, 10)["messages"]) == 2
    retrieve.assert_not_called()
    answer_model.assert_not_called()


def test_cache_failure_and_clear_preserve_archive(archives):
    first, second, _ = archives
    session_id = str(uuid4())
    claim = first.begin(session_id, "one", {"question": "question"})
    first.finish(claim, "question", {"answer": "answer"}, "chat", "completed")
    second.cache = Mock()
    second.cache.get.side_effect = OSError("redis down")
    second.cache.set.side_effect = OSError("redis down")
    assert second.get_turns(session_id, 4)[0]["answer"] == "answer"
    first.clear(session_id)
    assert second.get_turns(session_id, 4) == []
    assert first.history(session_id, None, 10)["messages"][1]["content"] == "answer"


def test_in_flight_duplicate_does_not_start_a_second_execution(archives):
    first, second, _ = archives
    session_id = str(uuid4())
    claim = first.begin(session_id, "once", {"question": "question"})
    with pytest.raises(conversation_archive.ConversationConflict, match="仍在生成"):
        second.begin(session_id, "once", {"question": "question"})
    first.finish(claim, "question", {"answer": "answer"}, "chat", "completed")
    assert second.begin(session_id, "once", {"question": "question"}).response["answer"] == "answer"


def test_other_request_in_same_conversation_returns_409_without_generation(archives, monkeypatch):
    first, second, _ = archives
    session_id = str(uuid4())
    claim = first.begin(session_id, "running", {"question": "A"})
    service = SimpleNamespace(memory=second, chat=Mock(return_value={"answer": "B result"}))
    monkeypatch.setattr(main, "get_rag_service", lambda: service)
    payload = {"session_id": session_id, "question": "B", "request_id": "another"}
    with TestClient(main.app) as client:
        response = client.post("/chat", json=payload)
        assert response.status_code == 409
        service.chat.assert_not_called()
        first.finish(claim, "A", {}, "chat", "failed")
        assert client.post("/chat", json=payload).status_code == 200
        service.chat.assert_called_once()


def test_renewal_extends_ownership_and_expired_worker_cannot_publish(archives, monkeypatch):
    first, second, _ = archives
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(conversation_archive, "_lease_now", lambda _: now)
    session_id = str(uuid4())
    old = first.begin(session_id, "old", {"question": "A"})
    now += timedelta(seconds=first.lease_seconds * 0.75)
    assert first.renew(old)
    now += timedelta(seconds=first.lease_seconds * 0.5)
    with pytest.raises(conversation_archive.ConversationConflict, match="仍在生成"):
        second.begin(session_id, "new", {"question": "B"})
    now += timedelta(seconds=first.lease_seconds * 0.75)
    assert not first.renew(old)
    with pytest.raises(conversation_archive.ConversationConflict, match="失效"):
        first.finish(old, "A", {"answer": "expired"}, "chat", "completed")
    new = second.begin(session_id, "new", {"question": "B"})
    with pytest.raises(conversation_archive.ConversationConflict, match="失效"):
        first.finish(old, "A", {"answer": "late"}, "chat", "completed")
    second.finish(new, "B", {"answer": "current"}, "chat", "completed")
    assert [item["content"] for item in first.history(session_id, None, 10)["messages"]] == ["B", "current"]


def test_heartbeat_renews_and_reports_lost_ownership():
    renewed = Event()

    def renew(_):
        if renewed.is_set():
            return False
        renewed.set()
        return True

    memory = SimpleNamespace(lease_seconds=0.03, renew=renew)
    with keep_generation_alive(memory, Mock()) as lost:
        assert renewed.wait(2)
        assert lost.wait(2)


@pytest.mark.skipif(not os.getenv("RAG_ARCHIVE_TEST_DATABASE_URL"), reason="requires PostgreSQL row locking")
def test_concurrent_postgresql_claims_across_instances_admit_only_one(archives):
    first, second, _ = archives
    session_id = str(uuid4())
    barrier = Barrier(2, timeout=5)

    def claim(memory, request):
        barrier.wait()
        try:
            return memory.begin(session_id, request, {"question": request})
        except conversation_archive.ConversationConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(claim, first, "one"), workers.submit(claim, second, "two")]
        admitted = [future.result() for future in futures]
    winners = [item for item in admitted if item is not None]
    assert len(winners) == 1
    first.finish(winners[0], "question", {"answer": "winner"}, "chat", "completed")
    assert second.history(session_id, None, 10)["messages"][1]["content"] == "winner"
