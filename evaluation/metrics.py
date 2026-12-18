"""Independent, strictly verified RAG & Financial QA evaluation metrics.

Important design invariant:
Numeric accuracy here uses an independent, currency-, scale-, and sign-aware parser
rather than reusing `app.rag.verify._same_number` (which has known defects on USD/RMB
mixing, bare-vs-亿元 scaling, and one-sided sign flips).
"""
from __future__ import annotations

import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass
from typing import Any

# Provider reference pricing (USD per 1M tokens) - explicitly labeled as pricing-model estimates.
# Source: DeepSeek API public pricing (deepseek-chat cache-miss input $0.27/1M, output $1.10/1M;
# deepseek-chat / deepseek-flash standard tier reference). Always configurable per run.
DEFAULT_PRICING_USD_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-flash": (0.14, 0.28),
    "gpt-4o-mini": (0.15, 0.60),
}

_CITATION_TAG_RE = re.compile(r"\[(c\d+)\]")

# Independent strict number+unit+currency regex (handles 百万美元/亿美元/万美元/港元/欧元/亿元/万元/千元/元/%)
_STRICT_NUM_RE = re.compile(
    r"(?<![\d.])"
    r"(?P<sign>[+\-\u2212\uFF0D负正]?)"
    r"(?P<num>(?:\d{1,3}(?:[,\uFF0C]\d{3})+|\d+)(?:\.\d+)?)"
    r"(?:\s*(?P<unit>百万美元|亿美元|万美元|美元/股|美元|百万欧元|欧元/股|欧元|"
    r"亿港元|万港元|港元|百万元|亿元|万元|千元|元/股|亿|万|元|%|％|倍))?"
    r"(?![\d.])"
)

_UNIT_TABLE: dict[str, tuple[str, float]] = {
    "亿元": ("CNY", 1e8),
    "亿": ("CNY", 1e8),
    "百万元": ("CNY", 1e6),
    "万元": ("CNY", 1e4),
    "万": ("CNY", 1e4),
    "千元": ("CNY", 1e3),
    "元": ("CNY", 1.0),
    "元/股": ("CNY_PER_SHARE", 1.0),
    "亿美元": ("USD", 1e8),
    "百万美元": ("USD", 1e6),
    "万美元": ("USD", 1e4),
    "美元": ("USD", 1.0),
    "美元/股": ("USD_PER_SHARE", 1.0),
    "百万欧元": ("EUR", 1e6),
    "欧元": ("EUR", 1.0),
    "欧元/股": ("EUR_PER_SHARE", 1.0),
    "亿港元": ("HKD", 1e8),
    "万港元": ("HKD", 1e4),
    "港元": ("HKD", 1.0),
    "%": ("PERCENT", 1.0),
    "％": ("PERCENT", 1.0),
    "倍": ("RATIO", 1.0),
}


@dataclass(frozen=True)
class ParsedQuantity:
    raw: str
    value: float
    currency: str
    canonical_value: float
    explicit_negative: bool


def parse_strict_quantities(text: str) -> list[ParsedQuantity]:
    """Parse financial quantities preserving exact currency, scale, and sign."""
    cleaned = _CITATION_TAG_RE.sub(" ", text)
    out: list[ParsedQuantity] = []
    for match in _STRICT_NUM_RE.finditer(cleaned):
        raw_num = match.group("num").replace(",", "").replace("，", "")
        try:
            val = float(raw_num)
        except ValueError:
            continue
        sign = match.group("sign") or ""
        neg = sign in {"-", "\u2212", "\uFF0D", "负"}
        if neg:
            val = -val
        unit = match.group("unit") or ""
        currency, factor = _UNIT_TABLE.get(unit, ("NONE", 1.0))
        out.append(
            ParsedQuantity(
                raw=match.group(0),
                value=val,
                currency=currency,
                canonical_value=val * factor,
                explicit_negative=neg,
            )
        )
    return out


# ---------------------------------------------------------------------------
# 1. Routing metrics: Accuracy, Macro-F1, Per-Class P/R/F1, Confusion Matrix
# ---------------------------------------------------------------------------


def routing_metrics(
    gold_labels: list[str],
    pred_labels: list[str],
    labels: list[str] | None = None,
) -> dict[str, Any]:
    if len(gold_labels) != len(pred_labels):
        raise ValueError("gold_labels and pred_labels must have equal length")
    if not gold_labels:
        return {
            "n": 0,
            "accuracy": 0.0,
            "macro_f1": 0.0,
            "per_class": {},
            "confusion_matrix": {},
        }
    all_labels = labels or sorted(set(gold_labels) | set(pred_labels))
    cm: dict[str, dict[str, int]] = {
        g: {p: 0 for p in all_labels} for g in all_labels
    }
    for g, p in zip(gold_labels, pred_labels, strict=True):
        cm.setdefault(g, {lbl: 0 for lbl in all_labels})
        cm[g][p] = cm[g].get(p, 0) + 1

    correct = sum(g == p for g, p in zip(gold_labels, pred_labels, strict=True))
    per_class: dict[str, dict[str, float | int]] = {}
    f1s: list[float] = []
    for lbl in all_labels:
        tp = cm[lbl].get(lbl, 0)
        fp = sum(cm[g].get(lbl, 0) for g in all_labels if g != lbl)
        fn = sum(cm[lbl].get(p, 0) for p in all_labels if p != lbl)
        support = tp + fn
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
        per_class[lbl] = {
            "support": support,
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
        }
        if support > 0:
            f1s.append(f1)

    macro_f1 = sum(f1s) / len(f1s) if f1s else 0.0
    return {
        "n": len(gold_labels),
        "correct": correct,
        "accuracy": round(correct / len(gold_labels), 4),
        "macro_f1": round(macro_f1, 4),
        "per_class": per_class,
        "confusion_matrix": cm,
    }


# ---------------------------------------------------------------------------
# 2. Retrieval metrics: Recall@K, Evidence Hit@K, MRR, nDCG@K
# ---------------------------------------------------------------------------


def dcg_at_k(relevances: list[float], k: int) -> float:
    return sum(
        (2.0**rel - 1.0) / math.log2(rank + 1)
        for rank, rel in enumerate(relevances[:k], start=1)
        if rel > 0
    )


def ndcg_at_k(relevances: list[float], ideal_relevances: list[float], k: int) -> float:
    idcg = dcg_at_k(sorted(ideal_relevances, reverse=True), k)
    if idcg <= 0:
        return 0.0
    return dcg_at_k(relevances, k) / idcg


def retrieval_metrics(
    queries: list[dict[str, Any]],
    ks: tuple[int, ...] = (1, 3, 5, 8),
) -> dict[str, Any]:
    """Compute Recall@K (source & multi-source full recall), Evidence Hit@K, MRR, nDCG@K.

    Each query entry expects:
      - retrieved_sources: list[str]
      - retrieved_texts: list[str]
      - gold_sources: list[str]  (1 for single-hop, >=2 for multi-company/multi-hop)
      - gold_evidence_terms: list[str] (optional)
      - graded_rels: list[float] (optional, aligned to retrieved_sources; otherwise derived)
      - ideal_rels: list[float] (optional)
    """
    n = len(queries)
    if n == 0:
        return {"n": 0}
    recall_any = {k: 0 for k in ks}
    recall_all = {k: 0 for k in ks}
    ev_hit = {k: 0 for k in ks}
    ndcg_acc = {k: 0.0 for k in ks}
    mrr_sum = 0.0

    for q in queries:
        ret_sources: list[str] = q["retrieved_sources"]
        ret_texts: list[str] = q.get("retrieved_texts", [])
        gold_sources: set[str] = set(q["gold_sources"])
        terms: list[str] = q.get("gold_evidence_terms", [])
        num_terms = [t for t in terms if re.search(r"\d", t)] or terms

        # First-hit reciprocal rank
        first_rank = next(
            (idx for idx, src in enumerate(ret_sources, 1) if src in gold_sources),
            None,
        )
        if first_rank is not None:
            mrr_sum += 1.0 / first_rank

        # Graded relevance per retrieved position:
        # 2 = gold source AND contains evidence value terms; 1 = gold source; 0 = non-gold
        if "graded_rels" in q:
            rels = list(q["graded_rels"])
            ideal = list(q.get("ideal_rels") or sorted(rels, reverse=True))
        else:
            # The ideal list contains one entry per source. Credit a source once,
            # adding only its incremental gain if a later block supplies evidence.
            best_gain: dict[str, float] = {}
            rels = []
            for idx, src in enumerate(ret_sources):
                text = ret_texts[idx] if idx < len(ret_texts) else ""
                grade = 0
                if src in gold_sources:
                    grade = 2 if num_terms and all(t in text for t in num_terms) else 1
                gain = 2.0 ** grade - 1.0
                previous = best_gain.get(src, 0.0)
                rels.append(math.log2(1.0 + max(gain - previous, 0.0)))
                best_gain[src] = max(previous, gain)
            ideal = [2.0 if num_terms else 1.0] * len(gold_sources)

        for k in ks:
            top_srcs = set(ret_sources[:k])
            if gold_sources & top_srcs:
                recall_any[k] += 1
            if gold_sources and gold_sources <= top_srcs:
                recall_all[k] += 1
            if num_terms and any(all(t in txt for t in num_terms) for txt in ret_texts[:k]):
                ev_hit[k] += 1
            ndcg_acc[k] += ndcg_at_k(rels, ideal, k)

    out: dict[str, Any] = {"n": n, "mrr": round(mrr_sum / n, 4)}
    for k in ks:
        out[f"recall@{k}"] = round(recall_any[k] / n, 4)
        out[f"full_recall@{k}"] = round(recall_all[k] / n, 4)
        out[f"evidence_hit@{k}"] = round(ev_hit[k] / n, 4)
        out[f"ndcg@{k}"] = round(ndcg_acc[k] / n, 4)
    return out


# ---------------------------------------------------------------------------
# 3. Numeric accuracy (strict currency + scale + sign)
# ---------------------------------------------------------------------------


def numeric_match_strict(
    answer_text: str,
    expected_canonical: float,
    expected_currency: str,
    *,
    rel_tol: float = 1e-4,
    abs_tol: float = 1e-4,
    must_preserve_sign: bool = True,
) -> bool:
    """Return True iff answer_text contains a quantity matching value, currency, and sign."""
    quantities = parse_strict_quantities(answer_text)
    for q in quantities:
        if expected_currency != "NONE" and q.currency != expected_currency:
            continue
        if must_preserve_sign and (q.canonical_value < 0) != (expected_canonical < 0):
            continue
        if math.isclose(
            q.canonical_value, expected_canonical, rel_tol=rel_tol, abs_tol=abs_tol
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# 4. Citation Precision & Completeness
# ---------------------------------------------------------------------------


def citation_metrics(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute citation precision, completeness (recall), and phantom citation rate.

    Each item expects:
      - answer: str
      - returned_citations: list[str] (citation_ids actually present in retrieved)
      - gold_citations: list[str] (expected citation_ids or source identifiers)
      - cited_sources: list[str] (optional: sources corresponding to inline [cN])
      - gold_sources: list[str] (optional: expected source ids)
    """
    total_cited = 0
    valid_cited = 0
    phantom_cited = 0
    gold_total = 0
    gold_covered = 0
    exact_match_count = 0

    for item in items:
        inline = list(dict.fromkeys(_CITATION_TAG_RE.findall(item.get("answer", ""))))
        returned = set(item.get("returned_citations", []))
        gold = set(item.get("gold_citations", []))

        total_cited += len(inline)
        phantom = [c for c in inline if c not in returned]
        phantom_cited += len(phantom)

        if gold:
            valid = [c for c in inline if c in gold and c in returned]
            valid_cited += len(valid)
            gold_total += len(gold)
            gold_covered += len(gold & set(inline) & returned)
            if set(inline) == gold and set(inline) <= returned:
                exact_match_count += 1
        else:
            valid_cited += len([c for c in inline if c in returned])

    precision = valid_cited / total_cited if total_cited else 0.0
    completeness = gold_covered / gold_total if gold_total else 0.0
    phantom_rate = phantom_cited / total_cited if total_cited else 0.0
    return {
        "n": len(items),
        "total_inline_citations": total_cited,
        "valid_inline_citations": valid_cited,
        "phantom_citations": phantom_cited,
        "citation_precision": round(precision, 4),
        "citation_completeness": round(completeness, 4),
        "phantom_citation_rate": round(phantom_rate, 4),
        "exact_citation_set_rate": round(exact_match_count / len(items), 4) if items else 0.0,
    }


# ---------------------------------------------------------------------------
# 5. Refusal metrics: Correct Refusal Rate & False Refusal Rate
# ---------------------------------------------------------------------------


def refusal_metrics(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute Correct Refusal Rate (unanswerable refused) & False Refusal Rate (answerable refused).

    Each item expects:
      - answerable: bool
      - status: str ('done' | 'insufficient' | 'failed' | 'timeout')
      - refusal_reason: str (optional)
    Note: `answer_review_unavailable` / `failed` / `timeout` is counted separately and NOT
    credited as a proper refusal (matching `app/eval/runner.py` line 400).
    """
    ans_items = [x for x in items if x["answerable"]]
    unans_items = [x for x in items if not x["answerable"]]

    false_refused = sum(x["status"] == "insufficient" for x in ans_items)
    correct_refused = sum(
        x["status"] == "insufficient" and x.get("refusal_reason") != "answer_review_unavailable"
        for x in unans_items
    )
    unans_leaked = sum(x["status"] == "done" for x in unans_items)
    unavailable = sum(
        x.get("refusal_reason") == "answer_review_unavailable" or x["status"] in {"failed", "timeout"}
        for x in items
    )

    return {
        "answerable_n": len(ans_items),
        "unanswerable_n": len(unans_items),
        "correct_refusal_count": correct_refused,
        "correct_refusal_rate": round(correct_refused / len(unans_items), 4) if unans_items else 0.0,
        "unanswerable_leak_count": unans_leaked,
        "unanswerable_leak_rate": round(unans_leaked / len(unans_items), 4) if unans_items else 0.0,
        "false_refusal_count": false_refused,
        "false_refusal_rate": round(false_refused / len(ans_items), 4) if ans_items else 0.0,
        "unavailable_or_error_count": unavailable,
        "unavailable_or_error_rate": round(unavailable / len(items), 4) if items else 0.0,
    }


# ---------------------------------------------------------------------------
# 6. Reviewer metrics: Error Detection Rate (TPR) & False Kill Rate (FPR)
# ---------------------------------------------------------------------------


def reviewer_metrics(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute Reviewer Error Detection Rate (wrong drafts blocked) & False Kill Rate (correct blocked).

    Each item expects:
      - draft_correct: bool
      - blocked: bool | None  (None if reviewer unavailable/errored)
      - final_correct: bool (optional)
      - answerable: bool (optional)
      - revised: bool (optional)
      - unavailable: bool (optional)
    """
    measurable = [x for x in items if isinstance(x.get("blocked"), bool)]
    wrong = [x for x in measurable if not x["draft_correct"]]
    correct = [x for x in measurable if x["draft_correct"]]

    tp = sum(bool(x["blocked"]) for x in wrong)
    fn = len(wrong) - tp
    fp = sum(bool(x["blocked"]) for x in correct)
    tn = len(correct) - fp

    edr = tp / len(wrong) if wrong else 0.0
    fkr = fp / len(correct) if correct else 0.0
    prec = tp / (tp + fp) if (tp + fp) else 0.0
    f1 = (2 * prec * edr / (prec + edr)) if (prec + edr) else 0.0

    unavail = sum(bool(x.get("unavailable")) for x in items)
    revised_items = [x for x in items if x.get("revised")]
    answerable_items = [x for x in items if x.get("answerable", True)]
    e2e_ok = sum(bool(x.get("final_correct")) for x in items if "final_correct" in x)
    e2e_den = sum("final_correct" in x for x in items)

    return {
        "n": len(items),
        "measurable_n": len(measurable),
        "wrong_drafts_n": len(wrong),
        "correct_drafts_n": len(correct),
        "wrong_blocked_tp": tp,
        "wrong_leaked_fn": fn,
        "correct_blocked_fp": fp,
        "correct_passed_tn": tn,
        "error_detection_rate": round(edr, 4),
        "false_kill_rate": round(fkr, 4),
        "block_precision": round(prec, 4),
        "block_f1": round(f1, 4),
        "unavailable_count": unavail,
        "unavailable_rate": round(unavail / len(items), 4) if items else 0.0,
        "revised_count": len(revised_items),
        "end2end_correct_count": e2e_ok,
        "end2end_total": e2e_den,
        "end2end_accuracy": round(e2e_ok / e2e_den, 4) if e2e_den else None,
        "answerable_n": len(answerable_items),
    }


# ---------------------------------------------------------------------------
# 7. Latency (P50, P95, P99) & Token / Cost Accounting
# ---------------------------------------------------------------------------


def percentile_nearest_rank(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * pct / 100.0) - 1))
    return float(ordered[idx])


def latency_summary(samples_ms: list[float]) -> dict[str, float | int]:
    if not samples_ms:
        return {"n": 0, "mean_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
    ordered = sorted(samples_ms)
    return {
        "n": len(ordered),
        "mean_ms": round(statistics.fmean(ordered), 2),
        "p50_ms": round(percentile_nearest_rank(ordered, 50), 2),
        "p95_ms": round(percentile_nearest_rank(ordered, 95), 2),
        "p99_ms": round(percentile_nearest_rank(ordered, 99), 2),
        "max_ms": round(ordered[-1], 2),
    }


def token_and_cost_summary(
    usages: list[dict[str, int]],
    *,
    model_name: str = "deepseek-chat",
    pricing_usd_per_1m: tuple[float, float] | None = None,
    usd_to_cny: float = 7.2,
) -> dict[str, Any]:
    """Compute aggregate & per-query token consumption and reference API cost."""
    n = len(usages)
    if n == 0:
        return {"n": 0, "tokens_measured": False}
    prompt = sum(int(u.get("prompt_tokens", 0)) for u in usages)
    completion = sum(int(u.get("completion_tokens", 0)) for u in usages)
    total = sum(int(u.get("total_tokens", 0)) for u in usages)
    calls = sum(int(u.get("llm_calls", 0)) for u in usages)
    measured = total > 0 or prompt > 0 or completion > 0

    in_rate, out_rate = pricing_usd_per_1m or DEFAULT_PRICING_USD_PER_1M.get(
        model_name, DEFAULT_PRICING_USD_PER_1M["deepseek-chat"]
    )
    total_usd = (prompt * in_rate + completion * out_rate) / 1_000_000.0
    per_query_usd = total_usd / n
    return {
        "n": n,
        "model_pricing_ref": model_name,
        "input_usd_per_1m": in_rate,
        "output_usd_per_1m": out_rate,
        "tokens_measured": measured,
        "total_llm_calls": calls,
        "avg_llm_calls_per_query": round(calls / n, 3),
        "total_prompt_tokens": prompt,
        "total_completion_tokens": completion,
        "total_tokens": total,
        "avg_prompt_tokens": round(prompt / n, 1),
        "avg_completion_tokens": round(completion / n, 1),
        "avg_total_tokens": round(total / n, 1),
        "estimated_total_usd": round(total_usd, 6),
        "estimated_usd_per_query": round(per_query_usd, 6),
        "estimated_cny_per_query": round(per_query_usd * usd_to_cny, 6),
    }


def error_attribution_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(r["attribution"] for r in records)
    total = len(records)
    return {
        "total_failures": total,
        "by_category": {
            cat: {"count": cnt, "share": round(cnt / total, 4) if total else 0.0}
            for cat, cnt in counts.most_common()
        },
    }
