from __future__ import annotations

import logging
from collections.abc import Callable
from itertools import zip_longest
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from backend.core.llm_client import build_llm
from backend.knowledge.source_utils import parse_json_object

logger = logging.getLogger(__name__)


class KnowledgeState(TypedDict):
    question: str
    history: str
    top_k: int
    retrieval_mode: str
    file_name: str
    queries: list[str]
    candidates: list[list[dict[str, Any]]]
    sources: list[dict[str, Any]]


class KnowledgeQueryWorkflow:
    def __init__(
        self, config: dict[str, str], retrieve: Callable[..., list[dict[str, Any]]],
        relationship_search: Callable[..., list[dict[str, Any]]] | None = None,
    ) -> None:
        self.config = config
        self.retrieve = retrieve
        self.relationship_search = relationship_search
        builder = StateGraph(KnowledgeState)
        builder.add_node("plan_queries", self._plan_queries)
        builder.add_node("retrieve", self._retrieve)
        builder.add_node("combine", self._combine)
        builder.add_edge(START, "plan_queries")
        builder.add_edge("plan_queries", "retrieve")
        builder.add_edge("retrieve", "combine")
        builder.add_edge("combine", END)
        self.workflow = builder.compile()

    def _plan_queries(self, state: KnowledgeState) -> dict[str, list[str]]:
        question, history = state["question"], state["history"]
        looks_compound = any(marker in question for marker in ("分别", "以及", "同时", "另外", "；", ";"))
        if not history and not looks_compound:
            return {"queries": [question]}
        try:
            llm = build_llm(self.config, reasoning=False, timeout=15)
            response = llm.invoke([
                SystemMessage(content=(
                    "你负责为企业知识库生成检索问题。用历史对话补全指代。"
                    "只有多个独立目标才拆分，最多三个查询。保留用户提及的型号、编号和范围。"
                    '不要生成答案。只输出 JSON，例如 {"queries":["查询1","查询2"]}。'
                )),
                HumanMessage(content=f"历史：{history}\n当前问题：{question}"),
            ])
            value = parse_json_object(str(response.content)).get("queries")
            if isinstance(value, list):
                queries = list(dict.fromkeys(item.strip() for item in value if isinstance(item, str) and item.strip()))
                if queries and all(len(query) <= 600 for query in queries[:3]):
                    return {"queries": queries[:3]}
        except Exception:
            logger.exception("Knowledge query planning failed")
        return {"queries": [question]}

    def _retrieve(self, state: KnowledgeState) -> dict[str, list[list[dict[str, Any]]]]:
        results = []
        for query in state["queries"]:
            related = []
            if self.relationship_search:
                try:
                    related = self.relationship_search(query, state["top_k"], file_name=state["file_name"])
                except Exception:
                    logger.exception("Neo4j retrieval failed; continuing with document retrieval")
            results.append(
                related or self.retrieve(query, state["top_k"], state["retrieval_mode"], file_name=state["file_name"])
            )
        return {"candidates": results}

    @staticmethod
    def _combine(state: KnowledgeState) -> dict[str, list[dict[str, Any]]]:
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for rank_group in zip_longest(*state["candidates"]):
            for candidate in rank_group:
                if candidate is None:
                    continue
                key = (
                    str(candidate.get("source") or candidate.get("file_name") or ""),
                    str(candidate.get("parent_id") or candidate.get("chunk_id") or candidate.get("content") or ""),
                )
                merged.setdefault(key, candidate)
        return {"sources": [
            {**item, "index": index}
            for index, item in enumerate(list(merged.values())[:state["top_k"]], 1)
        ]}

    def search(
        self, question: str, history: str, top_k: int, retrieval_mode: str, file_name: str,
    ) -> list[dict[str, Any]]:
        return self.workflow.invoke({
            "question": question, "history": history, "top_k": top_k,
            "retrieval_mode": retrieval_mode, "file_name": file_name,
        })["sources"]
