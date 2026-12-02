from backend.knowledge.evidence_context import assemble_evidence


def test_evidence_budget_keeps_order_and_matches_the_returned_citations():
    sources = [
        {"index": 7, "content": "abc", "parent_id": "p1"},
        {"index": 8, "content": "甲乙丙丁", "parent_id": "p2"},
        {"index": 9, "content": "末尾", "parent_id": "p3"},
    ]
    selected, context = assemble_evidence(sources, budget=16)
    assert context == "[1] abc\n\n[2] 甲"
    assert len(context.encode("utf-8")) <= 16
    assert [source["index"] for source in selected] == [1, 2]
    assert selected[1]["content_truncated"]
    assert sources[1]["content"] == "甲乙丙丁"


def test_custom_token_measure_and_too_small_budget():
    sources = [{"index": 1, "content": "甲乙丙丁"}]
    selected, context = assemble_evidence(sources, budget=6, measure=len)
    assert context == "[1] 甲乙"
    assert selected[0]["content"] == "甲乙"
    assert assemble_evidence(sources, budget=3, measure=len) == ([], "")
