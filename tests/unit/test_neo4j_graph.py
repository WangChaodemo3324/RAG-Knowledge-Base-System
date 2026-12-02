from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

from backend.knowledge import neo4j_graph

MANUAL = "XX-200智能网关产品手册.pdf"


def test_extracts_supported_table_with_child_provenance():
    child = {
        "child_id": "child-a",
        "content": "故障现象\n可能原因\n解决方案\nPWR灯不亮\n电源未接通\n检查电源连接\n",
    }
    assert neo4j_graph.extract_manual_facts(MANUAL, [child, child]) == [{
        "child_id": "child-a", "symptom": "PWR灯不亮", "cause": "电源未接通", "resolution": "检查电源连接",
    }]
    assert neo4j_graph.extract_manual_facts("other.pdf", [child]) == []


def test_only_postgresql_visible_graph_evidence_can_be_cited(monkeypatch):
    driver = Mock()
    driver.execute_query.return_value = ([
        {"child_id": "retired", "symptom": "PWR灯不亮", "cause": "旧版原因", "resolution": "旧版建议"},
        {"child_id": "public", "symptom": "PWR灯不亮", "cause": "电源未接通", "resolution": "检查电源连接"},
    ], None, None)
    session = Mock()
    session.execute.return_value = [("public", "发布的证据", "parent", MANUAL)]

    @contextmanager
    def session_scope():
        yield session

    monkeypatch.setattr(neo4j_graph, "session_scope", session_scope)
    monkeypatch.setattr(neo4j_graph.pg_store, "require_active_version", lambda *_: SimpleNamespace(id=4))
    expand = Mock(return_value=[{"content": "发布的证据", "parent_id": "parent", "file_name": MANUAL}])
    monkeypatch.setattr(neo4j_graph.pg_store, "expand_children_to_parents", expand)
    graph = neo4j_graph.Neo4jKnowledgeGraph(driver, "neo4j")
    assert graph.search("XX-200 的 PWR 灯不亮", 4)[0]["source"] == MANUAL
    assert driver.execute_query.call_args.kwargs["generation_id"] == 4
    assert [candidate["child_id"] for candidate in expand.call_args.args[2]] == ["public"]
    driver.reset_mock()
    assert graph.search("XX-200 的 PWR 灯不亮", 4, file_name="other.md") == []
    driver.execute_query.assert_not_called()
