"""Capture and compare legacy versus external retrieval using the running HTTP API."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.eval_retrieval import CASES, ENDPOINTS, source_list

_EXTERNAL = {
    "vector": "milvus", "keyword": "elasticsearch",
    "hybrid": "milvus+elasticsearch", "rerank": "milvus+elasticsearch",
}


def source_metrics(sources: list[str], expected: list[str], top_k: int) -> tuple[float, float, float]:
    seen: set[str] = set()
    ranks = []
    for rank, source in enumerate(sources[:top_k], 1):
        label = next((name for name in expected if name in source), None)
        if label and label not in seen:
            seen.add(label)
            ranks.append(rank)
    dcg = sum(1 / math.log2(rank + 1) for rank in ranks)
    ideal = sum(1 / math.log2(rank + 1) for rank in range(1, min(top_k, len(expected)) + 1))
    return float(bool(ranks)), 1 / ranks[0] if ranks else 0.0, dcg / ideal if ideal else 0.0


def _snapshot(client: httpx.Client) -> dict:
    info_response = client.get("/info")
    info_response.raise_for_status()
    info = info_response.json()
    inventory_response = client.get("/documents")
    inventory_response.raise_for_status()
    inventory = inventory_response.json()
    active = info.get("active_version") or {}
    if not active.get("id") or (inventory.get("active_version") or {}).get("id") != active["id"]:
        raise ValueError("Could not capture a stable active generation")
    documents = [
        [doc["file_name"], doc["file_hash_short"], doc["chunk_count"]]
        for doc in inventory["documents"] if doc["status"] == "indexed"
    ]
    fingerprint = hashlib.sha256(json.dumps(sorted(documents), ensure_ascii=False).encode()).hexdigest()
    return {
        "generation": active["id"], "revision": active.get("content_revision"), "backend": info.get("backend"),
        "embedding": info.get("embedding_model"), "chunk_settings": active.get("chunk_settings"),
        "reranker": (info.get("rerank") or {}).get("rerank_model"), "corpus_sha256": fingerprint,
    }


def load_retrieval_cases(path: Path) -> list[tuple[str, str, list[str]]]:
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        case = json.loads(line)
        if case.get("history") or case.get("file_name") or case["expected_behavior"] == "clarify":
            continue
        expected = list(dict.fromkeys(item["file_name"] for item in case["evidence"]))
        cases.append((case["category"], case["question"], expected))
    if not cases or not any(expected for _, _, expected in cases):
        raise ValueError("Case set must contain at least one answerable, unscoped retrieval question")
    return cases


def capture(
    client: httpx.Client, mode: str, repeats: int, cases: list[tuple[str, str, list[str]]] | None = None,
) -> dict:
    cases = CASES if cases is None else cases
    before = _snapshot(client)
    expected_backend = "milvus+elasticsearch" if mode == "external" else "postgresql+pgvector"
    if before["backend"] != expected_backend:
        raise ValueError(f"Expected {expected_backend}; API reports {before['backend']}")
    report = {"mode": mode, "snapshot": before, "repeats": repeats, "endpoints": {}}
    for name, (path, top_k) in ENDPOINTS.items():
        warmup = client.post(path, json={"query": cases[0][1], "top_k": top_k})
        warmup.raise_for_status()
        rows = []
        for _ in range(repeats):
            for category, question, expected in cases:
                started = time.perf_counter()
                response = client.post(path, json={"query": question, "top_k": top_k})
                latency = (time.perf_counter() - started) * 1000
                response.raise_for_status()
                results = response.json()["results"]
                actual = source_list(results)
                hits, reciprocal, ndcg = source_metrics(actual, expected, top_k)
                if not results:
                    path_used = "empty"
                elif all(item.get("retrieval_engine") == _EXTERNAL[name] for item in results):
                    path_used = "degraded" if any(item.get("external_engines_failed") for item in results) else "external"
                else:
                    path_used = "legacy_or_unmarked"
                rows.append({
                    "category": category, "question": question, "expected": expected,
                    "has_answer": bool(expected), "sources": actual,
                    "hit": hits, "reciprocal_rank": reciprocal, "ndcg_at_k": ndcg,
                    "latency_ms": latency, "path_used": path_used,
                })
        answerable = [row for row in rows if row["has_answer"]]
        no_answer = [row for row in rows if not row["has_answer"]]
        timings = sorted(row["latency_ms"] for row in rows)
        report["endpoints"][name] = {
            "top_k": top_k, "cases": rows,
            "metrics": {
                "hit_rate": statistics.mean(row["hit"] for row in answerable),
                "mrr": statistics.mean(row["reciprocal_rank"] for row in answerable),
                "ndcg_at_k": statistics.mean(row["ndcg_at_k"] for row in answerable),
                "p95_ms": timings[math.ceil(0.95 * len(timings)) - 1],
                "no_answer_empty": sum(not row["sources"] for row in no_answer),
                "no_answer_total": len(no_answer),
                "answerable_full_external": sum(row["path_used"] == "external" for row in answerable),
                "answerable_total": len(answerable),
            },
        }
    if before != _snapshot(client):
        raise ValueError("Active generation or corpus changed during evaluation; repeat without writes")
    return report


def compare(before: dict, after: dict) -> dict:
    if (before["mode"], after["mode"]) != ("legacy", "external"):
        raise ValueError("Compare a legacy capture followed by an external capture")
    for field in ("embedding", "chunk_settings", "reranker", "corpus_sha256"):
        if before["snapshot"][field] != after["snapshot"][field]:
            raise ValueError(f"Capture mismatch: {field}")
    if before["repeats"] != after["repeats"]:
        raise ValueError("Captures used different repeat counts")
    summary = {}
    for endpoint in ENDPOINTS:
        old, new = before["endpoints"][endpoint], after["endpoints"][endpoint]
        old_cases = [(row["question"], row["expected"]) for row in old["cases"]]
        new_cases = [(row["question"], row["expected"]) for row in new["cases"]]
        if old["top_k"] != new["top_k"] or old_cases != new_cases:
            raise ValueError(f"Capture mismatch: {endpoint} case set or top_k")
        summary[endpoint] = {
            "legacy": old["metrics"], "external": new["metrics"],
            "delta": {
                metric: round(new["metrics"][metric] - old["metrics"][metric], 4)
                for metric in ("hit_rate", "mrr", "ndcg_at_k", "p95_ms")
            },
            "full_external_coverage": new["metrics"]["answerable_full_external"] == new["metrics"]["answerable_total"],
        }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    sample = commands.add_parser("capture")
    sample.add_argument("--base-url", default="http://127.0.0.1:8012")
    sample.add_argument("--mode", choices=("legacy", "external"), required=True)
    sample.add_argument("--repeats", type=int, choices=range(1, 11), default=2)
    sample.add_argument("--cases-jsonl", type=Path, help="Use unscoped single-turn questions from the acceptance case file")
    sample.add_argument("--out", type=Path, required=True)
    diff = commands.add_parser("compare")
    diff.add_argument("baseline", type=Path)
    diff.add_argument("external", type=Path)
    diff.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "capture":
            cases = load_retrieval_cases(args.cases_jsonl) if args.cases_jsonl else None
            with httpx.Client(base_url=args.base_url, timeout=180) as client:
                result = capture(client, args.mode, args.repeats, cases)
        else:
            result = compare(
                json.loads(args.baseline.read_text(encoding="utf-8")),
                json.loads(args.external.read_text(encoding="utf-8")),
            )
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (httpx.HTTPError, OSError, ValueError) as exc:
        parser.exit(status=1, message=f"Evaluation failed: {exc}\n")
    print(f"Saved {args.out}")
    if args.action == "compare" and not all(item["full_external_coverage"] for item in result.values()):
        parser.exit(status=2, message="Some answerable queries were empty, degraded, or used fallback.\n")


if __name__ == "__main__":
    main()
