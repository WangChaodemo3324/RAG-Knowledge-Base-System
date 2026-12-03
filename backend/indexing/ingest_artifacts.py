from __future__ import annotations

import gzip
import json
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from backend.services.object_store import DocumentObjectStore

FORMAT_VERSION = 1
PREFIX = "ingest-checkpoints/"


class InvalidCheckpoint(RuntimeError):
    """The saved artifact cannot be reused."""


def file_digest(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def save_checkpoint(
    store: DocumentObjectStore, directory: Path, job_id: int, token: str,
    stage: str, signature: dict[str, Any], data: dict[str, Any], elapsed_ms: int,
) -> dict[str, Any]:
    key = f"{PREFIX}{job_id}/{token}/{stage}-{uuid4().hex}.json.gz"
    file = directory / f"{stage}.json.gz"
    with gzip.open(file, "wt", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    checksum = file_digest(file)
    store.upload(key, file)
    return {
        "key": key, "checksum": checksum, "format": FORMAT_VERSION,
        "signature": signature, "elapsed_ms": elapsed_ms,
    }


def load_checkpoint(
    store: DocumentObjectStore, directory: Path, entry: dict[str, Any] | None,
    stage: str, signature: dict[str, Any],
) -> dict[str, Any]:
    if not entry or entry.get("format") != FORMAT_VERSION or entry.get("signature") != signature:
        raise InvalidCheckpoint("Checkpoint provenance changed")
    file = directory / f"{stage}.json.gz"
    try:
        store.download(entry["key"], file)
    except Exception as exc:
        response = getattr(exc, "response", None) or {}
        if response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404 or isinstance(exc, FileNotFoundError):
            raise InvalidCheckpoint("Checkpoint object is missing") from exc
        raise
    if file_digest(file) != entry.get("checksum"):
        raise InvalidCheckpoint("Checkpoint checksum mismatch")
    try:
        with gzip.open(file, "rt", encoding="utf-8") as stream:
            data = json.load(stream)
    except (ValueError, EOFError, OSError) as exc:
        raise InvalidCheckpoint("Checkpoint is not valid compressed JSON") from exc
    if not isinstance(data, dict):
        raise InvalidCheckpoint("Checkpoint payload is not an object")
    return data
