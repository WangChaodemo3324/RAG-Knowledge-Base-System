from types import SimpleNamespace
from unittest.mock import Mock

from backend.chat import knowledge_graph
from backend.chat.react_graph import GraphAgentService
from backend.services.memory_store import ShortTermMemory


def test_knowledge_graph_deduplicates_and_preserves_document_scope(monkeypatch):
    llm = Mock()
    llm.invoke.return_value = SimpleNamespace(content='{"queries":["步骤","例外","步骤"]}')
    monkeypatch.setattr(knowledge_graph, "build_llm", Mock(return_value=llm))
    retrieve = Mock(side_effect=[
        [{"parent_id": "main", "source": "guide.md", "index": 1}],
        [{"parent_id": "main", "source": "guide.md", "index": 1},
         {"parent_id": "exception", "source": "guide.md", "index": 1}],
    ])
    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    results = workflow.search("它的步骤以及例外", "它是发布流程", 4, "vector", "guide.md")
    assert [(item["parent_id"], item["index"]) for item in results] == [("main", 1), ("exception", 2)]
    assert [entry.args[0] for entry in retrieve.call_args_list] == ["步骤", "例外"]
    assert all(entry.kwargs["file_name"] == "guide.md" for entry in retrieve.call_args_list)


def test_knowledge_graph_falls_back_to_original_query_when_planning_fails(monkeypatch):
    monkeypatch.setattr(knowledge_graph, "build_llm", Mock(side_effect=RuntimeError("planner unavailable")))
    retrieve = Mock(return_value=[])
    workflow = knowledge_graph.KnowledgeQueryWorkflow({}, retrieve)
    assert workflow.search("它怎么办", "历史", 4, "vector", "") == []
    retrieve.assert_called_once_with("它怎么办", 4, "vector", file_name="")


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
    assert result[0]["source"] == "manual.pdf"
    retrieve.assert_called_once_with("XX-200灯不亮", 4, "vector", file_name="manual.pdf")
