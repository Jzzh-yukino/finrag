"""Self-tests verifying the isolated evaluation schema, metrics, and harness."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

from evaluation.fixtures import build_routing_golden_dataset
from evaluation.metrics import (
    citation_metrics,
    latency_summary,
    numeric_match_strict,
    refusal_metrics,
    retrieval_metrics,
    reviewer_metrics,
    routing_metrics,
    token_and_cost_summary,
)
from evaluation.schema import GoldenDataset, GoldenQuery


def test_golden_schema_rejects_inconsistent_status() -> None:
    with pytest.raises(ValueError, match="answerable query must expect status='done'"):
        GoldenQuery(
            qid="q1",
            question="测试问题",
            expected_route="retrieve",
            expected_answerable=True,
            expected_status="insufficient",
            annotation_source="programmatic_ground_truth",
        )


def test_routing_golden_dataset_validates() -> None:
    data = build_routing_golden_dataset()
    ds = GoldenDataset.model_validate({k: v for k, v in data.items() if k != "disclosure_catalog_seed"})
    assert len(ds.items) == 60


def test_routing_metrics_confusion_matrix_and_macro_f1() -> None:
    gold = ["a", "a", "b", "b"]
    pred = ["a", "b", "b", "b"]
    res = routing_metrics(gold, pred, labels=["a", "b"])
    assert res["accuracy"] == 0.75
    assert res["confusion_matrix"]["a"]["b"] == 1
    assert res["per_class"]["a"]["recall"] == 0.5
    assert res["per_class"]["b"]["recall"] == 1.0
    assert 0.7 < res["macro_f1"] < 0.75


def test_retrieval_metrics_recall_mrr_ndcg() -> None:
    queries = [
        {
            "retrieved_sources": ["doc-b", "doc-a"],
            "retrieved_texts": ["other", "营业收入100.00亿元"],
            "gold_sources": ["doc-a"],
            "gold_evidence_terms": ["100.00亿元"],
        }
    ]
    res = retrieval_metrics(queries, ks=(1, 2))
    assert res["recall@1"] == 0.0
    assert res["recall@2"] == 1.0
    assert res["mrr"] == 0.5
    assert res["evidence_hit@2"] == 1.0
    assert 0.6 < res["ndcg@2"] < 0.65


def test_ndcg_only_credits_new_evidence_once_per_source() -> None:
    row = {"retrieved_sources": ["a"] * 5, "gold_sources": ["a"],
           "retrieved_texts": ["x", "25亿元", "25亿元", "x", "x"],
           "gold_evidence_terms": ["25亿元"]}
    metrics = retrieval_metrics([row])
    assert 0 < metrics["ndcg@1"] < metrics["ndcg@3"] == metrics["ndcg@5"] < 1
    row["retrieved_texts"][0] = "25亿元"
    assert retrieval_metrics([row])["ndcg@5"] == 1


def test_numeric_match_strict_enforces_currency_and_sign() -> None:
    assert numeric_match_strict("营收100万美元", 1_000_000.0, "USD") is True
    assert numeric_match_strict("营收100万美元", 1_000_000.0, "CNY") is False
    assert numeric_match_strict("净利润5.2亿元", -5.2e8, "CNY") is False
    assert numeric_match_strict("净利润-5.2亿元", -5.2e8, "CNY") is True
    assert numeric_match_strict("营收50000万元", 5e8, "CNY") is True


def test_citation_refusal_reviewer_latency_and_cost_metrics() -> None:
    cm = citation_metrics(
        [{"answer": "A[c1][c3]", "returned_citations": ["c1", "c2"], "gold_citations": ["c1", "c2"]}]
    )
    assert cm["phantom_citations"] == 1
    assert cm["citation_precision"] == 0.5
    assert cm["citation_completeness"] == 0.5

    rm = refusal_metrics(
        [
            {"answerable": True, "status": "insufficient"},
            {"answerable": True, "status": "done"},
            {"answerable": False, "status": "insufficient", "refusal_reason": "year_not_in_evidence"},
            {"answerable": False, "status": "insufficient", "refusal_reason": "answer_review_unavailable"},
        ]
    )
    assert rm["false_refusal_rate"] == 0.5
    assert rm["correct_refusal_rate"] == 0.5
    assert rm["unavailable_or_error_count"] == 1

    rev = reviewer_metrics(
        [
            {"draft_correct": False, "blocked": True, "final_correct": True},
            {"draft_correct": False, "blocked": False, "final_correct": False},
            {"draft_correct": True, "blocked": True, "final_correct": False},
            {"draft_correct": True, "blocked": False, "final_correct": True},
        ]
    )
    assert rev["error_detection_rate"] == 0.5
    assert rev["false_kill_rate"] == 0.5

    lat = latency_summary([10.0, 20.0, 30.0, 40.0, 100.0])
    assert lat["p50_ms"] == 30.0
    assert lat["p95_ms"] == 100.0
    assert lat["p99_ms"] == 100.0

    cost = token_and_cost_summary(
        [{"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500, "llm_calls": 2}],
        model_name="deepseek-chat",
    )
    assert cost["tokens_measured"] is True
    assert cost["avg_total_tokens"] == 1500.0
    assert cost["estimated_usd_per_query"] > 0


def test_rerank_ablation_requires_complete_scores(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings
    from evaluation.harness import InMemoryFinRAGStore

    monkeypatch.setattr(get_settings(), "rerank_candidates", 20)
    store = InMemoryFinRAGStore()
    rows = [{"source": str(i), "chunk_index": 0, "text": str(i), "score": 20 - i} for i in range(20)]
    for method in ("vector_search", "keyword_search"):
        monkeypatch.setattr(store, method, Mock(return_value=rows))
    encoder = Mock()
    encoder.rerank.return_value = range(20)
    args = ("营收", np.zeros(512), "hybrid_rrf_rerank")
    hits, _ = store.search_strategy(*args, encoder=encoder)
    assert len(hits) == 8 and hits[0]["source"] == "19" and hits[0]["candidates_scored"] == 20
    assert len(encoder.rerank.call_args.args[1]) == 20
    encoder.rerank.return_value = range(19)
    with pytest.raises(RuntimeError, match="missing"):
        store.search_strategy(*args, encoder=encoder)
    encoder.rerank.side_effect = RuntimeError("unavailable")
    with pytest.raises(RuntimeError, match="missing"):
        store.search_strategy(*args, encoder=encoder)


def test_exported_results_exist_and_parse_json() -> None:
    results_dir = Path(__file__).resolve().parent / "results"
    if not results_dir.exists():
        pytest.skip("Run `python -m evaluation.run_experiments` first")
    for fname in (
        "routing_results.json",
        "retrieval_ablation.json",
        "reviewer_ablation.json",
        "financial_fault_results.json",
        "blind_holdout_results.json",
        "error_attribution.json",
    ):
        p = results_dir / fname
        assert p.exists(), f"Missing {p}"
        json.loads(p.read_text(encoding="utf-8"))


def test_m1_through_m4_exported_gates() -> None:
    from evaluation.run_experiments import (
        RESULTS_DIR,
        check_m1_gates,
        check_m2_gates,
        check_m3_gates,
        check_m4_gates,
    )

    if not RESULTS_DIR.exists():
        pytest.skip("Run the offline experiment suite first")
    retrieval = json.loads((RESULTS_DIR / "retrieval_ablation.json").read_text(encoding="utf-8"))
    reviewer = json.loads((RESULTS_DIR / "reviewer_ablation.json").read_text(encoding="utf-8"))
    faults = json.loads((RESULTS_DIR / "financial_fault_results.json").read_text(encoding="utf-8"))
    routing = json.loads((RESULTS_DIR / "routing_results.json").read_text(encoding="utf-8"))
    blind = json.loads((RESULTS_DIR / "blind_holdout_results.json").read_text(encoding="utf-8"))
    check_m1_gates(retrieval, reviewer, faults)
    check_m2_gates(retrieval, faults, routing)
    check_m3_gates(retrieval, reviewer, faults)
    gates = check_m4_gates(routing, blind)
    assert gates["regression"] == "passed"
    assert gates["m4_acceptance"] == "pending"
    assert gates["independent_real_holdout"] == "not_evaluated"
    with pytest.raises(AssertionError, match="provenance"):
        check_m4_gates(routing, {**blind, "human_blind_verified": True})
