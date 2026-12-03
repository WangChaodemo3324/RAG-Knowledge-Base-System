import json
import math
from pathlib import Path

import httpx
import pytest

from tools import compare_retrieval


def test_source_ranking_does_not_reward_multiple_chunks_from_same_document():
    assert compare_retrieval.source_metrics(["A", "A"], ["A", "B"], 5) == (
        1.0, 1.0, pytest.approx(1 / (1 + 1 / math.log2(3))),
    )
    assert compare_retrieval.source_metrics(["other", "A"], ["A"], 5)[1] == 0.5
    assert compare_retrieval.source_metrics(["other"], ["A"], 5) == (0.0, 0.0, 0.0)


def test_acceptance_questions_reference_real_sections_and_retrieval_selects_supported_cases():
    project = Path(__file__).resolve().parents[2]
    path = project / "tests" / "fixtures" / "rag_acceptance_cases.jsonl"
    all_cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(all_cases) == len({case["id"] for case in all_cases}) == 40
    for case in all_cases:
        for evidence in case["evidence"]:
            document = project / "resource data" / evidence["file_name"]
            assert any(
                line.lstrip("# ").strip() == evidence["section"]
                for line in document.read_text(encoding="utf-8").splitlines() if line.startswith("#")
            ), case["id"]
    supported = compare_retrieval.load_retrieval_cases(path)
    rejected_categories = {"scope", "follow_up", "clarify"}
    assert len(supported) == 24
    assert not rejected_categories.intersection(category for category, *_ in supported)


def _capture(mode, monkeypatch, external_engine=None):
    monkeypatch.setattr(compare_retrieval, "ENDPOINTS", {"hybrid": ("/hybrid-search", 5)})
    monkeypatch.setattr(compare_retrieval, "CASES", [
        ("精确", "有答案", ["guide.md"]),
        ("无答案", "无答案", []),
    ])
    backend = "milvus+elasticsearch" if mode == "external" else "postgresql+pgvector"

    def handler(request):
        if request.url.path == "/info":
            return httpx.Response(200, json={
                "backend": backend, "embedding_model": "embedding",
                "active_version": {"id": 1, "content_revision": 0, "chunk_settings": {}},
                "rerank": {"rerank_model": "ranker"},
            })
        if request.url.path == "/documents":
            return httpx.Response(200, json={
                "active_version": {"id": 1},
                "documents": [
                    {"file_name": "guide.md", "file_hash_short": "123abc", "chunk_count": 1, "status": "indexed"},
                ],
            })
        results = [{"source": "guide.md", "retrieval_engine": external_engine}]
        empty = json.loads(request.content)["query"] == "无答案"
        return httpx.Response(200, json={"results": [] if empty else results})

    with httpx.Client(base_url="http://rag.test", transport=httpx.MockTransport(handler)) as client:
        return compare_retrieval.capture(client, mode, repeats=1)


def test_comparison_flags_external_fallback_and_different_corpora(monkeypatch):
    before = _capture("legacy", monkeypatch)
    after = _capture("external", monkeypatch)
    assert not compare_retrieval.compare(before, after)["hybrid"]["full_external_coverage"]
    assert after["endpoints"]["hybrid"]["metrics"]["no_answer_empty"] == 1
    after = _capture("external", monkeypatch, external_engine="milvus+elasticsearch")
    assert compare_retrieval.compare(before, after)["hybrid"]["full_external_coverage"]
    after["snapshot"]["corpus_sha256"] = "different"
    with pytest.raises(ValueError, match="corpus_sha256"):
        compare_retrieval.compare(before, after)
