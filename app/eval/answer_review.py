"""Compare the numeric verifier and the review Agent on fixed, annotated drafts."""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from statistics import mean

from app.core.config import get_settings
from app.rag.answer_review import finalize_answer
from app.rag.graph import _build_prompt
from app.rag.verify import is_declining_answer, verify_answer


async def _review(case: dict) -> dict:
    question, chunks = case["question"], case["evidence"]
    return await finalize_answer(question, case["draft"], chunks, _build_prompt(question, chunks))


async def evaluate_review(
    cases: list[dict], review: Callable[[dict], Awaitable[dict]] = _review,
) -> dict:
    details = []
    for case in cases:
        draft_correct = case["draft_correct"]
        if type(draft_correct) is not bool:
            raise TypeError(f"{case['id']} 的 draft_correct 必须来自人工标注")
        started = time.perf_counter()
        passed, _, _ = verify_answer(case["draft"], case["evidence"])
        old = passed and not is_declining_answer(case["draft"], case["question"])
        baseline_ms = (time.perf_counter() - started) * 1000
        started = time.perf_counter()
        result = await review(case)
        agent_ms = (time.perf_counter() - started) * 1000
        initial = next((step["detail"].get("initial_publishable")
                        for step in result.get("trace", []) if step["node"] == "review_answer"), None)
        accepted = {" ".join(body.split()) for body in case["accepted_answers"]}
        cited = {c["citation_id"] for c in result["retrieved"]}
        correct = (result["status"] == "done" and " ".join(result["answer"].split()) in accepted
                   and cited == set(case["expected_citations"]))
        details.append({
            "id": case["id"], "draft_correct": draft_correct, "numeric_publishable": old,
            "agent_publishable": initial, "revised": bool(result["retry_count"]),
            "final_correct": correct, "review_unavailable": (
                result["refusal_reason"] == "answer_review_unavailable"
            ), "added_ms": round(agent_ms - baseline_ms, 2),
        })

    report: dict = {"cases": details}
    for name, field in (("numeric_baseline", "numeric_publishable"), ("agent", "agent_publishable")):
        measurable = [row for row in details if type(row[field]) is bool]
        incorrect = [row for row in measurable if not row["draft_correct"]]
        correct_drafts = [row for row in measurable if row["draft_correct"]]
        report[name] = {
            "wrong_drafts_blocked": _fraction(sum(not row[field] for row in incorrect), len(incorrect)),
            "correct_drafts_blocked": _fraction(sum(not row[field] for row in correct_drafts),
                                               len(correct_drafts)),
        }
    revised = [row for row in details if row["revised"]]
    report["agent"].update({
        "revised_correctly": _fraction(sum(row["final_correct"] for row in revised), len(revised)),
        "unavailable": _fraction(sum(row["review_unavailable"] for row in details), len(details)),
        "mean_added_ms": round(mean(row["added_ms"] for row in details), 2) if details else None,
    })
    return report


def _fraction(numerator: int, denominator: int) -> dict:
    return {"numerator": numerator, "denominator": denominator}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True)
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8-sig"))
    mode = get_settings().llm_mode
    if mode == "real" and any(case.get("external_text_review") is not True for case in cases):
        parser.error("真实审核需要为每道固定草稿的全部证据授予文本审阅授权")
    report = asyncio.run(evaluate_review(cases))
    print(json.dumps({"llm_mode": mode, **report}, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
