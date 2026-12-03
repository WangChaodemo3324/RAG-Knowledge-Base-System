from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError

from backend.db import session_scope
from backend.db.models import Conversation, ConversationMessage, ConversationRequest
from backend.services.memory_store import ShortTermMemory, _turn

logger = logging.getLogger(__name__)


class ConversationConflict(RuntimeError):
    pass


class InvalidConversationId(ValueError):
    pass


def _lease_now(session) -> datetime:
    if session.get_bind().dialect.name == "postgresql":
        return session.scalar(select(func.clock_timestamp()))
    return datetime.now(timezone.utc)


def _has_live_lease(conversation: Conversation, now: datetime) -> bool:
    deadline = conversation.generation_expires_at
    if deadline is None:
        return False
    return (deadline if deadline.tzinfo is not None else deadline.replace(tzinfo=timezone.utc)) > now


def conversation_uuid(value: str, *, allocate: bool = False) -> str:
    value = value.strip()
    if allocate and value == "default":
        return str(uuid4())
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise InvalidConversationId("持久化会话需要有效的随机 UUID。") from exc
    if parsed.version != 4:
        raise InvalidConversationId("持久化会话需要有效的随机 UUID。")
    return str(parsed)


@dataclass(frozen=True)
class ArchiveClaim:
    conversation_id: str
    request_id: str
    owner: str
    response: dict[str, Any] | None = None


class ArchivedMemory(ShortTermMemory):
    """Read the conversation window from PostgreSQL, with an optional Redis cache."""

    def __init__(
        self, cache: Any | None = None, ttl_seconds: int = 86400, max_turns: int = 30,
        lease_seconds: int = 120,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("Conversation lease must have a positive duration")
        self.cache = cache
        self.ttl_seconds = ttl_seconds
        self.max_turns = max_turns
        self.lease_seconds = lease_seconds

    def begin(self, conversation_id: str, request_id: str, payload: dict[str, Any]) -> ArchiveClaim:
        fingerprint = sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        owner = uuid4().hex
        with session_scope() as session:
            conversation = session.get(Conversation, conversation_id, with_for_update=True)
            if conversation is None:
                try:
                    with session.begin_nested():
                        session.add(Conversation(id=conversation_id))
                except IntegrityError:
                    pass
                conversation = session.get(Conversation, conversation_id, with_for_update=True)
            request = session.get(ConversationRequest, (conversation_id, request_id), with_for_update=True)
            if request is not None:
                if request.fingerprint != fingerprint:
                    raise ConversationConflict("请求 ID 已用于不同的问题或参数。")
                if request.response is not None:
                    return ArchiveClaim(conversation_id, request_id, request.owner, request.response)
                if request.status == "failed":
                    raise ConversationConflict("此请求已失败，请使用新的请求 ID 重试。")
            now = _lease_now(session)
            if _has_live_lease(conversation, now):
                raise ConversationConflict("此会话仍在生成，请等待当前回答完成。")
            previous_id = conversation.generation_request_id
            if previous_id is not None and previous_id != request_id:
                previous = session.get(ConversationRequest, (conversation_id, previous_id), with_for_update=True)
                if previous is not None and previous.status == "running":
                    previous.status = "failed"
            if request is not None:
                request.owner, request.started_at = owner, now
            else:
                session.add(ConversationRequest(
                    conversation_id=conversation_id, id=request_id, fingerprint=fingerprint,
                    owner=owner, status="running", started_at=now,
                ))
            conversation.generation_request_id = request_id
            conversation.generation_owner = owner
            conversation.generation_expires_at = now + timedelta(seconds=self.lease_seconds)
        return ArchiveClaim(conversation_id, request_id, owner)

    @staticmethod
    def _owns_generation(conversation: Conversation | None, claim: ArchiveClaim, now: datetime) -> bool:
        return bool(
            conversation and conversation.generation_request_id == claim.request_id
            and conversation.generation_owner == claim.owner and _has_live_lease(conversation, now)
        )

    def renew(self, claim: ArchiveClaim) -> bool:
        with session_scope() as session:
            conversation = session.get(Conversation, claim.conversation_id, with_for_update=True)
            now = _lease_now(session)
            if not self._owns_generation(conversation, claim, now):
                return False
            conversation.generation_expires_at = now + timedelta(seconds=self.lease_seconds)
            return True

    def finish(
        self, claim: ArchiveClaim, question: str, response: dict[str, Any], mode: str, status: str,
    ) -> dict[str, Any]:
        with session_scope() as session:
            conversation = session.get(Conversation, claim.conversation_id, with_for_update=True)
            request = session.get(ConversationRequest, (claim.conversation_id, claim.request_id), with_for_update=True)
            if (
                request is None or request.owner != claim.owner or request.status != "running"
                or not self._owns_generation(conversation, claim, _lease_now(session))
            ):
                raise ConversationConflict("此请求的生成权已失效。")
            if status != "failed":
                first = conversation.last_sequence + 1
                session.add_all([
                    ConversationMessage(
                        conversation_id=conversation.id, sequence=first, request_id=claim.request_id,
                        role="user", content=question, mode=mode, status="completed",
                    ),
                    ConversationMessage(
                        conversation_id=conversation.id, sequence=first + 1, request_id=claim.request_id,
                        role="assistant", content=str(response.get("answer") or ""), mode=mode, status=status,
                    ),
                ])
                conversation.last_sequence += 2
                conversation.revision += 1
            request.status = status
            conversation.generation_request_id = None
            conversation.generation_owner = None
            conversation.generation_expires_at = None
            stored = {
                **response, "session_id": conversation.id, "request_id": claim.request_id, "archive_status": status,
                "memory_turns": min(self.max_turns, (conversation.last_sequence - conversation.memory_floor) // 2),
            }
            if status != "failed":
                request.response = stored
            return stored

    def add_turn(self, session_id: str | None, question: str, answer: str, mode: str) -> None:
        # The request boundary commits the turn together with the response and request status.
        pass

    def get_turns(self, session_id: str | None, context_window: int) -> list[dict[str, str]]:
        if not session_id or context_window <= 0:
            return []
        with session_scope() as session:
            conversation = session.get(Conversation, session_id)
            if conversation is None:
                return []
            if conversation.last_sequence == conversation.memory_floor:
                return []
            key = f"rag:archive:{conversation.id}:{conversation.revision}"
            turns = self._cache_get(key)
            if turns is None:
                minimum = max(conversation.memory_floor, conversation.last_sequence - 2 * self.max_turns)
                messages = session.scalars(select(ConversationMessage).where(
                    ConversationMessage.conversation_id == conversation.id,
                    ConversationMessage.sequence > minimum,
                    ConversationMessage.sequence <= conversation.last_sequence,
                ).order_by(ConversationMessage.sequence)).all()
                turns = [
                    _turn(user.content, assistant.content, assistant.mode)
                    for user, assistant in zip(messages[::2], messages[1::2])
                ]
                if self.cache is not None:
                    try:
                        self.cache.set(key, json.dumps(turns, ensure_ascii=False), ex=self.ttl_seconds)
                    except Exception:
                        logger.warning("Could not fill Redis conversation cache")
        return turns[-context_window:]

    def _cache_get(self, key: str) -> list[dict[str, str]] | None:
        if self.cache is None:
            return None
        try:
            raw = self.cache.get(key)
            value = json.loads(raw) if raw is not None else None
            if isinstance(value, list) and all(
                isinstance(turn, dict) and all(isinstance(turn.get(field), str) for field in ("question", "answer", "mode"))
                for turn in value
            ):
                return value
            return None
        except Exception:
            logger.warning("Could not read Redis conversation cache; using PostgreSQL")
            return None

    def history(self, conversation_id: str, before: int | None, limit: int) -> dict[str, Any]:
        with session_scope() as session:
            query = select(ConversationMessage, ConversationRequest.response).join(
                ConversationRequest,
                and_(
                    ConversationRequest.conversation_id == ConversationMessage.conversation_id,
                    ConversationRequest.id == ConversationMessage.request_id,
                ),
            ).where(ConversationMessage.conversation_id == conversation_id)
            if before is not None:
                query = query.where(ConversationMessage.sequence < before)
            rows = session.execute(query.order_by(ConversationMessage.sequence.desc()).limit(limit + 1)).all()
            messages = [
                {
                    "sequence": item.sequence, "request_id": item.request_id, "role": item.role, "content": item.content,
                    "status": item.status, "sources": (response or {}).get("sources", []) if item.role == "assistant" else [],
                }
                for item, response in reversed(rows[:limit])
            ]
        return {"session_id": conversation_id, "messages": messages,
                "next_before": messages[0]["sequence"] if len(rows) > limit else None}

    def count(self, session_id: str | None) -> int:
        with session_scope() as session:
            value = session.get(Conversation, session_id) if session_id else None
            return min(self.max_turns, (value.last_sequence - value.memory_floor) // 2) if value else 0

    def clear(self, session_id: str | None) -> dict[str, Any]:
        key = self._session_key(session_id)
        with session_scope() as session:
            conversation = session.get(Conversation, key, with_for_update=True)
            if conversation is None:
                return {"session_id": key, "removed_turns": 0}
            removed = (conversation.last_sequence - conversation.memory_floor) // 2
            conversation.memory_floor = conversation.last_sequence
            conversation.revision += 1
            return {"session_id": key, "removed_turns": removed}
