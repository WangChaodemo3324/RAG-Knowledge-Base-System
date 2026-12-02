import os
import time
from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.integration


def test_live_async_publish_is_searchable_in_both_external_engines():
    url = os.getenv("RAG_LIVE_TEST_URL")
    if not url:
        pytest.skip("RAG_LIVE_TEST_URL must point at an isolated async + external-search deployment")
    file_name = f"rag-live-{uuid4().hex}.md"
    marker = f"RAGSMOKE{uuid4().hex[:8]}"
    content = f"# 验收专用文档\n\n{marker} 是本次索引写入验收唯一标记。\n"
    key = os.getenv("RAG_LIVE_TEST_ADMIN_KEY")
    headers = {"X-API-Key": key} if key else {}
    with httpx.Client(base_url=url, headers=headers, timeout=30) as client:
        info = client.get("/info")
        info.raise_for_status()
        assert info.json()["backend"] == "milvus+elasticsearch"
        published = False
        try:
            response = client.post("/documents/upload", files={"file": (file_name, content.encode(), "text/markdown")})
            assert response.status_code == 202, response.text
            task = response.json()
            deadline = time.monotonic() + 180
            while task["status"] in {"queued", "running"} and time.monotonic() < deadline:
                time.sleep(2)
                response = client.get(f"/documents/ingest-jobs/{task['task_id']}")
                response.raise_for_status()
                task = response.json()
            assert task["status"] == "published", task
            published = True
            response = client.post("/hybrid-search", json={"query": marker, "top_k": 5})
            response.raise_for_status()
            results = [row for row in response.json()["results"] if row["file_name"] == file_name]
            assert results and results[0]["retrieval_engine"] == "milvus+elasticsearch"
            assert not results[0]["external_engines_failed"]
            assert set(results[0]["retrievers"]) == {"vector", "bm25"}
            assert marker in results[0]["content"]
        finally:
            if published:
                client.delete(f"/documents/{file_name}").raise_for_status()
