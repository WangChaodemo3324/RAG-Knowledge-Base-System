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
    if budget <= 0:
        return sources, "\n\n".join(f"[{source['index']}] {source['content']}" for source in sources)
    measure = measure or _token_measure()
    selected = []
    context = ""
    for source in sources:
        rank = len(selected) + 1
        header = f"{context}\n\n[{rank}] " if context else f"[{rank}] "
        text = str(source["content"])
        if not text.strip():
            continue
        if measure(header + text) <= budget:
            selected.append({**source, "index": rank})
            context = header + text
            continue
        best = ""
        lo, hi = 1, len(text) - 1
        while lo <= hi:
            middle = (lo + hi) // 2
            candidate = text[:middle]
            if measure(header + candidate) <= budget:
                best, lo = candidate, middle + 1
            else:
                hi = middle - 1
        if best.strip():
            selected.append({**source, "index": rank, "content": best, "content_truncated": True})
            context = header + best
        break
    return selected, context
