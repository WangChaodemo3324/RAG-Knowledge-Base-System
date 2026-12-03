from __future__ import annotations

import os
import re
from functools import lru_cache
from typing import Any

from sqlalchemy import select

from backend.core.config import NEO4J_URI
from backend.db import session_scope
from backend.db.models import ChildChunk, DocumentRecord, ParentChunk
from backend.indexing import pg_store
from backend.knowledge.index_read_view import require_search_version
from backend.knowledge.source_utils import doc_to_source

_MANUAL = "XX-200智能网关产品手册.pdf"
_SYMPTOMS = {
    "PWR灯不亮": ("pwr灯不亮", "电源灯不亮"),
    "SYS灯持续闪烁超过3分钟": ("sys灯", "系统灯闪烁"),
    "无法访问管理界面": ("无法访问管理界面", "打不开管理界面"),
    "Modbus采集超时": ("modbus采集超时", "modbus超时"),
    "数据上报中断": ("数据上报中断",),
    "CPU占用率持续>90%": ("cpu占用", "cpu过高"),
    "设备频繁重启": ("频繁重启", "反复重启"),
    "5G模组无法注册网络": ("5g模组无法注册", "5g无法注册"),
}

_UPSERT = """
UNWIND $facts AS row
MERGE (product:RagProduct {model: 'XX-200'})
MERGE (symptom:RagSymptom {model: 'XX-200', label: row.symptom})
MERGE (product)-[:HAS_SYMPTOM]->(symptom)
MERGE (evidence:RagEvidence {generation_id: $generation_id, child_id: row.child_id, symptom: row.symptom})
SET evidence.file_name = $file_name, evidence.cause = row.cause, evidence.indexed_at = timestamp()
MERGE (symptom)-[:DOCUMENTED_BY]->(evidence)
MERGE (resolution:RagResolution {text: row.resolution})
MERGE (evidence)-[:RECOMMENDS]->(resolution)
RETURN count(evidence) AS stored
"""

_SEARCH = """
MATCH (:RagProduct {model: 'XX-200'})-[:HAS_SYMPTOM]->(s:RagSymptom)
      -[:DOCUMENTED_BY]->(e:RagEvidence)-[:RECOMMENDS]->(r:RagResolution)
WHERE e.generation_id = $generation_id
  AND ($file_name = '' OR e.file_name = $file_name)
  AND (size($symptoms) = 0 OR s.label IN $symptoms)
RETURN e.child_id AS child_id, s.label AS symptom, e.cause AS cause, r.text AS resolution
ORDER BY e.indexed_at DESC, child_id, symptom
LIMIT 64
"""


class KnowledgeGraphError(RuntimeError):
    pass


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def extract_manual_facts(file_name: str, child_rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    if file_name != _MANUAL:
        return []
    facts = {}
    for child in child_rows:
        lines = [line.strip() for line in child["content"].splitlines() if line.strip()]
        if not {"故障现象", "可能原因", "解决方案"}.issubset(lines):
            continue
        for index, line in enumerate(lines[:-2]):
            if line in _SYMPTOMS:
                facts.setdefault(line, {
                    "child_id": child["child_id"], "symptom": line, "cause": lines[index + 1],
                    "resolution": lines[index + 2],
                })
    return list(facts.values())


class Neo4jKnowledgeGraph:
    def __init__(self, driver: Any, database: str) -> None:
        self.driver = driver
        self.database = database

    def index_file(self, generation_id: int, file_name: str, child_rows: list[dict[str, Any]]) -> None:
        from neo4j import Query

        facts = extract_manual_facts(file_name, child_rows)
        if not facts:
            return
        try:
            rows, _, _ = self.driver.execute_query(
                Query(_UPSERT, timeout=10), generation_id=generation_id, file_name=file_name, facts=facts,
                database_=self.database,
            )
            if not rows or rows[0]["stored"] != len(facts):
                raise KnowledgeGraphError("Neo4j did not write every manual fact")
        except Exception as exc:
            raise KnowledgeGraphError("Could not build the Neo4j document relations") from exc

    def search(self, question: str, top_k: int, file_name: str = "") -> list[dict[str, Any]]:
        from neo4j import Query

        query = _compact(question)
        if (file_name and file_name != _MANUAL) or ("xx-200" not in query and file_name != _MANUAL):
            return []
        symptoms = [label for label, aliases in _SYMPTOMS.items() if any(alias in query for alias in aliases)]
        if not symptoms and "常见故障" not in query:
            return []
        with session_scope() as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            active = require_search_version(session)
            facts, _, _ = self.driver.execute_query(
                Query(_SEARCH, timeout=8), generation_id=active.id, file_name=file_name, symptoms=symptoms,
                database_=self.database, routing_="r",
            )
            if not facts:
                return []
            ids = {fact["child_id"] for fact in facts}
            rows = session.execute(
                select(ChildChunk.child_id, ChildChunk.content, ParentChunk.parent_id, DocumentRecord.file_name)
                .join(ParentChunk, ChildChunk.parent_pk == ParentChunk.id)
                .join(DocumentRecord, ChildChunk.document_id == DocumentRecord.id)
                .where(
                    ChildChunk.version_id == active.id, ChildChunk.child_id.in_(ids), DocumentRecord.file_name == _MANUAL,
                )
            )
            candidates = {
                child_id: {"child_id": child_id, "parent_id": parent_id, "content": content, "file_name": name,
                           "graph_evidence": []}
                for child_id, content, parent_id, name in rows
            }
            ordered_candidates = {}
            for fact in facts:
                item = candidates.get(fact["child_id"])
                if item is not None:
                    item["graph_evidence"].append({key: fact[key] for key in ("symptom", "cause", "resolution")})
                    ordered_candidates.setdefault(fact["child_id"], item)
            sources = pg_store.expand_children_to_parents(
                session, active.id, list(ordered_candidates.values()), top_k=top_k, extra_child_fields=("graph_evidence",),
            )
        return [doc_to_source(source, index) for index, source in enumerate(sources, 1)]


@lru_cache(maxsize=1)
def get_knowledge_graph() -> Neo4jKnowledgeGraph | None:
    if not NEO4J_URI:
        return None
    from neo4j import GraphDatabase

    driver = GraphDatabase.driver(
        NEO4J_URI,
        auth=(os.getenv("RAG_NEO4J_USER", "neo4j"), os.environ["RAG_NEO4J_PASSWORD"]),
        connection_timeout=5,
        max_transaction_retry_time=5,
    )
    return Neo4jKnowledgeGraph(driver, os.getenv("RAG_NEO4J_DATABASE", "neo4j"))
