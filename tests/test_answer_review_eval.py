from app.eval.answer_review import evaluate_review


async def test_review_eval_counts_wrong_draft_and_service_failure_separately():
    evidence = [{"citation_id": "c1", "text": "营业收入为120万元。", "source": "年报",
                 "section_path": "利润表"}]
    common = {"question": "为什么营收下降？", "evidence": evidence,
              "draft": "报告将营收下降归因于销量。[c1]", "draft_correct": False,
              "accepted_answers": [], "expected_citations": []}
    cases = [{"id": "blocked", **common}, {"id": "unavailable", **common}]

    async def review(case):
        blocked = case["id"] == "blocked"
        return {"status": "insufficient", "answer": "", "retrieved": [], "retry_count": 0,
                "refusal_reason": "answer_review_insufficient" if blocked else "answer_review_unavailable",
                "trace": [{"node": "review_answer", "detail": {
                    "initial_publishable": False if blocked else None,
                }}]}

    report = await evaluate_review(cases, review)
    assert report["numeric_baseline"]["wrong_drafts_blocked"] == {"numerator": 0, "denominator": 2}
    assert report["agent"]["wrong_drafts_blocked"] == {"numerator": 1, "denominator": 1}
    assert report["agent"]["unavailable"] == {"numerator": 1, "denominator": 2}
