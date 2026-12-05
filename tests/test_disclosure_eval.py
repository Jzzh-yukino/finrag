from app.eval.disclosure import evaluate


def test_verified_eval_replays_human_judgment_of_unsupported_partial_answer():
    case = {"id": "missing", "question": "2026年营业收入是多少？", "format": "html",
            "answerable": False, "document_id": "original-report-version"}
    response = {"status": "insufficient", "answer": "2026年营收为120亿元，原因缺证据。",
                "citations": []}
    initial = evaluate([case], lambda _: response, verified=True)
    assert initial["verified"] is False and initial["pending"] == 1
    snapshot = initial["cases"][0]["snapshot"]
    assert snapshot["response"]["answer"] == response["answer"]
    assert snapshot["request"]["document_id"] == case["document_id"]
    judgments = [{"snapshot_id": snapshot["id"], "verdict": "unsupported",
                  "reason": "原件只披露了 2025 年收入"}]
    report = evaluate([case], verified=True, snapshots=[snapshot], judgments=judgments)
    assert report["formats"]["html"]["unanswerable_answered"] == {"numerator": 1, "denominator": 1}
    assert report["verified"] is True and report["pending"] == 0


def test_verified_eval_accepts_grounded_partial_answer_and_keeps_target_unanswered():
    body = "已核实集团营收下降8% [c1]。所引材料未说明原因。"
    citation = {"document_id": "report", "location": {"page": 4}}
    case = {"id": "cause", "question": "集团营收为什么下降？", "format": "text_pdf",
            "answerable": False, "accepted_refusals": [body], "refusal_citations": [citation]}
    result = {"status": "insufficient", "answer": body, "citations": [citation]}
    report = evaluate([case], lambda _: result, verified=True)
    assert report["verified"] is True and report["pending"] == 0
    assert report["cases"][0]["verdict"] == "unanswered"
    assert report["formats"]["text_pdf"]["unanswerable_answered"] == {"numerator": 0, "denominator": 1}


def test_verified_fixture_rejects_wrong_period_scope_formula_and_coordinates():
    answer = "2023年合并收入：100 + 20 = 120万元 [c1]。"
    citation = {"location": {"page": 5, "bbox": [10, 20, 80, 90]}}
    case = {
        "id": "total", "question": "2023年合并收入合计是多少？",
        "format": "text_pdf", "answerable": True, "answer_parts": ["120万元"],
        "accepted_answers": [answer], "citations": [citation],
    }
    wrong_box = {"location": {"page": 5, "bbox": [20, 10, 90, 80]}}
    responses = [
        (answer, citation),
        (answer.replace("2023", "2022"), citation),
        (answer.replace("合并", "母公司"), citation),
        (answer.replace("100 + 20", "110 + 10"), citation),
        (answer, wrong_box),
    ]
    for i, (body, source) in enumerate(responses):
        response = {"status": "done", "answer": body, "citations": [source]}
        report = evaluate([case], lambda _, response=response: response)
        assert report["cases"][0]["correct"] == (i == 0), (body, source)


def test_answerable_accuracy_counts_wrong_sign_wrong_magnitude_and_refusal_as_misses():
    citation = {"location": {"page": 5}}
    cases = [
        {"id": name, "question": name, "format": "text_pdf", "answerable": True,
         "answer_parts": ["120千元"], "citations": [citation]}
        for name in ("correct", "wrong-sign", "wrong-magnitude", "refused")
    ]
    answers = {
        "correct": "财务费用为 120千元。",
        "wrong-sign": "财务费用为 -120千元。",
        "wrong-magnitude": "财务费用为 1,120千元。",
    }

    def ask(request):
        if request["question"] == "refused":
            return {"status": "insufficient"}
        return {"status": "done", "answer": answers[request["question"]],
                "citations": [citation]}

    report = evaluate(cases, ask)
    assert [case["correct"] for case in report["cases"]] == [True, False, False, False]
    assert report["formats"]["text_pdf"]["answerable_correctly"] == {
        "numerator": 1, "denominator": 4,
    }
