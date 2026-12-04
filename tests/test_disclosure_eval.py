from app.eval.disclosure import evaluate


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
