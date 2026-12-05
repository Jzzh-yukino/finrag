"""Score human-verified financial questions through the existing sync API."""
from __future__ import annotations

import argparse
import hashlib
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
_VERDICTS = {"correct", "incorrect", "unanswered", "unsupported"}


def evaluate(
    cases: list[dict], ask: Callable[[dict], dict] | None = None, *, verified: bool = False,
    snapshots: list[dict] | None = None, judgments: list[dict] | None = None,
) -> dict:
    if (ask is None) == (snapshots is None):
        raise ValueError("请选择请求接口或重放答复记录")
    saved = {item["request"]["session_id"]: item for item in snapshots or []}
    if snapshots is not None and len(saved) != len(snapshots):
        raise ValueError("答复记录存在重复题目")
    adjudicated = _judgments(judgments or [])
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
        if ask is None:
            item = saved.pop(request["session_id"], None)
            if item is None or item["request"] != request:
                raise ValueError(f"评测题 {case['id']} 与保存的请求不一致")
            result = item["response"]
        else:
            result = ask(request)
        snapshot = _snapshot(request, result)
        if ask is None and snapshot != item:
            raise ValueError(f"评测题 {case['id']} 的答复记录已经改变")
        status = result.get("status")
        if status not in {"done", "insufficient"}:
            raise ValueError(f"评测题 {case['id']} 请求失败，不能算作拒答")
        judgment = adjudicated.pop(snapshot["id"], None)
        if verified:
            verdict = _verified_verdict(case, result, judgment)
            answered = verdict in {"correct", "incorrect", "unsupported"}
            correct = verdict == "correct"
            grading = "manual" if judgment else "pending" if verdict == "pending" else "full_answer"
        else:
            answered = status == "done"
            correct = answered and target and _matches(case, result)
            grading = "full_answer" if answers else "fragments" if target else "refusal"
            verdict = "correct" if correct else "incorrect" if answered else "unanswered"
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
                        "status": status, "correct": bool(correct), "verdict": verdict,
                        "grading": grading, "snapshot": snapshot, "judgment": judgment})
    if saved or adjudicated:
        raise ValueError("答复记录或人工判定与本次评测题不匹配")
    pending = sum(item["verdict"] == "pending" for item in details)
    return {"formats": formats, "cases": details, "pending": pending,
            "verified": verified and bool(details) and pending == 0}


def _snapshot(request: dict, result: dict) -> dict:
    response = {key: result[key] for key in ("status", "answer", "citations", "refusal_reason")
                if key in result}
    record = {"request": request, "response": response}
    encoded = json.dumps(record, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return {"id": hashlib.sha256(encoded).hexdigest(), **record}


def _judgments(items: list[dict]) -> dict[str, dict]:
    judgments = {}
    for item in items:
        identifier, verdict, reason = (item.get(k) for k in ("snapshot_id", "verdict", "reason"))
        if (not isinstance(identifier, str) or identifier in judgments or verdict not in _VERDICTS
                or not isinstance(reason, str) or not reason.strip()):
            raise ValueError("人工判定需要唯一答复 ID、有效结论和理由")
        judgments[identifier] = item
    return judgments


def _verified_verdict(case: dict, result: dict, judgment: dict | None) -> str:
    if judgment:
        verdict = judgment["verdict"]
        if not case["answerable"] and verdict not in {"unsupported", "unanswered"}:
            raise ValueError(f"不可答题 {case['id']} 的人工判定无效")
        return verdict
    if case["answerable"] and result.get("status") == "done" and _matches(case, result):
        return "correct"
    accepted = case.get("accepted_refusals", [])
    if not isinstance(accepted, list) or any(not isinstance(text, str) for text in accepted):
        raise ValueError(f"评测题 {case['id']} 的拒答样例无效")
    if accepted and _matches({"accepted_answers": accepted,
                              "citations": case.get("refusal_citations", [])}, result):
        return "unanswered"
    return "pending"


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
    parser.add_argument("--verified", action="store_true", help="启用完整答案和人工复核判分")
    parser.add_argument("--output", type=Path, help="保存含最终答复的评测结果")
    parser.add_argument("--replay", type=Path, help="重算已保存的评测结果，无需请求接口")
    parser.add_argument("--judgments", type=Path, help="人工判定 JSON 数组，需同时指定 --verified")
    args = parser.parse_args()
    if args.judgments and not args.verified:
        parser.error("--judgments 需要 --verified")
    key = os.environ.get("FINRAG_EVAL_API_KEY", "")
    cases = json.loads(args.cases.read_text(encoding="utf-8-sig"))
    judgments = json.loads(args.judgments.read_text(encoding="utf-8-sig")) if args.judgments else None
    if args.replay:
        saved = json.loads(args.replay.read_text(encoding="utf-8-sig"))
        snapshots = [item["snapshot"] for item in saved["cases"]]
        report = evaluate(cases, verified=args.verified, snapshots=snapshots, judgments=judgments)
    else:
        with httpx.Client(base_url=args.base_url, headers={"X-API-Key": key}, timeout=120) as client:
            def ask(request):
                response = client.post("/ask/sync", json=request)
                response.raise_for_status()
                return response.json()

            report = evaluate(cases, ask, verified=args.verified, judgments=judgments)
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(output + "\n", encoding="utf-8")
    else:
        print(output)

if __name__ == "__main__":
    main()
