from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from backend.db.models import ChildChunk, DocumentRecord, ParentChunk
from backend.indexing.external_search import ElasticsearchIndex, ExternalSearchError, MilvusIndex, write_verified_batch

logger = logging.getLogger(__name__)


def _snapshot_rows(
    session: Session, version_id: int, file_name: str = "", child_ids: set[str] | None = None,
):
    stmt = (
        select(ChildChunk, ParentChunk.parent_id, DocumentRecord.file_name)
        .join(ParentChunk, ChildChunk.parent_pk == ParentChunk.id)
        .join(DocumentRecord, ChildChunk.document_id == DocumentRecord.id)
        .where(ChildChunk.version_id == version_id)
    )
    if file_name:
        stmt = stmt.where(DocumentRecord.file_name == file_name)
    if child_ids is not None:
        stmt = stmt.where(ChildChunk.child_id.in_(child_ids)).options(defer(ChildChunk.embedding))
    return session.execute(stmt.execution_options(yield_per=128))


def backfill_snapshot(
    session: Session,
    version_id: int,
    milvus: MilvusIndex,
    elasticsearch: ElasticsearchIndex,
    dimension: int,
    file_name: str = "",
    on_batch: Callable[[], None] | None = None,
) -> int:
    count = 0
    for batch in _snapshot_rows(session, version_id, file_name).partitions(128):
        rows = [
            {"child_id": child.child_id, "file_name": file, "content": child.content,
             "embedding": [float(value) for value in child.embedding]}
            for child, _, file in batch
        ]
        if any(len(row["embedding"]) != dimension for row in rows):
            raise ExternalSearchError("Stored embedding dimensions do not match the index")
        if count == 0:
            milvus.create(dimension)
            elasticsearch.create()
        write_verified_batch(milvus, elasticsearch, rows)
        count += len(rows)
        if on_batch is not None:
            on_batch()
    if not count:
        raise ExternalSearchError("No PostgreSQL child blocks match the selected snapshot")
    return count


def search_snapshot(
    session: Session,
    version_id: int,
    milvus: MilvusIndex,
    elasticsearch: ElasticsearchIndex,
    query: str,
    vector: list[float],
    top_k: int,
    file_name: str = "",
    *,
    vector_top_k: int | None = None,
    keyword_top_k: int | None = None,
    rrf_k: int = 60,
) -> tuple[list[dict[str, Any]], list[str]]:
    from backend.services.hybrid_search_service import HybridSearchService

    vector_top_k = vector_top_k or top_k
    keyword_top_k = keyword_top_k or top_k
    failed = []
    vector_ids: list[str] = []
    keyword_hits: list[tuple[str, float]] = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        vector_future = executor.submit(milvus.search, vector, vector_top_k * 3, file_name)
        keyword_future = executor.submit(elasticsearch.search, query, keyword_top_k * 3, file_name)
        try:
            vector_ids = vector_future.result()
        except (ExternalSearchError, httpx.HTTPError, ValueError, KeyError, TypeError):
            logger.warning("Milvus retrieval failed", exc_info=True)
            failed.append("milvus")
        try:
            keyword_hits = keyword_future.result()
        except (ExternalSearchError, httpx.HTTPError, ValueError, KeyError, TypeError):
            logger.warning("Elasticsearch retrieval failed", exc_info=True)
            failed.append("elasticsearch")
    canonical = canonical_children(session, version_id, set(vector_ids) | dict(keyword_hits).keys(), file_name)
    vectors = [canonical[child_id] for child_id in dict.fromkeys(vector_ids) if child_id in canonical][:vector_top_k]
    keywords = [
        {**canonical[child_id], "score": score}
        for child_id, score in dict(keyword_hits).items() if child_id in canonical
    ][:keyword_top_k]
    return HybridSearchService.fuse(vectors, keywords, top_k, rrf_k), failed


def canonical_children(
    session: Session, version_id: int, ids: set[str], file_name: str = "",
) -> dict[str, dict[str, Any]]:
    if not ids:
        return {}
    return {
        child.child_id: {
            "child_id": child.child_id,
            "parent_id": parent_id,
            "file_name": file,
            "source": file,
            "content": child.content,
            "preview": child.content[:220],
            "metadata": dict(child.chunk_metadata or {}),
        }
        for child, parent_id, file in _snapshot_rows(session, version_id, file_name, ids)
    }
