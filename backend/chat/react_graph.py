from __future__ import annotations

import logging
from typing import Any

from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from backend.knowledge.knowledge_base import KnowledgeBase
from backend.services.agent_service import ReactAgentService
from backend.services.memory_store import ShortTermMemory
from backend.services.routing.feature_extractor import QueryFeatureExtractor
from backend.tools.web_search_tool import WebSearchTool

logger = logging.getLogger(__name__)


class AgentState(TypedDict):
    question: str
    history: str
    top_k: int
    max_steps: int
    step: int
    decision: dict[str, str]
    sources: list[dict[str, Any]]
    trace: list[dict[str, Any]]
    private_context: bool


class GraphAgentService(ReactAgentService):
    def __init__(
        self, config: dict[str, str], knowledge_base: KnowledgeBase, memory: ShortTermMemory,
        web_search_tool: WebSearchTool | None = None,
    ) -> None:
        super().__init__(config, knowledge_base, memory, web_search_tool)
        self.features = QueryFeatureExtractor()
        graph = StateGraph(AgentState)
        graph.add_node("decide", self._decide)
        graph.add_node("act", self._act)
        graph.add_edge(START, "decide")
        graph.add_edge("decide", "act")
        graph.add_conditional_edges("act", self._next, {"decide": "decide", "done": END})
        self.workflow = graph.compile()

    def _decide(self, state: AgentState) -> dict[str, Any]:
        step = state["step"] + 1
        decision = self._choose_action(
            state["question"], state["sources"], state["history"], step, state["max_steps"],
        )
        query_features = self.features.extract(decision["query"])
        if decision["action"] == "web_search" and (state["private_context"] or query_features.has_private_internal_hint):
            decision = {"action": "local_search", "query": decision["query"], "reason": "内部问题限定本地检索。"}
        return {"step": step, "decision": decision}

    def _act(self, state: AgentState) -> dict[str, Any]:
        sources, trace = list(state["sources"]), list(state["trace"])
        decision = state["decision"]
        try:
            self._perform_action(decision, state["step"], state["top_k"], sources, trace)
        except RuntimeError:
            logger.exception("Agent tool %s failed", decision["action"])
            trace.append({
                "step": state["step"], "action": decision["action"], "query": decision["query"],
                "reason": decision.get("reason", ""), "summary": "工具暂时不可用。", "status": "error",
            })
        return {"sources": sources, "trace": trace}

    @staticmethod
    def _next(state: AgentState) -> str:
        return "done" if state["step"] >= state["max_steps"] or state["decision"]["action"] == "finish" else "decide"

    def chat(
        self, question: str, top_k: int = 4, reasoning: bool = False, session_id: str = "default",
        use_memory: bool = True, context_window: int = 4, max_steps: int = 3,
    ) -> dict[str, Any]:
        self._ensure_api_key()
        history = self.memory.format_history(session_id, context_window) if use_memory else ""
        max_steps = max(1, min(max_steps, 5))
        with self.read_view():
            state = self.workflow.invoke(
                {
                    "question": question, "top_k": top_k, "max_steps": max_steps, "step": 0,
                    "history": history, "sources": [], "trace": [],
                    "private_context": self.features.extract(f"{question}\n{history}").has_private_internal_hint,
                },
                config={"recursion_limit": 2 * max_steps + 2},
            )
        return self._answer(
            question, history, state["sources"], state["trace"], reasoning, session_id, use_memory, context_window,
        )
