"""Versioned indexing pipeline (blue-green builds, no delete-before-build).

Replaces IndexService for writes:

- full build writes a NEW `building` version, validates it, then atomically
  flips `is_active`; the previous active version is retired but kept;
- incremental updates swap one document's chunks inside a single transaction
  (delete + insert commit together), so readers never observe a half-updated file;
- every task is recorded in index_tasks and survives crash recovery.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from backend.core.config import EXTERNAL_SEARCH_ENABLED
from backend.db import session_scope
from backend.db.models import VERSION_STATUS_RETIRED, DocumentIngestJob, DocumentRecord, IndexVersion
from backend.indexing import pg_store
from backend.indexing.chunk_metadata import (
    METADATA_SCHEMA_VERSION,
    ChunkMetadataBuilder,
)
from backend.indexing.document_processor import DocumentProcessor
from backend.indexing.embedding_provider import get_embedding
from backend.indexing.external_search import indexes_for_generation, write_verified_batch
from backend.knowledge.external_retrieval import backfill_snapshot
from backend.knowledge.neo4j_graph import KnowledgeGraphError, get_knowledge_graph
from backend.services.object_store import get_object_store

_SCHEMA_VERSION = str(METADATA_SCHEMA_VERSION)

_INDEX_LOCK = threading.RLock()


class IndexPipelineError(RuntimeError):
    pass


class DocumentNotFoundError(IndexPipelineError):
    pass


class EmptyDocumentError(IndexPipelineError):
    pass


class IndexPipeline:
    def __init__(
        self,
        data_dir: Path,
        embedding: Any | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.processor = DocumentProcessor(data_dir)
        self.embedding = embedding or get_embedding()
        self.metadata_builder = ChunkMetadataBuilder()
        # injectable for tests (throwaway databases); defaults to the app engine
        self._session_factory = session_factory or session_scope

    @contextmanager
    def _session(self) -> Iterator[Session]:
        with self._session_factory() as session:
            yield session

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def full_build(self, reason: str = "") -> dict[str, Any]:
        with _INDEX_LOCK:
            return self._full_build_locked(reason)

    def add_or_update_file(self, file_path: Path, replace_existing: bool = True) -> dict[str, Any]:
        with _INDEX_LOCK:
            return self._incremental_locked(file_path, replace_existing)

    def ensure_bootstrapped(self) -> dict[str, Any] | None:
        """Startup safety: recover stale tasks; build v1 if no active version exists."""
        with self._session() as session:
            # heartbeat-based recovery: live builds (fresh heartbeat) survive
            pg_store.recover_stale_tasks(session, stale_seconds=300)
            active = pg_store.get_active_version(session)
        if active is not None:
            return None
        return self.full_build(reason="bootstrap: no active index version")

    def restore_retired_version(self, version_id: int) -> dict[str, Any]:
        with _INDEX_LOCK, self._session() as session:
            task = pg_store.start_task(session, "restore_version", version_id=None)
            target = session.get(IndexVersion, version_id)
            if target is None or target.status != VERSION_STATUS_RETIRED:
                raise pg_store.VersionError("Only retained, retired versions can be restored")
            pending = session.scalar(
                select(DocumentIngestJob.id).where(DocumentIngestJob.status.in_(("queued", "running"))).limit(1)
            )
            if pending is not None:
                raise pg_store.VersionError("Finish or cancel outstanding document jobs before restoring a version")
            if not pg_store.version_stats(session, version_id)["child_count"] or pg_store.validate_version(session, version_id):
                raise pg_store.VersionError("The retained version did not pass PostgreSQL validation")
            version = pg_store.activate_version(session, version_id)
            pg_store.finish_task(session, task.id, succeeded=True, message=f"restored {version.name}")
            return {"version_id": version.id, "version": version.name, "external_search_ready": version.external_search_ready}

    def version_overview(self) -> dict[str, Any]:
        with self._session() as session:
            active = pg_store.get_active_version(session)
            stats = pg_store.version_stats(session, active.id) if active else {}
            return {
                "active_version": {
                    "id": active.id,
                    "name": active.name,
                    "embedding_model": active.embedding_model,
                    "external_search_ready": active.external_search_ready,
                    "content_revision": active.content_revision,
                    "metadata_schema_version": active.metadata_schema_version,
                    "chunk_settings": active.chunk_settings,
                    "activated_at": active.activated_at.isoformat() if active.activated_at else "",
                }
                if active
                else None,
                "stats": stats,
                "versions": pg_store.list_versions(session),
            }

    # ------------------------------------------------------------------
    # Document lifecycle (V3)
    # ------------------------------------------------------------------

    def list_documents(self) -> dict[str, Any]:
        """Inventory of the active version with source-file presence."""
        with self._session() as session:
            active = pg_store.get_active_version(session)
            if active is None:
                return {"documents": [], "active_version": None}
            documents = pg_store.list_documents(session, active.id, data_dir=self.processor.data_dir)
            overview = {"active_version": {"id": active.id, "name": active.name}}
        return {"documents": documents, **overview}

    def delete_document(self, file_name: str) -> dict[str, Any]:
        """Remove a document from the active index AND move its source file to
        `<data_dir>/.trash/` — one transaction for all index rows; the source
        file move is recoverable and never silently destroyed.

        BM25 rebuilds itself on the next search via the version signature.
        """
        with _INDEX_LOCK:
            trash_dir = self.processor.data_dir / ".trash"
            trash_dir.mkdir(parents=True, exist_ok=True)
            source_path = self.processor.data_dir / file_name

            with self._session() as session:
                pg_store.lock_index_tasks(session)
                version = pg_store.require_active_version(session)
                task = pg_store.start_task(session, "delete_document", version_id=version.id)
                pg_store.lock_index_version_for_write(session, version.id)
                existed = pg_store.delete_document(session, version.id, file_name)
                cancelled = session.execute(
                    update(DocumentIngestJob)
                    .where(
                        DocumentIngestJob.file_name == file_name,
                        DocumentIngestJob.status.in_(("queued", "running", "failed")),
                    )
                    .values(status="superseded", claim_token=None, lease_until=None)
                    .returning(DocumentIngestJob.id)
                ).scalars().all()
                if not existed and not cancelled:
                    pg_store.finish_task(session, task.id, succeeded=False, message="document not found")
                    raise DocumentNotFoundError(f"文档不在索引中: {file_name}")
                moved = False
                if source_path.is_file():
                    destination = trash_dir / file_name
                    source_path.replace(destination)  # atomic same-volume move
                    moved = True
                if existed:
                    version.content_revision += 1
                pg_store.finish_task(session, task.id, succeeded=True, message=f"deleted {file_name}")
                stats = pg_store.version_stats(session, version.id)

            return {
                "file_name": file_name,
                "deleted_from_index": existed,
                "cancelled_ingest_jobs": len(cancelled),
                "source_moved_to_trash": moved,
                "trash_path": str(trash_dir / file_name) if moved else "",
                "total_stats": stats,
            }

    def retry_document(self, file_name: str) -> dict[str, Any]:
        """Re-index a document that previously failed (or needs a refresh).
        Requires the source file to exist."""
        with self._session() as session:
            version = pg_store.get_active_version(session)
            record = pg_store.get_document(session, version.id, file_name) if version else None
            object_key = record.source_object_key if record else None
            file_hash = record.file_hash if record else None
        if object_key:
            with TemporaryDirectory() as directory:
                source_path = Path(directory) / file_name
                get_object_store().download(object_key, source_path)
                prepared = self.prepare_file(source_path)
            if prepared["fingerprint"]["file_hash"] != file_hash:
                raise IndexPipelineError("Document object hash no longer matches the source record")
            with self._session() as session:
                pg_store.lock_index_tasks(session)
                version = pg_store.require_active_version(session)
                record = pg_store.get_document(session, version.id, file_name)
                if not record or record.source_object_key != object_key:
                    raise pg_store.VersionError("Document source changed during retry")
                return self.publish_prepared(session, file_name, prepared, True, object_key)
        source_path = self.processor.data_dir / file_name
        if not source_path.is_file():
            raise DocumentNotFoundError(f"源文件不存在，无法重试: {file_name}")
        return self.add_or_update_file(source_path, replace_existing=True)

    # ------------------------------------------------------------------
    # Full build (blue-green)
    # ------------------------------------------------------------------

    def _full_build_locked(self, reason: str) -> dict[str, Any]:
        started_at = datetime.now(timezone.utc)
        version_name = f"v_{started_at.strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:4]}"
        chunk_settings = self.processor.chunk_settings()

        with self._session() as session:
            task = pg_store.start_task(session, "full_rebuild")
            active = pg_store.get_active_version(session)
            cloud_sources = {
                file_name: (object_key, file_hash)
                for file_name, object_key, file_hash in session.execute(
                    select(DocumentRecord.file_name, DocumentRecord.source_object_key, DocumentRecord.file_hash)
                    .where(DocumentRecord.version_id == active.id, DocumentRecord.source_object_key.is_not(None))
                )
            } if active else {}
            version = pg_store.create_building_version(
                session,
                name=version_name,
                embedding_model=getattr(self.embedding, "model_name", "unknown"),
                chunk_settings=chunk_settings,
                metadata_schema_version=str(_SCHEMA_VERSION),
                notes=reason,
            )
            task_id, version_id = task.id, version.id

        indexed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        try:
            for file_path in self.processor.supported_files():
                if file_path.name in cloud_sources:
                    continue
                try:
                    indexed.append(self._index_file_into_version(version_id, file_path, mode="full_rebuild", task_id=task_id))
                except KnowledgeGraphError:
                    raise
                except Exception as exc:
                    failed.append({"filename": file_path.name, "error": str(exc)})
            for file_name, (object_key, file_hash) in cloud_sources.items():
                with TemporaryDirectory() as directory:
                    file_path = Path(directory) / file_name
                    get_object_store().download(object_key, file_path)
                    indexed.append(self._index_file_into_version(
                        version_id, file_path, mode="full_rebuild", task_id=task_id, object_key=object_key,
                        expected_hash=file_hash,
                    ))

            if EXTERNAL_SEARCH_ENABLED:
                if failed:
                    raise IndexPipelineError("Cannot publish external search with missing documents")
                self._build_external_indexes(version_id, task_id)

            with self._session() as session:
                # an empty build must never replace a good active version —
                # e.g. an embedding-service outage failing every file silently
                if not indexed:
                    raise IndexPipelineError(
                        f"no files were indexed ({len(failed)} failed); refusing to activate empty version"
                    )
                problems = pg_store.validate_version(session, version_id)
                problems.extend(self._cross_check_problems(session, version_id, indexed))
                if problems:
                    raise IndexPipelineError("validation failed: " + "; ".join(problems))
                pg_store.set_version_source_manifest(
                    session,
                    version_id,
                    {item["file_name"]: item for item in indexed},
                )
                session.get(IndexVersion, version_id).external_search_ready = EXTERNAL_SEARCH_ENABLED
                pg_store.activate_version(session, version_id)
                pg_store.finish_task(
                    session,
                    task_id,
                    succeeded=True,
                    message=f"built {version_name}: {len(indexed)} files, {len(failed)} failed",
                )
        except Exception as exc:
            with self._session() as session:
                pg_store.finish_task(session, task_id, succeeded=False, error=str(exc))
                pg_store.mark_version_failed(session, version_id, str(exc))
            raise

        return {
            "version": version_name,
            "version_id": version_id,
            "indexed_files": len(indexed),
            "failed_files": failed,
            "indexed": indexed,
        }

    def _build_external_indexes(self, version_id: int, task_id: int) -> None:
        def heartbeat() -> None:
            with self._session() as session:
                pg_store.touch_task(session, task_id)

        heartbeat()
        with self._session() as session:
            version = session.get(IndexVersion, version_id)
            milvus, elasticsearch = indexes_for_generation(version.name, write=True)
            backfill_snapshot(session, version_id, milvus, elasticsearch, version.embedding_dim, on_batch=heartbeat)

    def _index_file_into_version(
        self, version_id: int, file_path: Path, mode: str, task_id: int | None = None, object_key: str | None = None,
        expected_hash: str | None = None,
    ) -> dict[str, Any]:
        """Prepare + embed outside any DB transaction; write inside one transaction.

        Heartbeat before and after the (potentially slow) embed so concurrent
        startup recovery never reaps a live build.
        """
        if task_id is not None:
            with self._session() as session:
                pg_store.touch_task(session, task_id)
        prepared = self.prepare_file(file_path)
        if expected_hash is not None and prepared["fingerprint"]["file_hash"] != expected_hash:
            raise IndexPipelineError("Document object hash no longer matches the source record")
        with self._session() as session:
            if task_id is not None:
                pg_store.touch_task(session, task_id)
            record = pg_store.upsert_document(
                session,
                version_id=version_id,
                file_name=file_path.name,
                file_hash=prepared["fingerprint"]["file_hash"],
                file_size=prepared["fingerprint"]["file_size"],
                modified_at=prepared["fingerprint"]["modified_at"],
                document_count=prepared["document_count"],
            )
            record.source_object_key = object_key
            pg_store.delete_document_chunks(session, record)
            self._write_prepared(session, version_id, record, prepared)
        return {
            "file_name": file_path.name,
            "file_hash": prepared["fingerprint"]["file_hash"],
            "parent_count": prepared["parents_rowcount"],
            "chunk_count": prepared["children_rowcount"],
            "mode": mode,
        }

    # ------------------------------------------------------------------
    # Incremental swap into the ACTIVE version
    # ------------------------------------------------------------------

    def _incremental_locked(self, file_path: Path, replace_existing: bool) -> dict[str, Any]:
        prepared = self.prepare_file(file_path)
        with self._session() as session:
            return self.publish_prepared(session, file_path.name, prepared, replace_existing)

    def publish_prepared(
        self, session: Session, file_name: str, prepared: dict[str, Any], replace_existing: bool,
        object_key: str | None = None,
    ) -> dict[str, Any]:
        # The task row, the old-chunk deletion and the new-chunk insertion all
        # commit (or roll back) together: a crash leaves no stale task and the
        # document keeps its previous chunks.
        pg_store.lock_index_tasks(session)
        version = pg_store.require_active_version(session)
        task = pg_store.start_task(session, "incremental", version_id=version.id)
        pg_store.lock_index_version_for_write(session, version.id)

        existing = pg_store.get_document(session, version.id, file_name)
        if existing is not None and existing.status == "indexed":
            unchanged = (
                existing.file_hash == prepared["fingerprint"]["file_hash"]
                and existing.chunk_count == prepared["children_rowcount"]
                and version.chunk_settings == self.processor.chunk_settings()
            )
            if unchanged and replace_existing:
                if object_key is not None:
                    existing.source_object_key = object_key
                pg_store.finish_task(session, task.id, succeeded=True, message="unchanged, skipped")
                return {"file_name": file_name, "status": "skipped"}

        if version.external_search_ready:
            if EXTERNAL_SEARCH_ENABLED:
                self._write_external_document(version, file_name, prepared)
            else:
                version.external_search_ready = False

        record = pg_store.upsert_document(
            session,
            version_id=version.id,
            file_name=file_name,
            file_hash=prepared["fingerprint"]["file_hash"],
            file_size=prepared["fingerprint"]["file_size"],
            modified_at=prepared["fingerprint"]["modified_at"],
            document_count=prepared["document_count"],
        )
        record.source_object_key = object_key
        pg_store.delete_document_chunks(session, record)
        self._write_prepared(session, version.id, record, prepared)
        version.content_revision += 1
        pg_store.finish_task(session, task.id, succeeded=True, message="incremental swap committed")
        stats = pg_store.version_stats(session, version.id)
        snapshot = pg_store.documents_snapshot(session, version.id)

        return {
            "file_name": file_name,
            "status": "indexed",
            "parent_count": prepared["parents_rowcount"],
            "chunk_count": prepared["children_rowcount"],
            "total_stats": stats,
            "documents": snapshot,
        }

    def _write_external_document(self, version: IndexVersion, file_name: str, prepared: dict[str, Any]) -> None:
        if version.chunk_settings != prepared["chunk_settings"] or (
            version.embedding_model != getattr(self.embedding, "model_name", "unknown")
        ):
            raise pg_store.VersionError("Embedding or chunk settings changed. Rebuild the index before updating documents.")
        milvus, elasticsearch = indexes_for_generation(version.name, write=True)
        children = prepared["child_rows"]
        for start in range(0, len(children), 128):
            rows = [
                {"child_id": child["child_id"], "file_name": file_name, "content": child["content"],
                 "embedding": [float(value) for value in child["embedding"]]}
                for child in children[start:start + 128]
            ]
            write_verified_batch(milvus, elasticsearch, rows)

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    def prepare_file(self, file_path: Path) -> dict[str, Any]:
        file_path = file_path.resolve()
        fingerprint = self.processor.fingerprint(file_path)
        documents = self.processor.load_file(file_path)
        return self.prepare_documents(file_path, fingerprint, documents)

    def prepare_documents(
        self, file_path: Path, fingerprint: dict[str, Any], documents: list[Any],
        *, heartbeat: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        split_result = self.processor.split_documents(documents)
        chunk_settings = self.processor.chunk_settings()
        children, _chunk_ids, parent_records, _parent_ids = self.metadata_builder.prepare_chunks(
            file_path=file_path,
            documents=documents,
            parents=split_result.parents,
            children=split_result.children,
            fingerprint=fingerprint,
            indexed_at=pg_store.now_iso(),
            chunk_settings=chunk_settings,
        )
        if not children:
            raise EmptyDocumentError(f"No text chunks generated from: {file_path.name}")

        parent_rows = [
            {
                "parent_id": parent["parent_id"],
                "parent_index": int(parent.get("metadata", {}).get("parent_index", index)),
                "content": parent["content"],
                "metadata": dict(parent.get("metadata") or {}),
            }
            for index, parent in enumerate(parent_records)
        ]
        child_rows = [
            {
                "child_id": child.metadata["chunk_id"],
                "child_index": int(child.metadata.get("chunk_index", index)),
                "parent_index": int(child.metadata.get("parent_index", 0)),
                "content": child.page_content,
                "embedding": None,  # filled by _embed_rows
                "metadata": dict(child.metadata or {}),
            }
            for index, child in enumerate(children)
        ]
        self._embed_rows(child_rows, heartbeat=heartbeat)
        return {
            "fingerprint": fingerprint,
            "chunk_settings": chunk_settings,
            "document_count": len(documents),
            "parent_rows": parent_rows,
            "child_rows": child_rows,
            "parents_rowcount": len(parent_rows),
            "children_rowcount": len(child_rows),
        }

    def _embed_rows(self, child_rows: list[dict[str, Any]], *, heartbeat: Callable[[], None] | None = None) -> None:
        texts = [row["content"] for row in child_rows]
        batch_size = 8
        vectors: list[list[float]] = []
        for start in range(0, len(texts), batch_size):
            if heartbeat is not None:
                heartbeat()
            vectors.extend(self.embedding.embed_documents(texts[start : start + batch_size]))
        if len(vectors) != len(child_rows):
            raise IndexPipelineError("Embedding response count does not match the input chunks")
        for row, vector in zip(child_rows, vectors):
            row["embedding"] = vector

    def _write_prepared(self, session: Session, version_id: int, record: Any, prepared: dict[str, Any]) -> None:
        pg_store.write_chunks(
            session,
            version_id,
            record,
            parents=prepared["parent_rows"],
            children=prepared["child_rows"],
        )
        graph = get_knowledge_graph()
        if graph is not None:
            graph.index_file(version_id, record.file_name, prepared["child_rows"])

    def _cross_check_problems(
        self,
        session: Session,
        version_id: int,
        indexed: list[dict[str, Any]],
    ) -> list[str]:
        problems: list[str] = []
        expected_files = {item["file_name"] for item in indexed}
        snapshot = pg_store.documents_snapshot(session, version_id)
        for file_name in expected_files:
            record = snapshot.get(file_name)
            if record is None or record["status"] != "indexed":
                problems.append(f"{file_name}: missing indexed document record")
        return problems
