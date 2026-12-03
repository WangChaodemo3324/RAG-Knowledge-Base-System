from __future__ import annotations

import logging
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from threading import Event, Thread
from uuid import uuid4

from backend.schemas import ChatRequest
from backend.services.conversation_archive import ArchiveClaim, ArchivedMemory, ConversationConflict, conversation_uuid
from backend.services.memory_store import ShortTermMemory

logger = logging.getLogger(__name__)


@contextmanager
def keep_generation_alive(memory: ArchivedMemory, claim: ArchiveClaim) -> Iterator[Event]:
    stop, lost = Event(), Event()

    def heartbeat() -> None:
        interval = min(30.0, memory.lease_seconds / 3)
        while not stop.wait(interval):
            try:
                if not memory.renew(claim):
                    lost.set()
                    return
            except Exception:
                logger.warning("Could not renew conversation generation lease", exc_info=True)

    worker = Thread(target=heartbeat, name="conversation-lease", daemon=True)
    worker.start()
    try:
        yield lost
    finally:
        stop.set()
        worker.join(timeout=0.2)


def start_request(
    memory: ShortTermMemory | None, payload: ChatRequest, mode: str,
) -> tuple[ChatRequest, ArchiveClaim | None]:
    if not isinstance(memory, ArchivedMemory) or not payload.use_memory:
        return payload, None
    session_id = conversation_uuid(payload.session_id, allocate=True)
    request_id = payload.request_id or uuid4().hex
    claim = memory.begin(
        session_id, request_id,
        {"mode": mode, **payload.model_dump(mode="json", exclude={"session_id", "request_id"})},
    )
    return payload.model_copy(update={"session_id": session_id, "request_id": request_id}), claim


def archive_response(
    memory: ShortTermMemory | None, payload: ChatRequest, mode: str, run: Callable[[ChatRequest], dict],
) -> dict:
    payload, claim = start_request(memory, payload, mode)
    if claim is None:
        return run(payload)
    if claim.response is not None:
        return claim.response
    try:
        with keep_generation_alive(memory, claim):
            response = run(payload)
    except Exception:
        try:
            memory.finish(claim, payload.question, {}, mode, "failed")
        except Exception:
            logger.exception("Could not record failed archived response")
        raise
    return memory.finish(claim, payload.question, response, mode, "completed")


def archive_stream(
    memory: ArchivedMemory, claim: ArchiveClaim, question: str, events: Generator[dict, None, None],
) -> Iterator[dict]:
    sources = []
    tokens = []
    saved = False
    try:
        with keep_generation_alive(memory, claim) as lost:
            for event in events:
                if lost.is_set():
                    raise ConversationConflict("此请求的生成权已失效。")
                if event["type"] == "sources":
                    sources = event.get("sources", [])
                elif event["type"] == "token":
                    tokens.append(event["text"])
                elif event["type"] == "done":
                    complete = event.get("completed", True)
                    answer = event.get("answer", "".join(tokens))
                    status = "completed" if complete else "interrupted" if answer else "failed"
                    flags = {key: event[key] for key in ("needs_clarification", "retrieval_incomplete") if key in event}
                    response = memory.finish(claim, question, {"answer": answer, "sources": sources, **flags}, "chat", status)
                    saved = True
                    event = {**event, **{key: response[key] for key in ("session_id", "request_id", "archive_status", "memory_turns")}}
                yield event
    finally:
        try:
            events.close()
        finally:
            if not saved:
                try:
                    memory.finish(
                        claim, question, {"answer": "".join(tokens), "sources": sources}, "chat",
                        "interrupted" if tokens else "failed",
                    )
                except Exception:
                    logger.exception("Could not record interrupted archived response")


def replay_stream(response: dict) -> Iterable[dict]:
    yield {"type": "sources", "sources": response.get("sources", [])}
    yield {"type": "done", "completed": response["archive_status"] == "completed", **response}
