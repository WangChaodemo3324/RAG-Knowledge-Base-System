from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

from backend.services.memory_store import ShortTermMemory, _format_turns, _turn


class RedisShortTermMemory(ShortTermMemory):
    """Store turns and a bounded extractive summary as one Redis value."""

    def __init__(self, client: Any, ttl_seconds: int, max_turns: int = 30) -> None:
        if ttl_seconds <= 0 or max_turns <= 0:
            raise ValueError("Session TTL and maximum turns must be positive")
        self.client = client
        self.ttl_seconds = ttl_seconds
        self.max_turns = max_turns

    def _redis_key(self, session_id: str | None) -> str:
        key = self._session_key(session_id)
        return "rag:session:" + sha256(key.encode("utf-8")).hexdigest()

    @staticmethod
    def _decode(raw: str | bytes | None) -> dict[str, Any]:
        return json.loads(raw) if raw else {"turns": [], "summary": []}

    def add_turn(self, session_id: str | None, question: str, answer: str, mode: str) -> None:
        from redis.exceptions import WatchError

        key = self._redis_key(session_id)
        turn = _turn(question, answer, mode)
        for _ in range(8):
            try:
                with self.client.pipeline() as transaction:
                    transaction.watch(key)
                    session = self._decode(transaction.get(key))
                    history = [*session["turns"], turn]
                    archived = history[:-self.max_turns]
                    summary = [
                        *session["summary"],
                        *(f"问：{item['question'][:120]} / 答：{item['answer'][:200]}" for item in archived),
                    ][-8:]
                    transaction.multi()
                    transaction.set(
                        key, json.dumps({"turns": history[-self.max_turns:], "summary": summary}, ensure_ascii=False),
                        ex=self.ttl_seconds,
                    )
                    transaction.execute()
                    return
            except WatchError:
                continue
        raise RuntimeError("Session changed too many times while saving a turn")

    def get_turns(self, session_id: str | None, context_window: int) -> list[dict[str, str]]:
        if context_window <= 0:
            return []
        return self._decode(self.client.get(self._redis_key(session_id)))["turns"][-context_window:]

    def format_history(self, session_id: str | None, context_window: int) -> str:
        if context_window <= 0:
            return ""
        session = self._decode(self.client.get(self._redis_key(session_id)))
        recent = _format_turns(session["turns"][-context_window:])
        if not session["summary"]:
            return recent
        return "\n".join(["较早对话摘要（摘录）：", *session["summary"], recent])

    def clear(self, session_id: str | None) -> dict[str, Any]:
        session = self._decode(self.client.getdel(self._redis_key(session_id)))
        return {"session_id": self._session_key(session_id), "removed_turns": len(session["turns"])}

    def count(self, session_id: str | None) -> int:
        return len(self._decode(self.client.get(self._redis_key(session_id)))["turns"])
