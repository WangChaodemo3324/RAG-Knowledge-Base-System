from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from backend.core import metrics
from backend.core.config import DATA_DIR, EXTERNAL_SEARCH_ENABLED
from backend.db import session_scope
from backend.db.models import IndexVersion
from backend.indexing import pg_store
from backend.indexing.embedding_provider import get_embedding
from backend.indexing.external_search import ExternalSearchError, indexes_for_generation
from backend.indexing.index_pipeline import IndexPipeline
from backend.knowledge.external_retrieval import canonical_children, search_snapshot
from backend.knowledge.index_read_view import current_read_view, require_search_version
from backend.knowledge.source_utils import doc_to_source

_CHILD_SCORE_FIELDS = (
    "rrf_score",
    "rerank_score",
    "rerank_model",
    "vector_rank",
    "bm25_rank",
    "retrievers",
    "retrieval_mode",
    "retrieval_engine",
)
logger = logging.getLogger(__name__)
_EXTERNAL_READ_ERRORS = (ExternalSearchError, httpx.HTTPError, ValueError, KeyError, TypeError)


class KnowledgeBase:
    """Online retrieval facade backed by PostgreSQL + pgvector (IndexPipeline writes)."""

    def __init__(self, data_dir: Path = DATA_DIR, embedding: Any | None = None) -> None:
        self.data_dir = data_dir
        self.pipeline = IndexPipeline(data_dir, embedding=embedding)

    def external_hybrid_candidates(
        self, query: str, top_k: int, vector_top_k: int, keyword_top_k: int, rrf_k: int, file_name: str,
    ) -> list[dict[str, Any]] | None:
        if not EXTERNAL_SEARCH_ENABLED:
            return None
        with session_scope() as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            version = require_search_version(session)
            if not version.external_search_ready:
                return None
            vector = self._query_embedding(query)
            try:
                milvus, elasticsearch = indexes_for_generation(version.name)
                candidates, failed = search_snapshot(
                    session, version.id, milvus, elasticsearch, query, vector, top_k, file_name,
                    vector_top_k=vector_top_k, keyword_top_k=keyword_top_k, rrf_k=rrf_k,
                )
            except _EXTERNAL_READ_ERRORS:
                logger.exception("Failed to access the published external search indexes")
                return None
            return [
                {**candidate, "generation_id": version.id, "retrieval_engine": "milvus+elasticsearch",
                 "external_engines_failed": failed}
                for candidate in candidates
            ] or None

    def external_keyword_candidates(
        self, query: str, top_k: int, file_name: str = "",
    ) -> list[dict[str, Any]] | None:
        if not EXTERNAL_SEARCH_ENABLED:
            return None
        with session_scope() as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            version = require_search_version(session)
            if not version.external_search_ready:
                return None
            try:
                _, elasticsearch = indexes_for_generation(version.name)
                hits = dict(elasticsearch.search(query, top_k * 3, file_name))
            except _EXTERNAL_READ_ERRORS:
                logger.exception("Elasticsearch keyword retrieval failed")
                return None
            rows = canonical_children(session, version.id, set(hits), file_name)
            return [
                {**rows[key], "score": score, "retrieval_engine": "elasticsearch"}
                for key, score in hits.items() if key in rows
            ][:top_k] or None

    @staticmethod
    def _query_embedding(query: str) -> list[float]:
        started = time.perf_counter()
        vector = get_embedding().embed_query(query)
        metrics.record_stage("embedding_ms", (time.perf_counter() - started) * 1000)
        return vector

    def _vector_children(
        self, session: Session, version: IndexVersion, vector: list[float], top_k: int, file_name: str,
    ) -> list[dict[str, Any]]:
        if EXTERNAL_SEARCH_ENABLED and version.external_search_ready:
            try:
                milvus, _ = indexes_for_generation(version.name)
                hits = milvus.search(vector, top_k * 3, file_name)
            except _EXTERNAL_READ_ERRORS:
                logger.exception("Milvus vector retrieval failed")
            else:
                rows = canonical_children(session, version.id, set(hits), file_name)
                results = [
                    {**rows[key], "retrieval_engine": "milvus"}
                    for key in dict.fromkeys(hits) if key in rows
                ][:top_k]
                if results:
                    return results
        return pg_store.search_children(session, version.id, vector, top_k=top_k, file_name=file_name)

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def search(self, query: str, top_k: int = 4, file_name: str = "") -> list[dict[str, Any]]:
        query_embedding = self._query_embedding(query)
        with session_scope() as session:
            if EXTERNAL_SEARCH_ENABLED:
                session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            version = require_search_version(session)
            candidates = self._vector_children(session, version, query_embedding, top_k * 3, file_name)
            expanded = pg_store.expand_children_to_parents(
                session, version.id, candidates, top_k=top_k, extra_child_fields=_CHILD_SCORE_FIELDS
            )
        return [doc_to_source(item, i + 1) for i, item in enumerate(expanded)]

    def search_children(self, query: str, top_k: int = 10, file_name: str = "") -> list[dict[str, Any]]:
        query_embedding = self._query_embedding(query)
        started = time.perf_counter()
        with session_scope() as session:
            if EXTERNAL_SEARCH_ENABLED:
                session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            version = require_search_version(session)
            results = self._vector_children(session, version, query_embedding, top_k, file_name)
        metrics.record_stage("vector_search_ms", (time.perf_counter() - started) * 1000)
        return results

    def expand_child_candidates(self, candidates: list[dict[str, Any]], top_k: int = 4) -> list[dict[str, Any]]:
        if not candidates:
            return []
        pinned = candidates[0].get("generation_id")
        with session_scope() as session:
            if current_read_view() is not None:
                version = require_search_version(session)
                candidates = [item for item in candidates if item.get("generation_id", version.id) == version.id]
            elif pinned is None:
                version = pg_store.require_active_version(session)
                if EXTERNAL_SEARCH_ENABLED:
                    valid = canonical_children(session, version.id, {item["child_id"] for item in candidates})
                    candidates = [item for item in candidates if item["child_id"] in valid]
            else:
                session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                version = session.get(IndexVersion, pinned)
                if version is None:
                    return []
                valid = canonical_children(session, pinned, {item["child_id"] for item in candidates})
                candidates = [
                    item for item in candidates
                    if item.get("generation_id") == pinned and item["child_id"] in valid
                ]
            expanded = pg_store.expand_children_to_parents(
                session, version.id, candidates, top_k=top_k, extra_child_fields=_CHILD_SCORE_FIELDS
            )
        return [doc_to_source(item, i + 1) for i, item in enumerate(expanded)]

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def add_file(self, file_path: Path, replace_existing: bool = True) -> dict[str, Any]:
        return self.pipeline.add_or_update_file(Path(file_path), replace_existing=replace_existing)

    def rebuild(self) -> dict[str, Any]:
        return self.pipeline.full_build(reason="manual rebuild via API")

    def ensure_bootstrapped(self) -> dict[str, Any] | None:
        return self.pipeline.ensure_bootstrapped()

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def info(self) -> dict[str, Any]:
        overview = self.pipeline.version_overview()
        stats = overview.get("stats") or {}
        active = overview.get("active_version")
        return {
            "backend": (
                "milvus+elasticsearch" if EXTERNAL_SEARCH_ENABLED and (active or {}).get("external_search_ready")
                else "postgresql+pgvector"
            ),
            "active_version": active,
            "versions": overview.get("versions", []),
            "document_count": stats.get("document_count", 0),
            "parent_count": stats.get("parent_count", 0),
            "chunk_count": stats.get("child_count", 0),
            "vector_count": stats.get("child_count", 0),
            "embedding_model": (active or {}).get("embedding_model", ""),
        }
