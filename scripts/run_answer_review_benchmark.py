"""Capture real drafts and paired baseline/Agent results on the frozen SEC cases."""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from contextvars import ContextVar
from pathlib import Path

from build_answer_review_benchmark import sha256, write_json
from openai import OpenAIError

from app.core.config import get_settings
from app.eval.answer_review import _review
from app.rag.graph import _build_prompt
from app.rag.llm import OpenAILLM, get_llm
from app.rag.verify import is_declining_answer, verify_answer

_CALLS: ContextVar[list[dict]] = ContextVar("benchmark_calls")


def instrument(llm: OpenAILLM) -> None:
    """Capture timing and the provider's model identifier without logging credentials."""
    create = llm._client.chat.completions.create
    generate = llm.generate

    def capture_completion(**kwargs):
        response = create(**kwargs)
        _CALLS.get()[-1]["served_model"] = response.model
        return response

    def capture_generation(prompt: str, **kwargs) -> str:
        call = {
            "kind": "review" if kwargs.get("review") else "generation",
            "requested_model": kwargs.get("model") or get_settings().llm_model,
        }
        _CALLS.get().append(call)
        started = time.perf_counter()
        try:
            output = generate(prompt, **kwargs)
        except Exception as exc:
            call["error_type"] = type(exc).__name__
            raise
        else:
            call["output"] = output
            return output
        finally:
            call["ms"] = round(1000 * (time.perf_counter() - started), 2)

    llm._client.chat.completions.create = capture_completion
    llm.generate = capture_generation


async def generate_draft(case: dict, llm: OpenAILLM) -> dict:
    prompt = _build_prompt(case["question"], case["evidence"])
    answer = await asyncio.to_thread(llm.generate, prompt, timeout=15, single_attempt=True)
    return {"draft": answer}


async def review_case(case: dict) -> dict:
    started = time.perf_counter()
    passed, _, verdicts = verify_answer(case["draft"], case["evidence"])
    declined = is_declining_answer(case["draft"], case["question"])
    baseline_ms = (time.perf_counter() - started) * 1000
    result = await _review(case)
    trace = result["trace"][0]
    return {
        "numeric_publishable": passed and not declined,
        "numeric_verdicts": [
            {"claim": v.claim, "supported": v.supported, "citation_id": v.citation_id}
            for v in verdicts
        ],
        "agent_publishable": trace["detail"]["initial_publishable"],
        "baseline_ms": round(baseline_ms, 2),
        "review_ms": trace["latency_ms"],
        "status": result["status"],
        "reason": result["refusal_reason"],
        "revisions": result["retry_count"],
        "answer": result["answer"],
        "citations": [chunk["citation_id"] for chunk in result["retrieved"]],
    }


async def execute(args: argparse.Namespace) -> None:
    llm = get_llm()
    if get_settings().llm_mode != "real" or not isinstance(llm, OpenAILLM):
        raise SystemExit("Set LLM_MODE=real in the benchmark process.")
    data = json.loads(args.cases.read_text(encoding="utf-8"))
    cases = data["cases"]
    if not all(case["external_text_review"] for case in cases):
        raise SystemExit("Some evidence is not approved for external text review.")
    if args.phase == "generate":
        cases = [case for case in cases if case["cohort"] == "natural"]
        drafts_sha = None
    else:
        if args.drafts is None:
            raise SystemExit("Supply the frozen natural draft output with --drafts.")
        generated = json.loads(args.drafts.read_text(encoding="utf-8"))
        if generated["cases_sha256"] != sha256(args.cases):
            raise SystemExit("The drafts were generated from different questions or evidence.")
        drafts_sha = sha256(args.drafts)
        by_id = {row["id"]: row for row in generated["results"]}
        for case in cases:
            if case["cohort"] == "natural":
                record = by_id[case["id"]]
                case["draft"] = record.get("draft")
                case["draft_error"] = record.get("error")

    instrument(llm)
    semaphore = asyncio.Semaphore(args.concurrency)

    async def run(case: dict) -> dict:
        async with semaphore:
            calls: list[dict] = []
            token = _CALLS.set(calls)
            try:
                if args.phase == "generate":
                    result = await generate_draft(case, llm)
                elif case["draft"] is not None:
                    result = await review_case(case)
                else:
                    result = {"error": case["draft_error"], "status": "draft_unavailable"}
            except (OpenAIError, TimeoutError, ConnectionError) as exc:
                result = {"error": type(exc).__name__}
            finally:
                _CALLS.reset(token)
            return {"id": case["id"], **result, "calls": calls}

    started = time.perf_counter()
    results = []
    for done in asyncio.as_completed([run(case) for case in cases]):
        results.append(await done)
        if len(results) % 12 == 0:
            print(f"{args.phase}: {len(results)}/{len(cases)}", flush=True)
    write_json(args.output, {
        "phase": args.phase,
        "cases_sha256": sha256(args.cases),
        "drafts_sha256": drafts_sha,
        "concurrency": args.concurrency,
        "elapsed_seconds": round(time.perf_counter() - started, 2),
        "results": sorted(results, key=lambda result: result["id"]),
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["generate", "review"])
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--drafts", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--concurrency", type=int, default=3)
    args = parser.parse_args()
    if args.concurrency < 1:
        parser.error("--concurrency must be positive.")
    asyncio.run(execute(args))


if __name__ == "__main__":
    main()
