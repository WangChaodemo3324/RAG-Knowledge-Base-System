from __future__ import annotations

import contextlib
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any

from starlette.concurrency import run_in_threadpool

from backend.chat.orchestrator import ChatOrchestrator
from backend.core.config import (
    CONVERSATION_ARCHIVE_ENABLED,
    CONVERSATION_LEASE_SECONDS,
    DATA_DIR,
    LANGGRAPH_ENABLED,
    REDIS_SESSION_TTL_SECONDS,
    REDIS_URL,
    get_deepseek_config,
)
from backend.knowledge.index_read_view import index_read_view
from backend.knowledge.knowledge_base import KnowledgeBase
from backend.knowledge.neo4j_graph import get_knowledge_graph
from backend.services.agent_service import ReactAgentService
from backend.services.conversation_archive import ArchivedMemory
from backend.services.document_service import save_uploaded_document, save_uploaded_document_batch
from backend.services.hybrid_search_service import HybridSearchService
from backend.services.keyword_search_service import KeywordSearchService
from backend.services.memory_store import ShortTermMemory
from backend.services.qa_service import QAService
from backend.services.redis_memory import RedisShortTermMemory
from backend.services.rerank_service import RerankService
from backend.services.routing.answer_route_service import AnswerRouteService
from backend.tools.web_search_tool import WebSearchTool


class RagService:
    """Small facade used by FastAPI; implementation lives in focused modules."""

    def __init__(self, data_dir: Path = DATA_DIR) -> None:
        self.config = get_deepseek_config()
        self.memory: ShortTermMemory
        cache = None
        if REDIS_URL:
            from redis import Redis

            cache = Redis.from_url(REDIS_URL, socket_connect_timeout=3, socket_timeout=3)
        if CONVERSATION_ARCHIVE_ENABLED:
            self.memory = ArchivedMemory(cache, REDIS_SESSION_TTL_SECONDS, lease_seconds=CONVERSATION_LEASE_SECONDS)
        elif cache is not None:
            self.memory = RedisShortTermMemory(cache, ttl_seconds=REDIS_SESSION_TTL_SECONDS)
        else:
            self.memory = ShortTermMemory()
        self.knowledge_base = KnowledgeBase(data_dir)
        self.knowledge_base.ensure_bootstrapped()
        self.keyword_search_service = KeywordSearchService()
        self.hybrid_search_service = HybridSearchService(self.knowledge_base, self.keyword_search_service)
        self.rerank_service = RerankService()
        self.web_search_tool = WebSearchTool()
        self.answer_route_service = AnswerRouteService(self.config)
        self.qa = QAService(
            self.config,
            self.knowledge_base,
            self.memory,
            self.hybrid_search_service,
            self.rerank_service,
            self.web_search_tool,
        )
        self.qa.read_view = index_read_view
        agent_class = ReactAgentService
        if LANGGRAPH_ENABLED:
            from backend.chat.knowledge_graph import KnowledgeQueryWorkflow
            from backend.chat.react_graph import GraphAgentService

            graph = get_knowledge_graph()
            self.qa.query_workflow = KnowledgeQueryWorkflow(
                self.config, self.qa.retrieve_sources, graph.search if graph else None,
            )
            self.qa.query_workflow.read_view = index_read_view
            agent_class = GraphAgentService
        self.agent = agent_class(self.config, self.knowledge_base, self.memory, self.web_search_tool)
        self.agent.read_view = index_read_view
        self.chat_orchestrator = ChatOrchestrator(self.qa, self.agent, self.answer_route_service)
        # best-effort background warmup so the first rerank query is not cold
        threading.Thread(target=self._warmup_rerank, name="rerank-warmup", daemon=True).start()

    def _warmup_rerank(self) -> None:
        with contextlib.suppress(Exception):  # warmup must never break startup
            self.rerank_service.warmup()

    # ------------------------------------------------------------------
    # Retrieval
    # ------------------------------------------------------------------

    def search(self, query: str, top_k: int = 4) -> list[dict[str, Any]]:
        with index_read_view():
            return self.knowledge_base.search(query, top_k)

    def keyword_search(self, query: str, top_k: int = 4) -> list[dict[str, Any]]:
        with index_read_view():
            candidates = self.knowledge_base.external_keyword_candidates(query, top_k)
            if candidates is None:
                return self.keyword_search_service.search(query, top_k)
            return [{**item, "rank": rank} for rank, item in enumerate(candidates, 1)]

    def hybrid_search(
        self,
        query: str,
        top_k: int = 10,
        vector_top_k: int = 10,
        keyword_top_k: int = 10,
        rrf_k: int = 60,
    ) -> list[dict[str, Any]]:
        with index_read_view():
            return self.hybrid_search_service.search(query, top_k, vector_top_k, keyword_top_k, rrf_k)

    def rerank_search(
        self,
        query: str,
        top_k: int = 5,
        vector_top_k: int = 10,
        keyword_top_k: int = 10,
        hybrid_top_k: int = 10,
        rrf_k: int = 60,
    ) -> list[dict[str, Any]]:
        candidates = self.hybrid_search(query, hybrid_top_k, vector_top_k, keyword_top_k, rrf_k)
        return self.rerank_service.rerank(query, candidates, top_k)

    # ------------------------------------------------------------------
    # Chat
    # ------------------------------------------------------------------

    def chat(
        self,
        question: str,
        top_k: int = 4,
        query_mode: str = "AUTO_DOCUMENT",
        retrieval_mode: str = "hybrid_rerank",
        reasoning: bool = False,
        session_id: str = "default",
        use_memory: bool = True,
        context_window: int = 4,
        document_id: str = "",
        file_name: str = "",
    ) -> dict[str, Any]:
        return self.chat_orchestrator.chat(
            question,
            top_k,
            query_mode,
            retrieval_mode,
            reasoning,
            session_id,
            use_memory,
            context_window,
            document_id,
            file_name,
        )

    def web_search(self, query: str, top_k: int = 4) -> list[dict[str, Any]]:
        return self.qa.web_search(query, top_k)

    def chat_stream(self, *args: Any, **kwargs: Any):
        """SSE generator passthrough (see QAService.chat_stream)."""
        return self.qa.chat_stream(*args, **kwargs)

    def web_search_with_trace(self, query: str, top_k: int = 4) -> dict[str, Any]:
        return self.qa.web_search_with_trace(query, top_k)

    def web_chat(
        self,
        question: str,
        top_k: int = 4,
        reasoning: bool = False,
        session_id: str = "default",
        use_memory: bool = True,
        context_window: int = 4,
    ) -> dict[str, Any]:
        return self.chat_orchestrator.open_chat(question, top_k, reasoning, session_id, use_memory, context_window)

    def react_chat(
        self,
        question: str,
        top_k: int = 4,
        reasoning: bool = False,
        session_id: str = "default",
        use_memory: bool = True,
        context_window: int = 4,
    ) -> dict[str, Any]:
        if LANGGRAPH_ENABLED:
            return self.agent.chat(question, top_k, reasoning, session_id, use_memory, context_window)
        return self.chat_orchestrator.auto_chat(
            question,
            top_k,
            "hybrid_rerank",
            reasoning,
            session_id,
            use_memory,
            context_window,
        )

    def clear_memory(self, session_id: str = "default") -> dict[str, Any]:
        return self.memory.clear(session_id)

    # ------------------------------------------------------------------
    # Indexing
    # ------------------------------------------------------------------

    async def upload_document(self, file: Any) -> dict[str, Any]:
        saved = await save_uploaded_document(file, self.knowledge_base.data_dir)
        # indexing is minutes of CPU + DB writes; run it in the threadpool so the
        # event loop (and every other request) is not blocked by this endpoint
        result = await run_in_threadpool(
            self.knowledge_base.add_file, Path(saved["saved_to"]), saved["overwritten"]
        )
        status = result.get("status", "indexed")
        skipped = status == "skipped"
        stats = result.get("total_stats") or {}
        message = (
            "上传成功，文件内容未变化，已跳过重复入库。"
            if skipped
            else "上传成功，已增量入库。新文档现在可以参与检索问答。"
        )
        return {
            **saved,
            "indexed": not skipped,
            "status": status,
            "index_mode": "active_version_swap",
            "indexed_document_count": result.get("total_stats", {}).get("document_count", 0),
            "indexed_parent_count": result.get("parent_count", 0),
            "indexed_chunk_count": result.get("chunk_count", 0),
            "total_document_count": stats.get("document_count", 0),
            "total_parent_count": stats.get("parent_count", 0),
            "total_chunk_count": stats.get("child_count", 0),
            "data_files": sorted((result.get("documents") or {}).keys()),
            "message": message,
        }

    def rebuild_knowledge_base(self) -> dict[str, Any]:
        result = self.knowledge_base.rebuild()
        stats = self.knowledge_base.info()
        return {
            **result,
            "status": "rebuilt",
            "document_count": stats.get("document_count", 0),
            "parent_count": stats.get("parent_count", 0),
            "chunk_count": stats.get("chunk_count", 0),
            "data_files": [item["file_name"] for item in result.get("indexed", [])],
        }

    async def upload_documents_batch(self, files: list[Any]) -> dict[str, Any]:
        """Batch upload: save all files first, then index each successfully
        saved one; per-file failures are reported without aborting the rest."""
        saved_list = await save_uploaded_document_batch(files, self.knowledge_base.data_dir)
        results: list[dict[str, Any]] = []
        for saved in saved_list:
            entry = {"filename": saved.get("filename", "unknown")}
            if "error" in saved:
                entry.update({"status": "rejected", "error": saved["error"]})
                results.append(entry)
                continue
            try:
                result = await run_in_threadpool(
                    self.knowledge_base.add_file,
                    Path(saved["saved_to"]),
                    saved["overwritten"],
                )
                status = result.get("status", "indexed")
                entry.update(
                    {
                        "status": status,
                        "chunk_count": result.get("chunk_count", 0),
                        "message": "上传成功，已增量入库。" if status == "indexed" else "内容未变化，已跳过。",
                    }
                )
            except Exception as exc:
                entry.update({"status": "failed", "error": str(exc)})
            results.append(entry)

        indexed = sum(1 for r in results if r["status"] == "indexed")
        skipped = sum(1 for r in results if r["status"] == "skipped")
        failed = sum(1 for r in results if r["status"] in {"failed", "rejected"})
        return {
            "results": results,
            "summary": {"indexed": indexed, "skipped": skipped, "failed": failed},
            "total": len(results),
        }

    def list_documents(self) -> dict[str, Any]:
        return self.knowledge_base.pipeline.list_documents()

    def delete_document(self, file_name: str) -> dict[str, Any]:
        return self.knowledge_base.pipeline.delete_document(file_name)

    def retry_document(self, file_name: str) -> dict[str, Any]:
        return self.knowledge_base.pipeline.retry_document(file_name)

    def prune_retired_versions(self, keep: int = 2) -> dict[str, Any]:
        from backend.db import session_scope
        from backend.indexing import pg_store

        with session_scope() as session:
            return pg_store.prune_retired_versions(session, keep=keep)

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    def info(self) -> dict[str, Any]:
        info = self.knowledge_base.info()
        # 前端文档切换器需要 data_files；从 active 版本的文档清单生成
        try:
            listing = self.list_documents()
            info["data_files"] = [d["file_name"] for d in listing["documents"]]
        except Exception:
            pass
        info.update(
            {
                "deepseek_model": self.config["model"],
                "deepseek_base_url": self.config["base_url"],
                "has_api_key": bool(self.config["api_key"]),
                "web_search": self.web_search_tool.info(),
                "memory": "postgresql_archive" if CONVERSATION_ARCHIVE_ENABLED else
                ("redis" if REDIS_URL else "in_memory_short_term"),
                "keyword_search": self.keyword_search_service.info(),
                "rerank": self.rerank_service.info(),
            }
        )
        return info


_RAG_SERVICE_LOCK = threading.Lock()


@lru_cache(maxsize=1)
def get_rag_service() -> RagService:
    # lru_cache does NOT serialize concurrent first calls: 20 parallel requests
    # would each construct a RagService (embedding load + DB bootstrap) and blow
    # the connection pool. Double-checked lock guarantees a single init.
    with _RAG_SERVICE_LOCK:
        return RagService()
