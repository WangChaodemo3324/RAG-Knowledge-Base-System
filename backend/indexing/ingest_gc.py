"""Report expired, unreferenced MinIO ingest checkpoints."""

from __future__ import annotations

import argparse
import re
from datetime import datetime, timedelta, timezone

from backend.db import session_scope
from backend.db.models import DocumentIngestJob
from backend.indexing.ingest_artifacts import PREFIX
from backend.services.object_store import DocumentObjectStore, get_object_store

_CHECKPOINT_KEY = re.compile(rf"{PREFIX}([0-9]+)/[0-9a-f]{{32}}/(?:parsed|prepared)-[0-9a-f]{{32}}\.json\.gz")


def collect_expired_checkpoints(store: DocumentObjectStore, cutoff: datetime, *, apply: bool) -> int:
    count = 0
    paginator = store.client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=store.bucket, Prefix=PREFIX):
        for item in page.get("Contents", ()):
            key = item["Key"]
            match = _CHECKPOINT_KEY.fullmatch(key)
            if match is None or item["LastModified"] >= cutoff:
                continue
            with session_scope() as session:
                job = session.get(DocumentIngestJob, int(match[1]), with_for_update=apply)
                if job is not None:
                    if job.status in {"queued", "running"}:
                        continue
                    if any(entry["key"] == key for entry in (job.checkpoints or {}).values()):
                        continue
                if apply:
                    store.client.delete_object(Bucket=store.bucket, Key=key)
                count += 1
                print(key)
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--older-hours", type=int, default=24)
    parser.add_argument("--apply", action="store_true", help="Delete the listed unreferenced objects")
    args = parser.parse_args()
    if args.older_hours < 1:
        parser.error("--older-hours must be at least 1")
    count = collect_expired_checkpoints(
        get_object_store(), datetime.now(timezone.utc) - timedelta(hours=args.older_hours), apply=args.apply,
    )
    print(f"{'Deleted' if args.apply else 'Eligible'} checkpoints: {count}")


if __name__ == "__main__":
    main()
