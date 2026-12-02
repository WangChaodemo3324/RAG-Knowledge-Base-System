from __future__ import annotations

import json
import os
import time
from functools import lru_cache
from typing import Any

import httpx


class ExternalSearchError(RuntimeError):
    """An external engine could not complete or verify an operation."""


@lru_cache(maxsize=2)
def _engine_clients(write: bool) -> tuple[httpx.Client, httpx.Client]:
    milvus_url = os.environ["RAG_MILVUS_URL"]
    elasticsearch_url = os.environ["RAG_ELASTICSEARCH_URL"]
    token = os.getenv("RAG_MILVUS_TOKEN")
    api_key = os.getenv("RAG_ELASTICSEARCH_API_KEY")
    timeout = 30 if write else 3
    return (
        httpx.Client(
            base_url=milvus_url, timeout=timeout,
            headers={"Authorization": f"Bearer {token}"} if token else {},
        ),
        httpx.Client(
            base_url=elasticsearch_url, timeout=timeout,
            headers={"Authorization": f"ApiKey {api_key}"} if api_key else {},
        ),
    )


def indexes_for_generation(name: str, *, write: bool = False) -> tuple[MilvusIndex, ElasticsearchIndex]:
    milvus, elasticsearch = _engine_clients(write)
    name = f"rag_live_{name}"
    return MilvusIndex(milvus, name), ElasticsearchIndex(elasticsearch, name)


def write_verified_batch(milvus: MilvusIndex, elasticsearch: ElasticsearchIndex, rows: list[dict[str, Any]]) -> None:
    milvus.write(rows)
    elasticsearch.write(rows)
    ids = [row["child_id"] for row in rows]
    if milvus.visible_ids(ids) != set(ids) or elasticsearch.visible_ids(ids) != set(ids):
        raise ExternalSearchError("The batch is not searchable in both engines")


class MilvusIndex:
    def __init__(self, client: httpx.Client, collection: str) -> None:
        self.client = client
        self.collection = collection

    def _post(self, path: str, **body: Any) -> Any:
        response = self.client.post(
            f"/v2/vectordb/{path}",
            json={"collectionName": self.collection, **body},
        )
        response.raise_for_status()
        data = response.json()
        if data.get("code") != 0:
            raise ExternalSearchError(f"Milvus {path} failed with code {data.get('code')}")
        return data.get("data")

    def create(self, dimension: int) -> None:
        exists = self._post("collections/has")
        if not exists["has"]:
            self._post(
                "collections/create",
                schema={
                    "autoId": False,
                    "enableDynamicField": False,
                    "fields": [
                        {"fieldName": "child_id", "dataType": "VarChar", "isPrimary": True,
                         "elementTypeParams": {"max_length": "80"}},
                        {"fieldName": "file_name", "dataType": "VarChar",
                         "elementTypeParams": {"max_length": "2048"}},
                        {"fieldName": "embedding", "dataType": "FloatVector",
                         "elementTypeParams": {"dim": str(dimension)}},
                    ],
                },
                indexParams=[
                    {"fieldName": "embedding", "indexName": "embedding_idx",
                     "metricType": "COSINE", "params": {"index_type": "AUTOINDEX"}},
                ],
            )
        state = self._post("collections/get_load_state")
        if state["loadState"] == "LoadStateLoaded":
            return
        self._post("collections/load")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self._post("collections/get_load_state")["loadState"] == "LoadStateLoaded":
                return
            time.sleep(0.5)
        raise ExternalSearchError("Milvus collection did not load within 30 seconds")

    def write(self, rows: list[dict[str, Any]]) -> None:
        entities = [
            {key: row[key] for key in ("child_id", "file_name", "embedding")}
            for row in rows
        ]
        result = self._post("entities/upsert", data=entities)
        if result["upsertCount"] != len(entities):
            raise ExternalSearchError("Milvus did not acknowledge every child block")

    def visible_ids(self, child_ids: list[str]) -> set[str]:
        data = self._post(
            "entities/query",
            filter=f"child_id in {json.dumps(child_ids)}",
            limit=len(child_ids),
            outputFields=["child_id"],
            consistencyLevel="Strong",
        )
        return {row["child_id"] for row in data}

    def search(self, vector: list[float], limit: int, file_name: str) -> list[str]:
        filters = {"filter": f"file_name == {json.dumps(file_name, ensure_ascii=False)}"} if file_name else {}
        data = self._post(
            "entities/search", data=[vector], annsField="embedding",
            limit=limit, outputFields=["child_id"], consistencyLevel="Strong", **filters,
        )
        return [row.get("child_id") or row["id"] for row in data]


class ElasticsearchIndex:
    def __init__(self, client: httpx.Client, index: str) -> None:
        self.client = client
        self.index = index

    def create(self) -> None:
        response = self.client.head(f"/{self.index}")
        if response.status_code != 404:
            response.raise_for_status()
            return
        self.client.put(
            f"/{self.index}",
            json={
                "settings": {
                    "analysis": {
                        "tokenizer": {"rag_codes": {"type": "pattern", "pattern": "[^A-Za-z0-9_-]+"}},
                        "analyzer": {
                            "rag_words": {"type": "custom", "tokenizer": "standard", "filter": ["lowercase"]},
                            "rag_cjk": {"type": "cjk"},
                            "rag_codes": {"type": "custom", "tokenizer": "rag_codes", "filter": ["lowercase"]},
                        },
                    },
                },
                "mappings": {"properties": {
                    "file_name": {"type": "keyword"},
                    "content": {"type": "text", "analyzer": "rag_words",
                                "fields": {
                                    "cjk": {"type": "text", "analyzer": "rag_cjk"},
                                    "codes": {"type": "text", "analyzer": "rag_codes"},
                                }},
                }},
            },
        ).raise_for_status()

    def write(self, rows: list[dict[str, Any]]) -> None:
        lines = []
        for row in rows:
            lines.append(json.dumps({"index": {"_id": row["child_id"]}}))
            lines.append(json.dumps({key: row[key] for key in ("file_name", "content")}, ensure_ascii=False))
        response = self.client.post(
            f"/{self.index}/_bulk",
            params={"refresh": "wait_for"},
            content=("\n".join(lines) + "\n").encode("utf-8"),
            headers={"Content-Type": "application/x-ndjson"},
        )
        response.raise_for_status()
        result = response.json()
        if result["errors"] or len(result["items"]) != len(rows):
            raise ExternalSearchError("Elasticsearch did not index every child block")

    def visible_ids(self, child_ids: list[str]) -> set[str]:
        response = self.client.post(
            f"/{self.index}/_search",
            json={"size": len(child_ids), "_source": False, "query": {"ids": {"values": child_ids}}},
        )
        response.raise_for_status()
        return {row["_id"] for row in response.json()["hits"]["hits"]}

    def search(self, query: str, limit: int, file_name: str) -> list[tuple[str, float]]:
        filters = [{"term": {"file_name": file_name}}] if file_name else []
        response = self.client.post(
            f"/{self.index}/_search",
            json={
                "size": limit, "_source": False,
                "query": {"bool": {
                    "filter": filters,
                    "must": [{"multi_match": {
                        "query": query, "fields": ["content^2", "content.cjk", "content.codes^3"],
                    }}],
                }},
            },
        )
        response.raise_for_status()
        result = response.json()
        if result["timed_out"] or result["_shards"]["failed"]:
            raise ExternalSearchError("Elasticsearch search returned incomplete results")
        return [(row["_id"], row["_score"]) for row in result["hits"]["hits"]]
