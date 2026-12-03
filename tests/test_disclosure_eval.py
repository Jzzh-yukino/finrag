from app.eval.disclosure import evaluate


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
