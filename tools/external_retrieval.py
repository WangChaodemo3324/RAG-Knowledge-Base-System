"""Backfill and query a candidate external index without changing live routing."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.db import session_scope
from backend.db.models import IndexVersion
from backend.indexing import pg_store
from backend.indexing.embedding_provider import get_embedding
from backend.indexing.external_search import ElasticsearchIndex, MilvusIndex
from backend.knowledge.external_retrieval import backfill_snapshot, search_snapshot
from backend.knowledge.source_utils import doc_to_source
from backend.services.rerank_service import RerankService


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backfill", "search"))
    parser.add_argument("--run", required=True, help="Unique lowercase name for this backfill")
    parser.add_argument("--version-id", required=True, type=int, help="PostgreSQL index version to read")
    parser.add_argument("--file-name", default="")
    parser.add_argument("--query")
    parser.add_argument("--top-k", type=int, default=4, choices=range(1, 31))
    parser.add_argument("--skip-rerank", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", args.run):
        parser.error("--run must start with a lowercase letter and have at most 40 lowercase letters, digits or underscores")
    if args.action == "search" and not args.query:
        parser.error("search requires --query")
    if args.version_id <= 0:
        parser.error("--version-id must be positive")

    milvus_url, elasticsearch_url = os.getenv("RAG_MILVUS_URL"), os.getenv("RAG_ELASTICSEARCH_URL")
    if not milvus_url or not elasticsearch_url:
        parser.error("set RAG_MILVUS_URL and RAG_ELASTICSEARCH_URL for the development engines")
    milvus_token = os.getenv("RAG_MILVUS_TOKEN")
    elasticsearch_key = os.getenv("RAG_ELASTICSEARCH_API_KEY")
    es_headers = {"Authorization": f"ApiKey {elasticsearch_key}"} if elasticsearch_key else {}
    milvus_headers = {"Authorization": f"Bearer {milvus_token}"} if milvus_token else {}
    name = f"rag_{args.version_id}_{args.run}"
    timeout = 30 if args.action == "backfill" else 3
    with (
        httpx.Client(base_url=milvus_url, headers=milvus_headers, timeout=timeout) as milvus_client,
        httpx.Client(base_url=elasticsearch_url, headers=es_headers, timeout=timeout) as es_client,
        session_scope() as session,
    ):
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        version = session.get(IndexVersion, args.version_id)
        if version is None:
            parser.error(f"index version {args.version_id} does not exist")
        milvus = MilvusIndex(milvus_client, name)
        elasticsearch = ElasticsearchIndex(es_client, name)
        if args.action == "backfill":
            count = backfill_snapshot(
                session, version.id, milvus, elasticsearch, version.embedding_dim, args.file_name,
            )
            print(json.dumps({"index": name, "version_id": version.id, "verified_children": count}))
            return 0

        started = time.perf_counter()
        embedding = get_embedding()
        if getattr(embedding, "model_name", None) != version.embedding_model:
            parser.error("configure the same embedding model used to build the PostgreSQL snapshot")
        vector = embedding.embed_query(args.query)
        if len(vector) != version.embedding_dim:
            parser.error("query embedding dimensions do not match the PostgreSQL snapshot")
        candidates, failed = search_snapshot(
            session, version.id, milvus, elasticsearch, args.query, vector, max(args.top_k * 3, 10), args.file_name,
        )
        if candidates and not args.skip_rerank:
            candidates = RerankService().rerank(args.query, candidates, top_k=max(args.top_k * 2, 5))
        parents = pg_store.expand_children_to_parents(
            session, version.id, candidates, top_k=args.top_k,
            extra_child_fields=("rrf_score", "rerank_score", "rerank_model", "vector_rank", "bm25_rank", "retrievers"),
        )
        print(json.dumps({
            "index": name,
            "version_id": version.id,
            "failed_engines": failed,
            "duration_ms": round((time.perf_counter() - started) * 1000),
            "sources": [doc_to_source(parent, rank) for rank, parent in enumerate(parents, 1)],
        }, ensure_ascii=True, indent=2))
        return int(len(failed) == 2)


if __name__ == "__main__":
    raise SystemExit(main())
