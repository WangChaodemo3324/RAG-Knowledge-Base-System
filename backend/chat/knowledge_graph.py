from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from contextvars import copy_context
from dataclasses import dataclass, field
from threading import BoundedSemaphore
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from backend.core import metrics
from backend.core.llm_client import build_llm
from backend.knowledge.source_utils import parse_json_object
from backend.services.routing.evidence_checker import DEFAULT_RERANK_SCORE_THRESHOLD

logger = logging.getLogger(__name__)
_SEARCH_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="knowledge-subquery")
_SEARCH_SLOTS = BoundedSemaphore(8)
_SEARCH_TIMEOUT_SECONDS = 12.0
_MAX_QUERIES = 3
_REFERENCE = re.compile(
    r"(?<!其)它(?:们)?|这个|那个|上述|上面|前者|后者|同一个|"
    r"该(?:型号|设备|产品|流程)|^(?:那(?:么|[，,]|失败|如果|怎么|如何|原因|步骤|再)|失败后|还有|然后|以及)"
)
_COMPOUND = re.compile(
    r"分别|以及|同时|另外|并且|然后|还要|；|;|[。！？!?\n]\s*[^\s。！？!?]|"
    r"[，,]\s*(?:再|列出|说明|比较)|、.{0,6}(?:如何|怎么)"
)
_MODEL_NUMBER = re.compile(r"(?<![\w-])[A-Za-z]+(?:-[A-Za-z0-9]+)*-?\d+[A-Za-z0-9]*(?![\w-])", re.ASCII)
_EXCLUSION = re.compile(r"(?:不要|不含|排除|不包括|仅限|只查)\s*([^，。！？；,!?;\n]{1,50})")
_STANDALONE = re.compile(r"^.{2,}?(?:的复位|的步骤|怎么|如何|能否|是否|是什么|有哪些|多少钱|在哪里|几点)|^(?:如何|怎么|什么是|解释|介绍|列出|比较).{3,}|^.{2,}(?:是什么|在哪里|多少钱|有哪些)")
_CLARIFICATION = "请补充你指的对象或型号，我再帮你查。"


@dataclass
class KnowledgeSearch:
    sources: list[dict[str, Any]] = field(default_factory=list)
    clarification: str = ""
    incomplete: bool = False


class KnowledgeState(TypedDict):
    question: str
    history: str
    top_k: int
    retrieval_mode: str
    file_name: str
    queries: list[str]
    candidates: list[list[dict[str, Any]]]
    sources: list[dict[str, Any]]
    clarification: str
    incomplete: bool


class KnowledgeQueryWorkflow:
    def __init__(
        self, config: dict[str, str], retrieve: Callable[..., list[dict[str, Any]]],
        relationship_search: Callable[..., list[dict[str, Any]]] | None = None,
    ) -> None:
        self.config = config
        self.retrieve = retrieve
        self.relationship_search = relationship_search
        self.read_view = nullcontext
        builder = StateGraph(KnowledgeState)
        builder.add_node("plan_queries", self._plan_queries)
        builder.add_node("retrieve", self._retrieve)
        builder.add_node("combine", self._combine)
        builder.add_edge(START, "plan_queries")
        builder.add_conditional_edges(
            "plan_queries", lambda state: "clarify" if state["clarification"] else "search",
            {"clarify": END, "search": "retrieve"},
        )
        builder.add_edge("retrieve", "combine")
        builder.add_edge("combine", END)
        self.workflow = builder.compile()

    def _plan_queries(self, state: KnowledgeState) -> dict[str, Any]:
        question, history = state["question"], state["history"]
        started = time.perf_counter()
        text = question.strip()
        depends_on_history = bool(_REFERENCE.search(text)) or text.rstrip("？?。") in {"怎么办", "为什么", "那怎么办", "怎么复位"}
        looks_compound = bool(_COMPOUND.search(text))
        standalone = not depends_on_history and bool(_STANDALONE.search(text))
        original = {"queries": [question], "clarification": ""}
        clarify = {"queries": [], "clarification": _CLARIFICATION}
        if not history and depends_on_history and not _MODEL_NUMBER.search(text):
            metrics.record_stage("query_plan_clarify", 0)
            return clarify
        if not looks_compound and (standalone or (not history and not depends_on_history)):
            metrics.record_stage("query_plan_direct", 0)
            return original
        try:
            llm = build_llm(self.config, reasoning=False, timeout=15, max_retries=0)
            response = llm.invoke([
                SystemMessage(content=(
                    "你为企业知识库规划检索。用历史补全指代，也要理解用户对上一轮澄清的简短补充。"
                    "当前问题已经写明的对象优先。只有多个独立取证目标才拆分，最多三个查询。"
                    "每条查询可以独立检索，保留各自应有的型号、编号、范围和排除条件。"
                    '只输出 JSON。可检索时返回 {"action":"search","queries":["独立查询"]}。'
                    '对象仍不明确时返回 {"action":"clarify"}。'
                )),
                HumanMessage(content=f"历史：{history}\n当前问题：{question}"),
            ])
            result = parse_json_object(str(response.content))
            if result.get("action") == "clarify":
                metrics.record_stage("query_plan_clarify", (time.perf_counter() - started) * 1000)
                return clarify
            queries = self._validated_queries(result, text, history)
            if queries:
                metrics.record_stage("query_plan_model", (time.perf_counter() - started) * 1000)
                return {"queries": queries, "clarification": ""}
        except Exception:
            logger.warning("Knowledge query planning call failed")
        metrics.record_stage("query_plan_fallback", (time.perf_counter() - started) * 1000)
        return clarify if depends_on_history or (history and not standalone and not looks_compound) else original

    @staticmethod
    def _validated_queries(result: dict[str, Any], question: str, history: str) -> list[str]:
        value = result.get("queries")
        if result.get("action") != "search" or not isinstance(value, list):
            return []
        queries = list(dict.fromkeys(item.strip() for item in value if isinstance(item, str) and item.strip()))
        if not 1 <= len(queries) <= _MAX_QUERIES or any(len(query) > 600 for query in queries):
            return []
        combined = "\n".join(queries)
        required_models = {match.group().casefold() for match in _MODEL_NUMBER.finditer(question)}
        known_models = required_models | {match.group().casefold() for match in _MODEL_NUMBER.finditer(history)}
        seen_models = {match.group().casefold() for match in _MODEL_NUMBER.finditer(combined)}
        if not required_models <= seen_models <= known_models:
            return []
        if len(required_models) == 1 and any(required_models.isdisjoint(
            match.group().casefold() for match in _MODEL_NUMBER.finditer(query)
        ) for query in queries):
            return []
        if any(match.group() not in combined for match in _EXCLUSION.finditer(question)):
            return []
        if any(_REFERENCE.search(query) for query in queries):
            return []
        return queries

    def _retrieve_one(self, state: KnowledgeState, query: str) -> list[dict[str, Any]]:
        if self.relationship_search:
            try:
                related = self.relationship_search(query, state["top_k"], file_name=state["file_name"])
                if related:
                    return related
            except Exception:
                logger.warning("Neo4j retrieval failed; continuing with document retrieval")
        return self.retrieve(query, state["top_k"], state["retrieval_mode"], file_name=state["file_name"])

    def _retrieve(self, state: KnowledgeState) -> dict[str, Any]:
        with self.read_view():
            return self._retrieve_queries(state)

    def _retrieve_queries(self, state: KnowledgeState) -> dict[str, Any]:
        queries = state["queries"]
        if len(queries) == 1:
            return {"candidates": [self._retrieve_one(state, queries[0])], "incomplete": False}
        started = time.perf_counter()
        deadline = started + _SEARCH_TIMEOUT_SECONDS
        next_index = 0
        pending: dict[Future, int] = {}
        results = [[] for _ in queries]
        completed = 0
        try:
            while time.perf_counter() < deadline:
                while len(pending) < 2 and next_index < len(queries):
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        break
                    if not _SEARCH_SLOTS.acquire(timeout=0 if pending else remaining):
                        break
                    try:
                        context = copy_context()
                        future = _SEARCH_POOL.submit(context.run, self._retrieve_one, state, queries[next_index])
                    except BaseException:
                        _SEARCH_SLOTS.release()
                        raise
                    future.add_done_callback(lambda _: _SEARCH_SLOTS.release())
                    pending[future] = next_index
                    next_index += 1
                if not pending:
                    break
                done, _ = wait(pending, timeout=max(0.0, deadline - time.perf_counter()), return_when=FIRST_COMPLETED)
                for future in done:
                    index = pending.pop(future)
                    try:
                        results[index] = future.result()
                        completed += 1
                    except Exception:
                        logger.warning("Knowledge subquery retrieval failed")
        finally:
            for future in pending:
                future.cancel()
        incomplete = completed != len(queries)
        elapsed = (time.perf_counter() - started) * 1000
        if not completed:
            metrics.record_stage("subquery_retrieval_failed", elapsed)
            raise RuntimeError("知识库子问题检索暂时不可用，请稍后重试。")
        metrics.record_stage("subquery_retrieval_partial" if incomplete else "subquery_retrieval", elapsed)
        return {"candidates": results, "incomplete": incomplete}

    @staticmethod
    def _combine(state: KnowledgeState) -> dict[str, list[dict[str, Any]]]:
        merged: dict[tuple[str, str], tuple[dict[str, Any], dict[int, int]]] = {}
        multiple_goals = len(state["candidates"]) > 1
        for goal, group in enumerate(state["candidates"]):
            eligible = [candidate for candidate in group if not multiple_goals or _passes_relevance_gate(candidate)]
            for rank, candidate in enumerate(eligible, 1):
                key = (
                    str(candidate.get("source") or candidate.get("file_name") or ""),
                    str(candidate.get("parent_id") or candidate.get("chunk_id") or candidate.get("content") or ""),
                )
                previous, ranks = merged.get(key, (candidate, {}))
                if ranks and min(ranks.values()) <= rank:
                    candidate = previous
                ranks.setdefault(goal, rank)
                merged[key] = (candidate, ranks)
        ordered = sorted(merged.values(), key=lambda item: min(item[1].values()))
        selected = []
        uncovered = {goal for _, ranks in ordered for goal in ranks}
        while uncovered and len(selected) < state["top_k"]:
            best = max(range(len(ordered)), key=lambda index: sum(
                goal in uncovered and rank <= 2 for goal, rank in ordered[index][1].items()
            ))
            candidate, ranks = ordered.pop(best)
            selected.append({**candidate, "_query_coverage": True} if multiple_goals else candidate)
            uncovered.difference_update(goal for goal, rank in ranks.items() if rank <= 2)
        selected.extend(candidate for candidate, _ in ordered[:state["top_k"] - len(selected)])
        return {"sources": [
            {**item, "index": index}
            for index, item in enumerate(selected, 1)
        ]}

    def search(
        self, question: str, history: str, top_k: int, retrieval_mode: str, file_name: str,
    ) -> KnowledgeSearch:
        result = self.workflow.invoke({
            "question": question, "history": history, "top_k": top_k,
            "retrieval_mode": retrieval_mode, "file_name": file_name,
        })
        return KnowledgeSearch(result.get("sources", []), result["clarification"], result.get("incomplete", False))


def _passes_relevance_gate(candidate: dict[str, Any]) -> bool:
    score = candidate.get("rerank_score")
    try:
        return float(score) >= DEFAULT_RERANK_SCORE_THRESHOLD
    except (TypeError, ValueError):
        return True
