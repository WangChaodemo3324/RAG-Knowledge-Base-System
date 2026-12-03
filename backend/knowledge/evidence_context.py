from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
from typing import Any

from backend.core.config import EVIDENCE_TOKEN_BUDGET, GENERATION_TOKENIZER_JSON


@lru_cache(maxsize=1)
def _token_measure() -> Callable[[str], int]:
    if GENERATION_TOKENIZER_JSON:
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_file(GENERATION_TOKENIZER_JSON)
        return lambda text: len(tokenizer.encode(text, add_special_tokens=False).ids)
    return lambda text: len(text.encode("utf-8"))


def assemble_evidence(
    sources: list[dict[str, Any]], budget: int = EVIDENCE_TOKEN_BUDGET,
    measure: Callable[[str], int] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Apply a cap to the citation blocks sent to the generation prompt."""
    priority_left = sum(bool(source.get("_query_coverage")) for source in sources)
    if priority_left and budget <= 0:
        budget = 6000
    if budget <= 0:
        return sources, "\n\n".join(f"[{source['index']}] {source['content']}" for source in sources)
    measure = measure or _token_measure()
    selected = []
    context = ""
    for source in sources:
        if source.get("_query_coverage"):
            source = {key: value for key, value in source.items() if key != "_query_coverage"}
            used = measure(context)
            limit = used + (budget - used) // priority_left
            priority_left -= 1
            reserve_for_other_goals = priority_left > 0
        else:
            limit = budget
            reserve_for_other_goals = False
        rank = len(selected) + 1
        header = f"{context}\n\n[{rank}] " if context else f"[{rank}] "
        text = str(source["content"])
        if not text.strip():
            continue
        if measure(header + text) <= limit:
            selected.append({**source, "index": rank})
            context = header + text
            continue
        best = ""
        lo, hi = 1, len(text) - 1
        while lo <= hi:
            middle = (lo + hi) // 2
            candidate = text[:middle]
            if measure(header + candidate) <= limit:
                best, lo = candidate, middle + 1
            else:
                hi = middle - 1
        if best.strip():
            selected.append({**source, "index": rank, "content": best, "content_truncated": True})
            context = header + best
        if not reserve_for_other_goals:
            break
    return selected, context
