"""Score human-verified financial questions through the existing sync API."""
from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Callable
from pathlib import Path

import httpx

FORMATS = {"scan_pdf", "text_pdf", "html", "word", "excel"}
_AMOUNT_START = re.compile(r"^[+＋\-－−]?\d")
_AMOUNT_LEFT_BOUNDARY = r"(?<![\d.+＋\-－−])(?<!\d[,，])"
_AMOUNT_RIGHT_BOUNDARY = r"(?![\d.]|[,，]\d)"


def evaluate(cases: list[dict], ask: Callable[[dict], dict], *, verified: bool = False) -> dict:
    formats: dict[str, dict] = {}
    details = []
    for case in cases:
        kind = case["format"]
        target = case["answerable"]
        if kind not in FORMATS or type(target) is not bool:
            raise ValueError(f"评测题 {case['id']} 的格式或可答性无效")
        answers = case.get("accepted_answers")
        if (verified or answers is not None) and target and (
            not isinstance(answers, list)
            or not answers
            or any(not isinstance(answer, str) or not answer.strip() for answer in answers)
        ):
            raise ValueError(f"评测题 {case['id']} 需要人工核实的完整答案")
        if target and not ((answers or case.get("answer_parts")) and case.get("citations")):
            raise ValueError(f"可答题 {case['id']} 需要人工标注答案和出处")
        request = {"question": case["question"], "session_id": f"disclosure-eval-{case['id']}"}
        if case.get("document_id"):
            request["document_id"] = case["document_id"]
        result = ask(request)
        status = result.get("status")
        if status not in {"done", "insufficient"}:
            raise ValueError(f"评测题 {case['id']} 请求失败，不能算作拒答")
        answered = status == "done"
        correct = answered and target and _matches(case, result)
        metrics = formats.setdefault(kind, {
            k: {"numerator": 0, "denominator": 0}
            for k in (
                "answered_correctly", "answerable_correctly", "answerable_answered",
                "unanswerable_answered",
            )
        })
        _count(metrics["answered_correctly"], answered, correct)
        _count(metrics["answerable_correctly"], target, correct)
        _count(metrics["answerable_answered"], target, answered and target)
        _count(metrics["unanswerable_answered"], not target, answered and not target)
        details.append({"id": case["id"], "format": kind, "answerable": target,
                        "status": status, "correct": bool(correct),
                        "grading": "full_answer" if answers else "fragments" if target else "refusal"})
    return {"formats": formats, "cases": details,
            "verified": all(item["grading"] != "fragments" for item in details)}


def _count(metric: dict, denominator: bool, numerator: bool) -> None:
    metric["denominator"] += int(denominator)
    metric["numerator"] += int(numerator)


def _matches(case: dict, result: dict) -> bool:
    answer = result.get("answer", "")
    accepted = case.get("accepted_answers")
    if accepted and " ".join(answer.split()) not in {" ".join(body.split()) for body in accepted}:
        return False
    for fragment in case.get("answer_parts", []):
        prefix = _AMOUNT_LEFT_BOUNDARY if _AMOUNT_START.match(fragment) else ""
        suffix = _AMOUNT_RIGHT_BOUNDARY if fragment[-1].isdigit() else ""
        if not re.search(prefix + re.escape(fragment) + suffix, answer):
            return False
    seen = result.get("citations") or []
    expected = case["citations"]
    return len(seen) == len(expected) and all(
        any(_contains(actual, item) for actual in seen) for item in expected
    ) and all(any(_contains(actual, item) for item in expected) for actual in seen)


def _contains(actual, expected) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and (actual[key] == value if key == "bbox" else _contains(actual[key], value))
            for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and all(
            any(_contains(item, requirement) for item in actual) for requirement in expected
        )
    return actual == expected


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:8001")
    parser.add_argument("--verified", action="store_true", help="要求每道可答题有人工核实的完整答案")
    args = parser.parse_args()
    key = os.environ.get("FINRAG_EVAL_API_KEY", "")
    cases = json.loads(args.cases.read_text(encoding="utf-8-sig"))
    with httpx.Client(base_url=args.base_url, headers={"X-API-Key": key}, timeout=120) as client:
        def ask(request):
            response = client.post("/ask/sync", json=request)
            response.raise_for_status()
            return response.json()

        print(json.dumps(evaluate(cases, ask, verified=args.verified), ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
