from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.chat import knowledge_graph
from backend.chat.orchestrator import ChatOrchestrator
from backend.chat.react_graph import GraphAgentService
from backend.knowledge.evidence_context import assemble_evidence
from backend.services.memory_store import ShortTermMemory
from backend.services.qa_service import QAService
from backend.services.routing.answer_route_service import KB_ONLY


def test_knowledge_graph_deduplicates_and_preserves_document_scope(monkeypatch):
    llm = Mock()
    llm.invoke.return_value = SimpleNamespace(content='{"action":"search","queries":["步骤","例外","步骤"]}')
    monkeypatch.setattr(knowledge_graph, "build_llm", Mock(return_value=llm))
    candidates = {
        "步骤": [{"parent_id": "main", "source": "guide.md"}],
        "例外": [{"parent_id": "main", "source": "guide.md"}, {"parent_id": "exception", "source": "guide.md"}],
    }
    retrieve = Mock(side_effect=lambda query, *_args, **_kwargs: candidates[query])
    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    results = workflow.search("它的步骤以及例外", "它是发布流程", 4, "vector", "guide.md")
    assert [(item["parent_id"], item["index"]) for item in results.sources] == [("main", 1), ("exception", 2)]
    assert {entry.args[0] for entry in retrieve.call_args_list} == {"步骤", "例外"}
    assert all(entry.kwargs["file_name"] == "guide.md" for entry in retrieve.call_args_list)


def test_knowledge_graph_falls_back_to_original_query_when_planning_fails(monkeypatch):
    monkeypatch.setattr(knowledge_graph, "build_llm", Mock(side_effect=RuntimeError("planner unavailable")))
    retrieve = Mock(return_value=[])
    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    assert workflow.search("它怎么复位？", "历史", 4, "vector", "").clarification
    retrieve.assert_not_called()
    question = "XX-200 怎么复位？复位失败后怎么排查？"
    assert not workflow.search(question, "历史", 4, "vector", "").clarification
    retrieve.assert_called_once_with(question, 4, "vector", file_name="")


def test_query_planner_skips_self_contained_question_even_with_history(monkeypatch):
    planner = Mock()
    monkeypatch.setattr(knowledge_graph, "build_llm", planner)
    retrieve = Mock(return_value=[])
    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    workflow.search("XX-200 怎么复位？", "正在讨论 XX-300", 4, "vector", "manual.md")
    planner.assert_not_called()
    retrieve.assert_called_once_with("XX-200 怎么复位？", 4, "vector", file_name="manual.md")
    assert workflow.search("它怎么复位？", "", 4, "vector", "").clarification
    planner.assert_not_called()


def test_query_planner_validates_models_and_preserves_exclusions(monkeypatch):
    model = Mock()
    model.invoke.return_value = SimpleNamespace(content='{"action":"search","queries":["XX-300复位","XX-200排查"]}')
    monkeypatch.setattr(knowledge_graph, "build_llm", Mock(return_value=model))
    retrieve = Mock(return_value=[])
    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    question = "XX-200 怎么复位，排除工厂模式；怎么排查？"
    workflow.search(question, "", 4, "vector", "manual.md")
    retrieve.assert_called_once_with(question, 4, "vector", file_name="manual.md")


def test_query_planner_splits_implicit_goals_and_rejects_invented_models(monkeypatch):
    model = Mock()
    model.invoke.return_value = SimpleNamespace(
        content='{"action":"search","queries":["XX-200 复位步骤","XX-200 故障排查"]}',
    )
    monkeypatch.setattr(knowledge_graph, "build_llm", Mock(return_value=model))
    retrieve = Mock(return_value=[])
    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    question = "列出 XX-200 的复位步骤。复位失败后怎么排查？"
    workflow.search(question, "", 4, "vector", "manual.md")
    assert {entry.args[0] for entry in retrieve.call_args_list} == {"XX-200 复位步骤", "XX-200 故障排查"}
    assert all(entry.kwargs["file_name"] == "manual.md" for entry in retrieve.call_args_list)
    retrieve.reset_mock()
    model.invoke.return_value = SimpleNamespace(content='{"action":"search","queries":["XX-999 故障排查"]}')
    outcome = workflow.search("它怎么排查？", "正在讨论 XX-200", 4, "vector", "")
    assert outcome.clarification
    retrieve.assert_not_called()


def test_query_planner_parallel_timeout_keeps_fast_result(monkeypatch):
    model = Mock()
    model.invoke.return_value = SimpleNamespace(content='{"action":"search","queries":["复位步骤","故障排查"]}')
    monkeypatch.setattr(knowledge_graph, "build_llm", Mock(return_value=model))
    monkeypatch.setattr(knowledge_graph, "_SEARCH_TIMEOUT_SECONDS", 0.5)
    both_started = Barrier(2, timeout=2)
    release = Event()
    finished = Event()

    def retrieve(query, *_args, **_kwargs):
        both_started.wait()
        if query == "复位步骤":
            release.wait(3)
            finished.set()
        return [{"parent_id": query, "source": "manual.md", "content": query}]

    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    try:
        result = workflow.search("怎么复位？失败时如何排查？", "", 4, "vector", "")
        assert result.incomplete
        assert [source["parent_id"] for source in result.sources] == ["故障排查"]
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(2)


def test_query_planner_distinguishes_all_failed_from_zero_hits(monkeypatch):
    model = Mock()
    model.invoke.return_value = SimpleNamespace(content='{"action":"search","queries":["复位步骤","故障排查"]}')
    monkeypatch.setattr(knowledge_graph, "build_llm", Mock(return_value=model))
    retrieve = Mock(side_effect=RuntimeError("offline"))
    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    with pytest.raises(RuntimeError, match="子问题检索暂时不可用"):
        workflow.search("怎么复位？失败时如何排查？", "", 4, "vector", "")
    retrieve.side_effect = None
    retrieve.return_value = []
    result = workflow.search("怎么复位？失败时如何排查？", "", 4, "vector", "")
    assert not result.sources and not result.incomplete


def test_query_retrieval_runs_three_goals_with_no_more_than_two_workers(monkeypatch):
    model = Mock()
    model.invoke.return_value = SimpleNamespace(
        content='{"action":"search","queries":["复位步骤","故障排查","验收标准"]}',
    )
    monkeypatch.setattr(knowledge_graph, "build_llm", Mock(return_value=model))
    two_started = Barrier(2, timeout=3)
    lock = Lock()
    active = 0
    peak = 0

    def retrieve(query, *_args, **_kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if query != "验收标准":
                two_started.wait()
            return [{"parent_id": query, "source": "manual.md"}]
        finally:
            with lock:
                active -= 1

    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    result = workflow.search("复位步骤、故障排查以及验收标准。", "", 3, "vector", "")
    assert peak == 2
    assert [source["parent_id"] for source in result.sources] == ["复位步骤", "故障排查", "验收标准"]


def test_query_evidence_budget_preserves_room_for_second_goal():
    first = {"parent_id": "a", "source": "manual.md", "content": "A" * 100}
    second = {"parent_id": "b", "source": "manual.md", "content": "B" * 100}
    combined = knowledge_graph.KnowledgeQueryWorkflow._combine({"candidates": [[first], [second]], "top_k": 2})
    sources, context = assemble_evidence(combined["sources"], budget=40, measure=len)
    assert [source["parent_id"] for source in sources] == ["a", "b"]
    assert all("_query_coverage" not in source for source in sources)
    assert len(context) <= 40


def test_query_evidence_coverage_ignores_below_threshold_candidates():
    first = {"parent_id": "a", "source": "manual.md", "rerank_score": 0.8}
    second = {"parent_id": "b", "source": "manual.md", "rerank_score": 0.4}
    weak = {"parent_id": "c", "source": "manual.md", "rerank_score": 0.1}
    combined = knowledge_graph.KnowledgeQueryWorkflow._combine({"candidates": [[first, second], [weak]], "top_k": 2})
    assert [source["parent_id"] for source in combined["sources"]] == ["a", "b"]


def test_auto_chat_reuses_planned_retrieval(monkeypatch):
    memory = ShortTermMemory()
    memory.add_turn("default", "XX-200 是什么？", "一款控制器。", "chat")
    qa = QAService({"api_key": "test", "model": "test"}, Mock(), memory)
    planner = Mock()
    planner.invoke.return_value = SimpleNamespace(content='{"action":"search","queries":["XX-200 如何复位"]}')
    monkeypatch.setattr(knowledge_graph, "build_llm", Mock(return_value=planner))
    retrieval = Mock(return_value=[{"source": "manual.md", "parent_id": "p", "content": "按复位键。"}])
    qa.query_workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieval)
    answer_model = Mock()
    answer_model.invoke.return_value = SimpleNamespace(content="按复位键。[1]")
    monkeypatch.setattr("backend.services.qa_service.build_llm", Mock(return_value=answer_model))
    router = Mock()
    router.route_question.return_value = {"route": KB_ONLY, "route_reason": "知识库"}
    orchestrator = ChatOrchestrator(qa, Mock(), router)
    result = orchestrator.auto_chat("它怎么复位？")
    assert result["answer"] == "按复位键。[1]"
    planner.invoke.assert_called_once()
    retrieval.assert_called_once_with("XX-200 如何复位", 4, "hybrid_rerank", file_name="")


def test_graph_agent_keeps_private_queries_local_until_finish():
    knowledge = Mock()
    knowledge.search.return_value = [{"source": "guide.md", "preview": "本地条款"}]
    web = Mock()
    agent = GraphAgentService({"api_key": "test"}, knowledge, ShortTermMemory(), web)
    agent._choose_action = Mock(side_effect=[
        {"action": "web_search", "query": "需要找的规则", "reason": ""},
        {"action": "finish", "query": "", "reason": ""},
    ])
    agent._answer = Mock(side_effect=lambda question, history, sources, trace, *args: {"trace": trace, "sources": sources})
    result = agent.chat("公司内部制度如何规定？", max_steps=3)
    assert [entry["action"] for entry in result["trace"]] == ["local_search", "finish"]
    assert result["sources"][0]["index"] == 1
    web.run_with_trace.assert_not_called()


def test_graph_agent_stops_on_step_limit_after_tool_failure():
    knowledge = Mock()
    knowledge.search.side_effect = RuntimeError("failed")
    agent = GraphAgentService({"api_key": "test"}, knowledge, ShortTermMemory(), Mock())
    agent._choose_action = Mock(return_value={"action": "local_search", "query": "规则", "reason": ""})
    agent._answer = Mock(side_effect=lambda question, history, sources, trace, *args: trace)
    result = agent.chat("怎么回滚", max_steps=2)
    assert [entry["status"] for entry in result] == ["error", "error"]
    assert knowledge.search.call_count == 2


def test_knowledge_graph_falls_back_to_documents_if_neo4j_is_unavailable():
    retrieve = Mock(return_value=[{"source": "manual.pdf", "parent_id": "p1"}])
    relationship_search = Mock(side_effect=RuntimeError("Neo4j temporarily unavailable"))
    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve, relationship_search)
    result = workflow.search("XX-200灯不亮", "", 4, "vector", "manual.pdf")
    assert result.sources[0]["source"] == "manual.pdf"
    retrieve.assert_called_once_with("XX-200灯不亮", 4, "vector", file_name="manual.pdf")
