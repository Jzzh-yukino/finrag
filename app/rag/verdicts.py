"""Contract v2 evidence chains. Never serialize rejected draft text or reviewer prose."""
from __future__ import annotations

from app.rag.units import CURRENCIES, FACT_UNITS
from app.rag.verify import _NUM, _number_text, _parse_numbers_ex

_REAL_CURRENCIES = frozenset(CURRENCIES.values())


def _real_currency(code: str | None) -> str:
    return code if code in _REAL_CURRENCIES else ""


def _operands(chunk: dict, claim: str) -> list[dict]:
    cid = chunk["citation_id"]
    if operand := chunk.get("operand"):
        unit = operand["unit"]
        return [{**operand, "citation_id": cid,
                 "currency": _real_currency(FACT_UNITS.get(unit, ("", 1))[0])}]
    if not claim:
        return []
    # Only report source quantities actually used in the verified claim.
    wanted = {
        (q.value, q.currency, q.dimension)
        for q in _parse_numbers_ex(_number_text(claim, keep_years=False))
    }
    if not wanted:
        return []
    result = []
    for q in _parse_numbers_ex(_number_text(chunk["text"], keep_years=False)):
        key = (q.value, q.currency, q.dimension)
        if key not in wanted:
            continue
        wanted.remove(key)
        currency = _real_currency(q.currency)
        unit = {"percent": "%", "multiple": "倍", "per_share": currency + "/股"}.get(
            q.dimension, currency,
        )
        value = q.value
        source = _NUM.fullmatch(q.raw)
        if source and source["unit"] in FACT_UNITS:
            unit = source["unit"]
            value /= FACT_UNITS[unit][1]
        result.append({
            "label": chunk.get("section_path") or chunk["source"], "value": format(value, "f"),
            "unit": unit, "currency": currency, "citation_id": cid,
        })
    return result


def verdict(
    index: int, claim: str, chunks: list[dict], *, decision: str = "supported",
    failure: str | None = None, reason: str = "所引证据已核验",
) -> dict:
    ids = [c["citation_id"] for c in chunks]
    locations = []
    for c in chunks:
        location = dict(c.get("location") or {})
        if not location:
            location = {"kind": "chunk", "source": c["source"],
                        "section_path": c.get("section_path", ""), "chunk_index": c.get("chunk_index")}
        if c.get("document_id"):
            location["document_id"] = c["document_id"]
        locations.append({**location, "citation_id": c["citation_id"]})
    return {
        "claim_id": f"clm-{index}", "claim": claim, "citation_id": "+".join(ids),
        "cited_ids": ids, "supported": decision in {"supported", "non_claim"}, "decision": decision,
        "failure_class": failure, "missing": [reason] if failure else [], "reason": reason,
        "operands": [op for c in chunks for op in _operands(c, claim if not failure else "")],
        "evidence_locations": locations,
    }


def structured_verdicts(result: dict, question: str) -> dict:
    """Deterministic SQL and disclosure paths can also have a verified partial answer."""
    chunks = result.get("retrieved") or []
    gap = result.get("evidence_gap") or result.get("refusal_reason") or ""
    failure = None if result["status"] == "done" else "evidence_gap"
    if result.get("refusal_reason") == "answer_review_unavailable":
        failure = "review_unavailable"
    if "自行预测" in gap:
        failure = "unanswerable"
    items = []
    if failure:
        # A refused operation (e.g. incomparable units) is never a supported claim.
        # Keep only the separately verified operands that were actually published.
        for c in chunks:
            if c.get("operand") and f"[{c['citation_id']}]" in result["answer"]:
                items.append(verdict(len(items) + 1, c["text"], [c]))
    elif claims := result.get("winner_claims"):
        for i, (claim, chunk) in enumerate(zip(claims, chunks, strict=True), 1):
            items.append(verdict(i, claim, [chunk], reason="已核对排名与原文披露值"))
    elif chunks:
        answer = result["answer"]
        values, _, cause = answer.partition("\n")
        if cause and not chunks[-1].get("operand") and len(chunks) > 1:
            items.append(verdict(1, values, chunks[:-1], reason="已按引用原文核对数值和口径"))
            items.append(verdict(2, cause, chunks[-1:], reason="归因来自所引披露原文"))
        else:
            items.append(verdict(1, answer, chunks, reason="已按引用原文核对数值和口径"))
    if failure:
        items.append(verdict(len(items) + 1, question, chunks, decision="missing",
                             reason=gap or "现有证据不足", failure=failure))
    return {"verdicts": items, "failure_class": failure}
