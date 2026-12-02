from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any


class DocumentObjectStore:
    def __init__(self, client: Any, bucket: str) -> None:
        self.client = client
        self.bucket = bucket

    def upload(self, key: str, path: Path) -> None:
        self.client.upload_file(str(path), self.bucket, key)

    def download(self, key: str, path: Path) -> None:
        self.client.download_file(self.bucket, key, str(path))


@lru_cache(maxsize=1)
def get_object_store() -> DocumentObjectStore:
    endpoint = os.environ["RAG_MINIO_URL"]
    bucket = os.environ["RAG_MINIO_BUCKET"]
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ["RAG_MINIO_ACCESS_KEY"],
        aws_secret_access_key=os.environ["RAG_MINIO_SECRET_KEY"],
        config=Config(
            connect_timeout=5,
            read_timeout=30,
            retries={"mode": "standard", "total_max_attempts": 3},
            s3={"addressing_style": "path"},
        ),
    )
    return DocumentObjectStore(client, bucket)


def create_bucket_if_missing() -> None:
    from botocore.exceptions import ClientError

    store = get_object_store()
    try:
        store.client.head_bucket(Bucket=store.bucket)
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 404:
            raise
        store.client.create_bucket(Bucket=store.bucket)


if __name__ == "__main__":
    create_bucket_if_missing()
