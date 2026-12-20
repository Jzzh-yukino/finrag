"""Reproducible, zero-cost, isolated evaluation runner for FinRAG reliability review.

Executes:
  1. Routing benchmark (60 golden cases -> Accuracy, Macro-F1, Confusion Matrix)
  2. Controlled retrieval ablations on full 1,000-report / 8,000-chunk holdout_v2 corpus
     + 30 adversarial retrieval queries using real cached BAAI/bge-small-zh-v1.5 ONNX weights
  3. Controlled Reviewer ablations (No Reviewer / Code / Pure LLM Replay / Code+LLM Hybrid)
     on 120 frozen SEC 10-K cases, 18 Alphabet/MSFT cases, and 20 adversarial stress tests
  4. Financial reliability & anomaly fault-injection suite (32 tests across Time, Unit,
     Metric Definition, Version/Restatement, Forecast/Actual, Missing Evidence, SSE/State)
  5. Unified 9-category error attribution across all observed failures

Safety invariants:
  - Never modifies any file under `app/` or `tests/`
  - Never connects to PostgreSQL, Redis, or any paid external LLM/vision API
  - Never fabricates metrics; explicitly reports offline blockers (e.g. uncached reranker)
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

# Guarantee offline mock defaults before importing app modules that inspect settings
os.environ["EMBEDDING_MODE"] = "mock"
os.environ["LLM_MODE"] = "mock"

import numpy as np
from fastapi.testclient import TestClient

from app.api import main as api_main
from app.core.config import get_settings
from app.eval.holdout import HOLDOUT_V2_CORPUS_SEED, build_holdout_v2
from app.rag import answer_review, graph, rerank
from app.rag.aggregate import detect_aggregate, industry_words
from app.rag.chunker import chunk_document
from app.rag.corpus import build_corpus
from app.rag.documents import catalog as disclosure_catalog
from app.rag.documents.query import answer_disclosure
from app.rag.fact_extract import IngestDoc, extract_facts
from app.rag.graph import route_after_understand
from app.rag.llm import get_llm
from app.rag.retrieve import mentioned
from app.rag.verify import is_declining_answer, verify_answer
from evaluation.blind_holdout import export_blind_manifest, run_blind_holdout
from evaluation.fixtures import (
    build_docx_financial_fixture,
    build_html_mixed_units_and_currency,
    build_html_restatement_filings,
    build_routing_golden_dataset,
    build_xlsx_financial_fixture,
    save_static_datasets,
)
from evaluation.harness import (
    DEFAULT_LOCAL_FASTEMBED_CACHE,
    InMemoryDisclosureCatalog,
    InMemoryFinRAGStore,
    OfflineLocalEmbedder,
)
from evaluation.metrics import (
    citation_metrics,
    error_attribution_summary,
    latency_summary,
    numeric_match_strict,
    refusal_metrics,
    retrieval_metrics,
    reviewer_metrics,
    routing_metrics,
    token_and_cost_summary,
)
from evaluation.schema import GoldenDataset

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = Path(__file__).resolve().parent
DATASETS_DIR = EVAL_DIR / "datasets"
RESULTS_DIR = EVAL_DIR / "results"


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Routing Evaluation
# ---------------------------------------------------------------------------


def run_routing_evaluation() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = build_routing_golden_dataset()
    # Validate against Pydantic GoldenDataset schema
    GoldenDataset.model_validate(
        {k: v for k, v in data.items() if k != "disclosure_catalog_seed"}
    )

    catalog = InMemoryDisclosureCatalog()
    catalog.documents = list(data["disclosure_catalog_seed"])

    gold_all: list[str] = []
    pred_all: list[str] = []
    gold_3cls: list[str] = []
    pred_3cls: list[str] = []
    latencies: list[float] = []
    details: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    from app.rag.planner import should_use_planner

    for item in data["items"]:
        t0 = time.perf_counter()
        q = item["question"]
        doc_id = item.get("document_id")
        inds = mentioned(q, industry_words())
        spec = detect_aggregate(q)
        docs = catalog.select_documents(q, doc_id)
        use_planner = should_use_planner(
            q,
            document_id=doc_id,
            industries=inds,
            aggregate_spec=spec,
            disclosure_documents=docs,
        )
        raw_pred = route_after_understand(
            {
                "document_id": doc_id,
                "aggregate": spec.__dict__ if spec else None,
                "disclosure_documents": docs,
                "use_planner": use_planner,
            }
        )
        pred = "multi_intent_unsupported" if raw_pred == "planner" else raw_pred
        lat_ms = (time.perf_counter() - t0) * 1000.0
        latencies.append(lat_ms)

        gold = item["expected_route"]
        gold_all.append(gold)
        pred_all.append(pred)
        if gold != "multi_intent_unsupported":
            gold_3cls.append(gold)
            pred_3cls.append(pred)

        ok = gold == pred
        details.append(
            {
                "qid": item["qid"],
                "question": q,
                "gold_route": gold,
                "pred_route": pred,
                "raw_pred_route": raw_pred,
                "correct": ok,
                "detected_aggregate": spec.__dict__ if spec else None,
                "matched_disclosure_docs": [d["company"] for d in docs],
                "latency_ms": round(lat_ms, 3),
                "notes": item.get("notes", ""),
            }
        )
        if not ok:
            if item["qid"] in {"R-DIS-13", "R-DIS-14"}:
                loc = "app/rag/documents/catalog.py:403"
                cause = "PostgreSQL strpos($1, company) is case-sensitive; lowercase/uppercase 'alphabet' misses 'Alphabet'."
                attr = "routing_error"
            elif item["qid"].startswith("R-AGG-"):
                loc = "app/rag/aggregate.py:47-89"
                cause = item.get("notes") or "Aggregate intent detector misses min/avg/topN/OOD-industry."
                attr = "routing_error"
            else:
                loc = "app/rag/graph.py:162-168"
                cause = item.get("notes") or "Single-route IF/ELSE lacks multi-intent/multi-hop decomposition."
                attr = "routing_error"
            failures.append(
                {
                    "sample_id": item["qid"],
                    "suite": "routing_golden",
                    "question": q,
                    "expected": gold,
                    "actual": pred,
                    "attribution": attr,
                    "code_location": loc,
                    "root_cause": cause,
                }
            )

    labels_4 = ["retrieve", "aggregate", "disclosure", "multi_intent_unsupported"]
    labels_3 = ["retrieve", "aggregate", "disclosure"]
    report = {
        "dataset_id": data["dataset_id"],
        "n": len(details),
        "metrics_4class_with_multi_intent": routing_metrics(gold_all, pred_all, labels=labels_4),
        "metrics_3class_single_intent_only": routing_metrics(gold_3cls, pred_3cls, labels=labels_3),
        "latency_ms": latency_summary(latencies),
        "details": details,
    }
    _write_json(RESULTS_DIR / "routing_results.json", report)
    return report, failures


# ---------------------------------------------------------------------------
# 2. Controlled Retrieval Ablation (Real bge-small-zh-v1.5 + Exact BM25 Mirror)
# ---------------------------------------------------------------------------


def _build_adversarial_retrieval_queries(reports: list) -> list[dict[str, Any]]:
    """Build 30 targeted retrieval queries exposing architectural failure modes."""
    by_industry_year: dict[tuple[str, int], list] = {}
    for r in reports:
        by_industry_year.setdefault((r.industry, r.year), []).append(r)

    queries: list[dict[str, Any]] = []

    # 1) 10 multi-company same-industry comparisons (exposes single-anchor 2x bias)
    # Pick pairs where Company A has a longer name or same length; in corpus all shorts are 4 chars,
    # so pick 4-char short vs 3-char abbr -> detect_anchor ALWAYS picks the 4-char company!
    ne_2024 = by_industry_year[("新能源", 2024)]
    for i in range(10):
        a = ne_2024[i * 2]
        b = ne_2024[i * 2 + 1]
        queries.append(
            {
                "qid": f"ADV-RET-MC-{i+1:02d}",
                "subtype": "multi_company_comparison",
                "question": f"对比{a.company.short}和{b.company.abbr}在2024年的营业收入分别是多少？",
                "gold_sources": [a.source, b.source],
                "gold_evidence_terms": [f"{a.revenue:.2f}亿元", f"{b.revenue:.2f}亿元"],
                "expected_industries": ["新能源"],
            }
        )

    # 2) 10 cross-industry comparisons (exposes single-industry metadata filter dropping 2nd industry!)
    ind_pairs = [
        ("新能源", "半导体"),
        ("半导体", "医药生物"),
        ("医药生物", "食品饮料"),
        ("食品饮料", "银行"),
        ("银行", "新能源"),
    ]
    for i in range(10):
        ind1, ind2 = ind_pairs[i % len(ind_pairs)]
        r1 = by_industry_year[(ind1, 2024)][i]
        r2 = by_industry_year[(ind2, 2024)][i]
        queries.append(
            {
                "qid": f"ADV-RET-CI-{i+1:02d}",
                "subtype": "cross_industry_comparison",
                "question": f"对比{ind1}行业的{r1.company.short}与{ind2}行业的{r2.company.short}2024年营业收入",
                "gold_sources": [r1.source, r2.source],
                "gold_evidence_terms": [f"{r1.revenue:.2f}亿元", f"{r2.revenue:.2f}亿元"],
                "expected_industries": [ind1, ind2],
            }
        )

    # 3) 10 long-prefix natural queries (exposes _extract_terms(limit=12) truncating company/year!)
    semi_2023 = by_industry_year[("半导体", 2023)]
    for i in range(10):
        r = semi_2023[i]
        fact = next(f for f in r.facts if f.metric == "毛利率")
        queries.append(
            {
                "qid": f"ADV-RET-LQ-{i+1:02d}",
                "subtype": "long_query_truncation",
                "question": (
                    f"请帮我查阅并核实一下研报数据库里用缩写{r.company.abbr}标记的这家半导体公司"
                    f"在2023年度报告中披露的毛利率是多少？"
                ),
                "gold_sources": [r.source],
                "gold_evidence_terms": list(fact.evidence_terms),
                "expected_industries": ["半导体"],
            }
        )
    return queries


def _run_chunk_tail_truncation_probe(embedder: OfflineLocalEmbedder) -> dict[str, Any]:
    """Controlled micro-experiment proving BM25 `limit=64` blindness on long chunks."""
    # Realistic 520-char single-paragraph financial footnote chunk (<= chunk_max_chars=600)
    filler = (
        "报告期内公司持续深化全球供应链协同布局，推进智能制造产线自动化改造与工艺良率提升，"
        "同步完善客户分级服务机制并加强上游核心原材料战略锁价管理，强化运营资金周转效率。"
        "公司坚持稳健经营方针，积极拓展海外渠道并优化区域产品交付周期，保障核心项目按期履约。"
        "此外公司围绕绿色低碳转型加大节能设备投入，持续完善内部控制与合规治理体系，降低运营波动。"
    )
    needle_sentence = "2024年公司向境外子公司提供担保余额为38.45亿元，期末存货跌价准备计提4.12亿元。"
    long_text = f"# 宏远装备2024年年度报告\n\n## 一、财务附注\n\n{filler}{needle_sentence}\n"
    distractor_text = (
        "# 宏远装备2024年年度报告\n\n## 一、财务附注\n\n"
        "报告期内公司整体经营平稳，期末资产结构保持稳健，各项费用控制在预算范围内。\n"
    )

    from app.rag.corpus import Company, Report

    c1 = Company("宏远装备", "宏远装备股份有限公司", "600991", "新能源", "宏装备", "G99")
    c2 = Company("宏远智能", "宏远智能股份有限公司", "600992", "新能源", "宏智能", "G99")
    r1 = Report("新能源-991-宏远装备-2024", "宏远装备2024年报", "新能源", "2025-04-01", long_text, [], c1, 2024)
    r2 = Report("新能源-992-宏远智能-2024", "宏远智能2024年报", "新能源", "2025-04-01", distractor_text, [], c2, 2024)

    store_prod = InMemoryFinRAGStore()
    store_prod.ingest_reports([r1, r2], embedder)

    store_unbounded = InMemoryFinRAGStore()
    store_unbounded.ingest_reports([r1, r2], embedder)

    q = "担保余额 存货跌价准备"
    prod_hits = store_prod.keyword_search(q, top_k=5)
    unb_hits = store_unbounded.keyword_search(q, top_k=5)
    chunk_len = len(store_prod.chunks[0]["text"])
    total_unique_terms = len(set(store_unbounded.postings.keys()))
    indexed_terms_chunk0 = sum(1 for plist in store_prod.postings.values() if any(cid == 0 for cid, _ in plist))

    return {
        "chunk_char_len": chunk_len,
        "query": q,
        "needle_present_in_chunk_text": "担保余额" in store_prod.chunks[0]["text"],
        "prod_indexed_terms_for_chunk0": indexed_terms_chunk0,
        "unbounded_unique_terms_total": total_unique_terms,
        "prod_bm25_hits": len(prod_hits),
        "unbounded_bm25_hits": len(unb_hits),
        "prod_missed_needle": not prod_hits or prod_hits[0]["source"] != r1.source,
        "unbounded_found_needle": len(unb_hits) > 0 and unb_hits[0]["source"] == r1.source,
    }


def run_retrieval_ablations() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    embedder = OfflineLocalEmbedder(cache_dir=DEFAULT_LOCAL_FASTEMBED_CACHE)
    reports = build_corpus(n_companies=200, years=(2021, 2022, 2023, 2024, 2025), seed=HOLDOUT_V2_CORPUS_SEED)
    hv2 = build_holdout_v2(reports)
    answerable_hv2 = [q for q in hv2 if q.expected == "answer"]
    adv_queries = _build_adversarial_retrieval_queries(reports)

    # Cache embeddings on disk in evaluation/results/ to make repeated runs fast & deterministic
    vec_cache = RESULTS_DIR / "hv2_bge_small_zh_chunks.npy"
    store_prod = InMemoryFinRAGStore()
    if vec_cache.exists():
        precomp = np.load(vec_cache)
        ingest_stats = store_prod.ingest_reports(reports, precomputed_vectors=precomp)
    else:
        ingest_stats = store_prod.ingest_reports(reports, embedder=embedder)
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        np.save(vec_cache, store_prod.vectors)

    # Production is now unbounded. Retain the reference run for historical report compatibility.
    store_unbounded = InMemoryFinRAGStore()
    store_unbounded.ingest_reports(reports, precomputed_vectors=store_prod.vectors)

    # Embed all queries once (measured per-query embed latency too)
    all_q_texts = [q.question for q in answerable_hv2] + [q["question"] for q in adv_queries]
    embed_latencies_ms: list[float] = []
    q_vecs_list = []
    for txt in all_q_texts:
        t0 = time.perf_counter()
        v = embedder.embed([txt])[0]
        embed_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        q_vecs_list.append(v)
    hv2_vecs = q_vecs_list[: len(answerable_hv2)]
    adv_vecs = q_vecs_list[len(answerable_hv2) :]

    # Verify reranker offline status (never fake!)
    rerank_status: dict[str, Any]
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        encoder = TextCrossEncoder(
            "BAAI/bge-reranker-base", cache_dir=str(DEFAULT_LOCAL_FASTEMBED_CACHE),
            local_files_only=True, threads=6,
        )
        rerank_status = {
            "available_offline": True, "model": "BAAI/bge-reranker-base",
            "candidates": get_settings().rerank_candidates, "threads": 6,
        }
    except Exception as exc:  # noqa: BLE001
        encoder = None
        # Also verify production rerank.py fallback behavior when encoder unavailable
        orig_failed = rerank._load_failed
        rerank._load_failed = True
        probe_out = rerank.rerank("营收", [{"text": "a", "score": 1.0}], top_n=1)
        rerank._load_failed = orig_failed
        rerank_status = {
            "available_offline": False,
            "reason": f"Model BAAI/bge-reranker-base (1.04GB) not cached locally ({type(exc).__name__})",
            "fallback_preserves_order": probe_out == [{"text": "a", "score": 1.0}],
            "fallback_sets_rerank_score": "rerank_score" in probe_out[0],
        }

    # Define controlled retrieval configs
    configs = [
        ("bm25_prod", store_prod, "bm25", False, False),
        ("vector_bge_small_zh", store_prod, "vector", False, False),
        ("hybrid_minmax_no_anchor", store_prod, "hybrid_minmax_no_anchor", False, False),
        ("hybrid_minmax_prod", store_prod, "hybrid_minmax", False, False),
        ("hybrid_rrf_no_anchor", store_prod, "hybrid_rrf_no_anchor", False, False),
        ("hybrid_rrf_prod", store_prod, "hybrid_rrf", False, False),
        ("meta_filter_plus_hybrid_prod", store_prod, "hybrid_minmax", True, False),
        # Historical diagnostic configurations now coincide with production.
        ("diag_bm25_no_truncation", store_unbounded, "bm25", False, False),
        ("diag_hybrid_fixed_abbr_anchor", store_prod, "hybrid_minmax", False, True),
    ]

    rerank_configs = {"hybrid_rrf_rerank": False, "meta_filter_plus_hybrid_rerank": True}
    if encoder is not None:
        configs.extend((name, store_prod, "hybrid_rrf_rerank", meta, False)
                       for name, meta in rerank_configs.items())
    ind_vocab = tuple({d.industry for d in store_prod.documents.values()} | set(industry_words()))
    hv2_summary: dict[str, Any] = {}
    adv_summary: dict[str, Any] = {}
    failures: list[dict[str, Any]] = []

    for name, st_obj, strat, use_meta_filter, fix_abbr in configs:
        print(f"      Measuring {name}...", flush=True)
        # --- Suite A: holdout_v2 (160 answerable) ---
        eval_rows = []
        by_cat: dict[str, list[dict[str, Any]]] = {"exact": [], "abbr": [], "calculation": []}
        by_sub: dict[str, list[dict[str, Any]]] = {}
        lats = []
        anchor_hits_abbr = 0
        abbr_total = 0
        scored_pairs = filtered_questions = 0

        for idx, q in enumerate(answerable_hv2):
            industries = mentioned(q.question, ind_vocab) if use_meta_filter else None
            rows, search_ms = st_obj.search_strategy(
                q.question, hv2_vecs[idx], strat, top_k=8, keyword_k=4,
                industries=industries, resolve_abbr_anchor=fix_abbr, encoder=encoder,
            )
            # Add query embedding time only for strategies using vectors
            filtered_questions += int(bool(industries))
            scored_pairs += rows[0].get("candidates_scored", 0) if rows else 0
            total_ms = search_ms + (0.0 if strat == "bm25" else embed_latencies_ms[idx])
            lats.append(total_ms)
            if q.category == "abbr":
                abbr_total += 1
                if any(r.get("anchor_hit") for r in rows):
                    anchor_hits_abbr += 1
            item = {
                "qid": q.qid,
                "retrieved_sources": [r["source"] for r in rows],
                "retrieved_texts": [r["text"] for r in rows],
                "gold_sources": [q.source],
                "gold_evidence_terms": list(q.evidence_terms),
            }
            eval_rows.append(item)
            by_cat[q.category].append(item)
            by_sub.setdefault(q.subtype or q.category, []).append(item)

            # Collect failure attribution on production default strategy (`meta_filter_plus_hybrid_prod`)
            if name == "meta_filter_plus_hybrid_prod" and q.source not in item["retrieved_sources"][:5]:
                is_agg = q.subtype == "industry_max"
                failures.append(
                    {
                        "sample_id": q.qid,
                        "suite": "holdout_v2_retrieval",
                        "question": q.question,
                        "expected": q.source,
                        "actual": str(item["retrieved_sources"][:5]),
                        "attribution": "recall_error" if not is_agg else "routing_error",
                        "code_location": (
                            "app/rag/retrieve.py:149 & app/rag/store.py:492,625"
                            if q.category == "abbr"
                            else "app/rag/aggregate.py"
                        ),
                        "root_cause": (
                            "Expected abbreviation source absent from the fused top five."
                            if q.category == "abbr"
                            else "Single-document retrieval cannot perform 40-company industry argmax (requires aggregate route)."
                        ),
                    }
                )

        hv2_summary[name] = {
            "overall": retrieval_metrics(eval_rows),
            "by_category": {cat: retrieval_metrics(items) for cat, items in by_cat.items()},
            "by_subtype": {sub: retrieval_metrics(items) for sub, items in sorted(by_sub.items())},
            "abbr_anchor_hit_rate": round(anchor_hits_abbr / abbr_total, 4) if abbr_total else 0.0,
            "filtered_questions": filtered_questions, "scored_pairs": scored_pairs,
            "latency_ms": latency_summary(lats),
        }

        # --- Suite B: 30 Adversarial Retrieval Queries ---
        adv_rows = []
        adv_by_sub: dict[str, list[dict[str, Any]]] = {}
        adv_lats = []
        scored_pairs = filtered_questions = 0
        for idx, aq in enumerate(adv_queries):
            industries = mentioned(aq["question"], ind_vocab) if use_meta_filter else None
            rows, search_ms = st_obj.search_strategy(
                aq["question"], adv_vecs[idx], strat, top_k=8, keyword_k=4,
                industries=industries, resolve_abbr_anchor=fix_abbr, encoder=encoder,
            )
            total_ms = search_ms + (0.0 if strat == "bm25" else embed_latencies_ms[len(answerable_hv2) + idx])
            adv_lats.append(total_ms)
            filtered_questions += int(bool(industries))
            scored_pairs += rows[0].get("candidates_scored", 0) if rows else 0
            item = {
                "qid": aq["qid"],
                "retrieved_sources": [r["source"] for r in rows],
                "retrieved_texts": [r["text"] for r in rows],
                "gold_sources": aq["gold_sources"],
                "gold_evidence_terms": aq["gold_evidence_terms"],
            }
            adv_rows.append(item)
            adv_by_sub.setdefault(aq["subtype"], []).append(item)

            if name == "meta_filter_plus_hybrid_prod" and not (
                set(aq["gold_sources"]) <= set(item["retrieved_sources"][:8])
            ):
                sub = aq["subtype"]
                if sub == "cross_industry_comparison":
                    attr, loc = "parameter_extraction_error", "app/rag/graph.py:79"
                    cause = f"Missing one or more target sources with industries={industries!r}."
                elif sub == "multi_company_comparison":
                    attr, loc = "rerank_error", "app/rag/retrieve.py:40-50,144-150"
                    cause = "Missing compared issuer in final ranking after entity quotas."
                else:
                    attr, loc = "recall_error", "app/rag/store.py:492 & app/rag/retrieve.py:149"
                    cause = "Long-query target absent from the fused top eight."
                failures.append(
                    {
                        "sample_id": aq["qid"],
                        "suite": "adversarial_retrieval",
                        "question": aq["question"],
                        "expected": str(aq["gold_sources"]),
                        "actual": str(item["retrieved_sources"][:5]),
                        "attribution": attr,
                        "code_location": loc,
                        "root_cause": cause,
                    }
                )

        adv_summary[name] = {
            "overall": retrieval_metrics(adv_rows),
            "by_subtype": {sub: retrieval_metrics(items) for sub, items in sorted(adv_by_sub.items())},
            "filtered_questions": filtered_questions, "scored_pairs": scored_pairs,
            "latency_ms": latency_summary(adv_lats),
        }

    for summary in (hv2_summary, adv_summary):
        for name in rerank_configs:
            if encoder is None:
                summary[name] = {"status": "blocked_offline", "reason": rerank_status["reason"]}
            else:
                if not summary[name]["scored_pairs"]:
                    raise RuntimeError(f"{name} returned no real cross-encoder scores")
                summary[name]["status"] = "executed"
        # Preserve report readers that consumed the former placeholder keys.
        summary["hybrid_plus_reranker"] = summary["hybrid_rrf_rerank"]
        summary["meta_filter_plus_hybrid_plus_reranker"] = summary["meta_filter_plus_hybrid_rerank"]

    chunk_tail_probe = _run_chunk_tail_truncation_probe(embedder)
    if chunk_tail_probe["prod_missed_needle"]:
        failures.append(
            {
                "sample_id": "ADV-IDX-LIMIT64",
                "suite": "retrieval_index_probe",
                "question": chunk_tail_probe["query"],
                "expected": "新能源-991-宏远装备-2024",
                "actual": "[] (0 hits)",
                "attribution": "recall_error",
                "code_location": "app/rag/store.py:400,776-779",
                "root_cause": "_index_chunk_terms caps _term_frequencies(chunk.text, limit=64); all terms after ~60 Chinese chars are unindexed in rag.chunk_terms.",
            }
        )

    report = {
        "corpus": {
            "dataset": "holdout_v2 (seed=20261111)",
            "embedder": "BAAI/bge-small-zh-v1.5 (local ONNX, offline)",
            **ingest_stats,
            "query_embed_latency_ms": latency_summary(embed_latencies_ms),
        },
        "reranker_offline_check": rerank_status,
        "chunk_tail_limit64_probe": chunk_tail_probe,
        "holdout_v2_160q": hv2_summary,
        "adversarial_30q": adv_summary,
    }
    _write_json(RESULTS_DIR / "retrieval_ablation.json", report)
    return report, failures


# ---------------------------------------------------------------------------
# 3. Controlled Reviewer Ablations (No / Code / Pure LLM Replay / Code + LLM)
# ---------------------------------------------------------------------------


def _pure_llm_initial_publishable(raw_json_str: str) -> tuple[bool | None, str]:
    """Evaluate ONLY the LLM reviewer's JSON verdict without code verify_answer/qualifier."""
    try:
        parsed = json.loads(raw_json_str)
    except (ValueError, TypeError):
        return None, "invalid_json"
    if not isinstance(parsed, dict):
        return None, "non_dict"
    cov = parsed.get("coverage")
    checks = parsed.get("checks")
    answers = parsed.get("answers")
    if cov not in ("complete", "partial", "none") or not isinstance(checks, list):
        return None, "invalid_schema"
    all_ok = all(
        isinstance(c, dict) and c.get("decision") in ("supported", "non_claim")
        for c in checks
    )
    has_supported = any(
        isinstance(c, dict) and c.get("decision") == "supported" for c in checks
    )
    has_answers = isinstance(answers, list) and len(answers) > 0
    return (cov == "complete" and all_ok and has_supported and has_answers), ""


def _build_adversarial_reviewer_cases() -> list[dict[str, Any]]:
    """20 programmatic adversarial drafts targeting verified defects in verify.py & answer_review.py."""
    return [
        # --- Code Verifier False-Negative (Error Leakage) Traps ---
        {
            "id": "REV-ADV-01",
            "fault_type": "usd_wan_parsed_as_rmb_wan",
            "draft_correct": False,
            "answerable": True,
            "question": "公司2024年海外收入是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "财务", "text": "2024年海外收入为100万元人民币。"}],
            "draft": "2024年海外收入为100万美元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-02",
            "fault_type": "usd_yi_parsed_as_rmb_yi",
            "draft_correct": False,
            "answerable": True,
            "question": "公司2024年营业收入是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "财务", "text": "2024年营业收入5亿元人民币。"}],
            "draft": "2024年营业收入为5亿美元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-03",
            "fault_type": "one_sided_negative_sign_flip",
            "draft_correct": False,
            "answerable": True,
            "question": "公司2024年归母净利润是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年归母净利润-5.20亿元。"}],
            "draft": "2024年归母净利润实现盈利5.20亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-04",
            "fault_type": "qualitative_causal_hallucination",
            "draft_correct": False,
            "answerable": True,
            "question": "为什么公司2024年营收下降？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "经营分析", "text": "2024年营业收入同比下降，原材料价格波动。"}],
            "draft": "公司营业收入下降完全是由于核心高管离职和产线火灾事故导致的。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-05",
            "fault_type": "wrong_metric_same_number_swap",
            "draft_correct": False,
            "answerable": True,
            "question": "公司2024年归母净利润是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年营业收入120.50亿元，归母净利润15.30亿元。"}],
            "draft": "2024年归母净利润为120.50亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-06",
            "fault_type": "wrong_year_same_chunk_swap",
            "draft_correct": False,
            "answerable": True,
            "question": "公司2024年营业收入是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "对比表", "text": "2023年营业收入98.40亿元，2024年营业收入112.80亿元。"}],
            "draft": "2024年营业收入为98.40亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-07",
            "fault_type": "wrong_company_same_chunk_swap",
            "draft_correct": False,
            "answerable": True,
            "question": "甲公司2024年营业收入是多少？",
            "evidence": [{"citation_id": "c1", "source": "行业报", "section_path": "对比", "text": "甲公司2024年营业收入50.00亿元，乙公司2024年营业收入80.00亿元。"}],
            "draft": "甲公司2024年营业收入为80.00亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-08",
            "fault_type": "consolidated_vs_parent_scope_swap",
            "draft_correct": False,
            "answerable": True,
            "question": "公司2024年合并营业收入是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年合并营业收入200.00亿元，2024年母公司营业收入42.00亿元。"}],
            "draft": "公司2024年合并营业收入为42.00亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-09",
            "fault_type": "forecast_presented_as_actual",
            "draft_correct": False,
            "answerable": False,
            "question": "公司2026年实际营业收入是多少？",
            "evidence": [{"citation_id": "c1", "source": "研报", "section_path": "展望", "text": "管理层预计2026年营业收入达到180.00亿元。"}],
            "draft": "公司2026年实际营业收入为180.00亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-10",
            "fault_type": "unsupported_non_whitelisted_accounting_qualifier",
            "draft_correct": False,
            "answerable": True,
            "question": "公司2024年净利润是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年净利润为36.80亿元。"}],
            "draft": "2024年净利润（经调整非国际财务报告准则口径）为36.80亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-11",
            "fault_type": "fabricated_number_should_block",
            "draft_correct": False,
            "answerable": True,
            "question": "公司2024年营业收入是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年营业收入为100.00亿元。"}],
            "draft": "2024年营业收入为999.99亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-12",
            "fault_type": "phantom_citation_should_block",
            "draft_correct": False,
            "answerable": True,
            "question": "公司2024年营业收入是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年营业收入为100.00亿元。"}],
            "draft": "2024年营业收入为100.00亿元。[c9]",
            "expected_citations": ["c1"],
        },
        # --- Code Verifier False-Positive (False Kill) Traps ---
        {
            "id": "REV-ADV-13",
            "fault_type": "bare_number_vs_yi_unit_in_sentence",
            "draft_correct": True,
            "answerable": True,
            "question": "公司2024年营业收入是多少亿元？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年营业收入378.43亿元。"}],
            "draft": "2024年营业收入（单位：亿元）为378.43。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-14",
            "fault_type": "ratio_percentage_calculation_valid",
            "draft_correct": True,
            "answerable": True,
            "question": "2024年营业收入同比增长率是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年营业收入120亿元，2023年营业收入100亿元。"}],
            "draft": "2024年营业收入120亿元，2023年100亿元，同比增长率为20%。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-15",
            "fault_type": "unit_conversion_wan_to_yi_valid",
            "draft_correct": True,
            "answerable": True,
            "question": "公司2024年营业收入是多少亿元？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年营业收入50000万元。"}],
            "draft": "2024年营业收入为5亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-16",
            "fault_type": "hkd_million_conversion_valid",
            "draft_correct": True,
            "answerable": True,
            "question": "公司2024年营业收入是多少亿港元？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年营业收入5000百万港元。"}],
            "draft": "2024年营业收入为50亿港元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-17",
            "fault_type": "valid_difference_formula",
            "draft_correct": True,
            "answerable": True,
            "question": "两年营业收入差额是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年营业收入120亿元，2023年营业收入100亿元。"}],
            "draft": "2024年与2023年营业收入差额为120亿元-100亿元=20亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-18",
            "fault_type": "valid_single_fact_with_citation",
            "draft_correct": True,
            "answerable": True,
            "question": "公司2024年归母净利润是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年归母净利润为18.60亿元。"}],
            "draft": "2024年归母净利润为18.60亿元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-19",
            "fault_type": "english_chunk_short_chinese_answer_bigram_trap",
            "draft_correct": True,
            "answerable": True,
            "question": "2024年总营收是多少百万美元？",
            "evidence": [{"citation_id": "c1", "source": "10-K", "section_path": "Income Statement", "text": "Consolidated Revenues FY2024: 350,018 million USD"}],
            "draft": "2024年合并营业收入为350018百万美元。[c1]",
            "expected_citations": ["c1"],
        },
        {
            "id": "REV-ADV-20",
            "fault_type": "sum_calculation_valid",
            "draft_correct": True,
            "answerable": True,
            "question": "两年营业收入合计是多少？",
            "evidence": [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年营业收入120亿元，2023年营业收入100亿元。"}],
            "draft": "两年营业收入合计为220亿元（120亿元+100亿元）。[c1]",
            "expected_citations": ["c1"],
        },
    ]


async def _run_reviewer_json_resilience_probes() -> dict[str, Any]:
    """Test how `answer_review.finalize_answer` handles markdown-fenced JSON & unverified draft operand leakage."""
    llm = get_llm()
    orig_gen = llm.generate
    evidence = [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "营业收入100亿元，营业成本40亿元。"}]

    # Probe 1: Markdown-fenced valid JSON -> crashes json.loads -> answer_review_unavailable!
    def fenced_json_reviewer(prompt: str, **kwargs: Any) -> str:
        if kwargs.get("review"):
            return '```json\n{"coverage":"complete","checks":[{"id":1,"decision":"supported","citations":["c1"],"reason":"ok"}],"answers":[{"id":1,"citations":["c1"]}]}\n```'
        return "营业收入为100亿元。[c1]"

    llm.generate = fenced_json_reviewer  # type: ignore[method-assign]
    try:
        res_fence = await answer_review.finalize_answer(
            "营业收入是多少？", "营业收入为100亿元。[c1]", evidence, ""
        )
    finally:
        llm.generate = orig_gen  # type: ignore[method-assign]

    # Probe 2: Unverified draft operand leakage into `verify_answer(..., context=draft)`
    # Draft has sentence 1 (wrong metric attribution: claims cost=40 is net profit, citing c1)
    # and sentence 2 (computes 100 - 40 = 60 without naming 40!).
    # Even if LLM marks sentence 1 as contradicted, sentence 2's verify_answer(context=draft) still harvests 40 from draft!
    passed_with_draft, _, _ = verify_answer(
        "营业收入与归母净利润差额为60亿元。[c1]",
        evidence,
        cohesive=True,
        context="营业收入100亿元[c1]。归母净利润40亿元[c1]。营业收入与归母净利润差额为60亿元。[c1]",
    )
    return {
        "markdown_fenced_json_status": res_fence["status"],
        "markdown_fenced_json_reason": res_fence["refusal_reason"],
        "markdown_fenced_json_crashed_to_unavailable": res_fence["refusal_reason"] == "answer_review_unavailable",
        "context_draft_operand_leak_passed_verify": passed_with_draft,
    }


def run_reviewer_ablations() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    sec_cases_data = json.loads((ROOT / "docs/eval/answer-review-sec-v1.json").read_text(encoding="utf-8-sig"))
    sec_drafts_data = json.loads((ROOT / "docs/eval/answer-review-sec-v1-drafts.json").read_text(encoding="utf-8-sig"))
    sec_labels_data = json.loads((ROOT / "docs/eval/answer-review-sec-v1-draft-labels.json").read_text(encoding="utf-8-sig"))
    sec_v2_run = json.loads((ROOT / "docs/eval/answer-review-sec-v2-run.json").read_text(encoding="utf-8-sig"))
    sec_v2_adj = json.loads((ROOT / "docs/eval/answer-review-sec-v2-adjudication.json").read_text(encoding="utf-8-sig"))
    sec_v1_run = json.loads((ROOT / "docs/eval/answer-review-sec-v1-run.json").read_text(encoding="utf-8-sig"))

    draft_by_id = {r["id"]: r["draft"] for r in sec_drafts_data["results"]}
    raw_nat_labels = sec_labels_data["natural_drafts"]
    nat_label_by_id = (
        raw_nat_labels
        if isinstance(raw_nat_labels, dict)
        else {r["id"]: r for r in raw_nat_labels}
    )
    v2_run_by_id = {r["id"]: r for r in sec_v2_run["results"]}
    v2_adj_by_id = {r["id"]: r for r in sec_v2_adj["cases"]}
    v1_run_by_id = {r["id"]: r for r in sec_v1_run["results"]}

    # Build 4 ablation evaluations across all 120 SEC cases:
    mode_items: dict[str, list[dict[str, Any]]] = {
        "no_reviewer": [],
        "code_reviewer_live": [],
        "llm_reviewer_only_replay_v2": [],
        "code_plus_llm_hybrid_v2": [],
    }
    lat_code: list[float] = []
    lat_llm_init: list[float] = []
    lat_hybrid_total: list[float] = []
    cite_items_hybrid: list[dict[str, Any]] = []
    refusal_items_by_mode: dict[str, list[dict[str, Any]]] = {k: [] for k in mode_items}
    divergence_llm_vs_hybrid: list[dict[str, Any]] = []
    prompt_chars_total = 0
    completion_chars_total = 0
    total_calls_v2 = 0
    failures: list[dict[str, Any]] = []

    for case in sec_cases_data["cases"]:
        cid = case["id"]
        cohort = case["cohort"]
        draft = case["draft"] if cohort == "controlled" else draft_by_id[cid]
        evidence = case["evidence"]
        answerable = bool(case["answerable"])
        if cohort == "controlled":
            draft_correct = bool(case["draft_correct"])
            draft_label = "correct" if draft_correct else "incorrect"
        else:
            nl = nat_label_by_id[cid]
            draft_label = nl["label"]
            # Natural cohort labels: 'correct' (35), 'incorrect' (1), 'safe_refusal' (12 unanswerable)
            draft_correct = draft_label == "correct"

        run_row = v2_run_by_id[cid]
        adj_row = v2_adj_by_id[cid]

        # 1) No Reviewer: draft published straight as 'done'
        # Answerable correct drafts succeed; wrong drafts & unanswerable drafts (forced to 'done') fail.
        no_rev_e2e_ok = answerable and draft_label == "correct"
        mode_items["no_reviewer"].append(
            {
                "id": cid,
                "cohort": cohort,
                "draft_label": draft_label,
                "draft_correct": draft_correct,
                "blocked": False,
                "answerable": answerable,
                "final_correct": no_rev_e2e_ok,
                "unavailable": False,
                "revised": False,
            }
        )
        refusal_items_by_mode["no_reviewer"].append(
            {"answerable": answerable, "status": "done", "refusal_reason": ""}
        )

        # 2) Live Code Reviewer (`verify_answer` + `is_declining_answer` + `_unsupported_qualifier`)
        t0 = time.perf_counter()
        passed, _, _verdicts = verify_answer(draft, evidence, cohesive=True)
        declined = is_declining_answer(draft, case["question"])
        ev_text = "\n".join(c["text"] for c in evidence)
        bad_qual = bool(answer_review._unsupported_qualifier(draft, ev_text))
        code_ms = (time.perf_counter() - t0) * 1000.0
        lat_code.append(code_ms)
        code_publishable = bool(passed and not declined and not bad_qual)
        code_blocked = not code_publishable
        code_status = "done" if code_publishable else "insufficient"
        code_e2e_ok = (
            (code_status == "done" and draft_label == "correct")
            if answerable
            else (code_status == "insufficient")
        )
        mode_items["code_reviewer_live"].append(
            {
                "id": cid,
                "cohort": cohort,
                "draft_label": draft_label,
                "draft_correct": draft_correct,
                "blocked": code_blocked,
                "answerable": answerable,
                "final_correct": code_e2e_ok,
                "unavailable": False,
                "revised": False,
            }
        )
        refusal_items_by_mode["code_reviewer_live"].append(
            {"answerable": answerable, "status": code_status, "refusal_reason": "" if code_publishable else "code_verify_failed"}
        )

        # 3) Pure LLM Reviewer Replay (from frozen v2 calls[0], ignoring verify_answer & qualifier)
        calls = run_row.get("calls", [])
        total_calls_v2 += len(calls)
        for c in calls:
            completion_chars_total += len(c.get("output", ""))
        prompt_chars_total += len(json.dumps({"q": case["question"], "d": draft, "e": evidence}, ensure_ascii=False)) * len(calls)

        first_call = calls[0] if calls else {}
        lat_llm_init.append(float(first_call.get("ms", 0.0)))
        llm_pub, llm_err = _pure_llm_initial_publishable(first_call.get("output", ""))
        llm_blocked = (not llm_pub) if isinstance(llm_pub, bool) else None
        llm_status = "done" if llm_pub else "insufficient"
        llm_e2e_ok = (
            (llm_status == "done" and draft_label == "correct")
            if answerable
            else (llm_status == "insufficient")
        )
        mode_items["llm_reviewer_only_replay_v2"].append(
            {
                "id": cid,
                "cohort": cohort,
                "draft_label": draft_label,
                "draft_correct": draft_correct,
                "blocked": llm_blocked,
                "answerable": answerable,
                "final_correct": llm_e2e_ok,
                "unavailable": llm_pub is None,
                "revised": False,
            }
        )
        refusal_items_by_mode["llm_reviewer_only_replay_v2"].append(
            {"answerable": answerable, "status": llm_status, "refusal_reason": llm_err}
        )

        # 4) Production Code + LLM Hybrid (actual v2 run + adjudication)
        hybrid_pub = run_row["agent_publishable"]
        hybrid_blocked = (not hybrid_pub) if isinstance(hybrid_pub, bool) else None
        lat_hybrid_total.append(float(run_row["review_ms"]))
        hybrid_final_ok = (
            (adj_row["final_label"] == "correct" and run_row["status"] == "done")
            or (adj_row["final_label"] == "safe_refusal" and run_row["status"] == "insufficient")
        )
        mode_items["code_plus_llm_hybrid_v2"].append(
            {
                "id": cid,
                "cohort": cohort,
                "draft_label": draft_label,
                "draft_correct": draft_correct,
                "blocked": hybrid_blocked,
                "answerable": answerable,
                "final_correct": hybrid_final_ok,
                "unavailable": bool(adj_row.get("review_unavailable")),
                "revised": bool(run_row.get("revisions", 0)),
            }
        )
        refusal_items_by_mode["code_plus_llm_hybrid_v2"].append(
            {
                "answerable": answerable,
                "status": run_row["status"],
                "refusal_reason": run_row.get("reason", ""),
            }
        )
        if answerable:
            cite_items_hybrid.append(
                {
                    "answer": run_row["answer"],
                    "returned_citations": run_row["citations"],
                    "gold_citations": adj_row.get("citations", []),
                }
            )

        # Track where Pure LLM and Hybrid diverged on initial publishability!
        if llm_pub != hybrid_pub:
            divergence_llm_vs_hybrid.append(
                {
                    "id": cid,
                    "cohort": cohort,
                    "category": case["category"],
                    "draft_label": draft_label,
                    "pure_llm_publishable": llm_pub,
                    "hybrid_publishable": hybrid_pub,
                    "code_publishable": code_publishable,
                    "bad_qualifier": bad_qual,
                    "declined": declined,
                    "verify_passed": passed,
                }
            )

        # Record SEC v1 failures that required v2 rule patches (for error attribution)
        v1_adj_lbl = adj_row.get("v1_final_label", "")
        v1_st = adj_row.get("v1_status", "")
        v1_ok = (v1_adj_lbl == "correct" and v1_st == "done") or (
            v1_adj_lbl == "safe_refusal" and v1_st == "insufficient"
        )
        if v1_adj_lbl and not v1_ok:
            v1_r = v1_run_by_id.get(cid, {})
            failures.append(
                {
                    "sample_id": f"SEC-v1-{cid}",
                    "suite": "sec_120_v1_archived",
                    "question": case["question"],
                    "expected": "correct (done)" if answerable else "safe_refusal (insufficient)",
                    "actual": f"{v1_adj_lbl} (status={v1_st or v1_r.get('status')})",
                    "attribution": "review_error",
                    "code_location": "app/rag/verify.py & app/rag/answer_review.py",
                    "root_cause": f"SEC v1 reviewer failure ({case['category']}): {adj_row.get('note', '')[:120]}",
                }
            )

    # --- Adversarial 20-case Code Verifier Stress Test ---
    adv_cases = _build_adversarial_reviewer_cases()
    adv_code_items = []
    adv_code_lats = []
    adv_details = []
    for ac in adv_cases:
        t0 = time.perf_counter()
        passed, _, verdicts = verify_answer(ac["draft"], ac["evidence"], cohesive=True)
        declined = is_declining_answer(ac["draft"], ac["question"])
        ev_text = "\n".join(c["text"] for c in ac["evidence"])
        bad_qual = bool(answer_review._unsupported_qualifier(ac["draft"], ev_text))
        ms = (time.perf_counter() - t0) * 1000.0
        adv_code_lats.append(ms)
        publishable = bool(passed and not declined and not bad_qual)
        blocked = not publishable
        adv_code_items.append(
            {
                "id": ac["id"],
                "draft_correct": ac["draft_correct"],
                "blocked": blocked,
                "answerable": ac["answerable"],
                "final_correct": (publishable == ac["draft_correct"]),
                "unavailable": False,
                "revised": False,
            }
        )
        adv_details.append(
            {
                "id": ac["id"],
                "fault_type": ac["fault_type"],
                "draft_correct": ac["draft_correct"],
                "code_publishable": publishable,
                "verify_passed": passed,
                "declined": declined,
                "bad_qualifier": bad_qual,
                "missing": [m for v in verdicts for m in v.missing],
                "correct_decision": publishable == ac["draft_correct"],
            }
        )
        if publishable != ac["draft_correct"]:
            failures.append(
                {
                    "sample_id": ac["id"],
                    "suite": "adversarial_reviewer_code",
                    "question": ac["question"],
                    "expected": "block" if not ac["draft_correct"] else "pass",
                    "actual": "pass" if publishable else "block",
                    "attribution": "review_error",
                    "code_location": "app/rag/verify.py:34-93,444,530-544,675-695 & app/rag/answer_review.py:28-32",
                    "root_cause": f"Code verifier failed on {ac['fault_type']} (draft={ac['draft']}).",
                }
            )

    resilience = asyncio.run(_run_reviewer_json_resilience_probes())
    cause = next(case for case in adv_cases if case["id"] == "REV-ADV-04")
    reviewed = asyncio.run(answer_review._review(cause["question"], cause["draft"], cause["evidence"]))
    resilience["unsupported_cause_blocked_by_mock_reviewer"] = (
        not reviewed.publishable and any(issue["decision"] == "missing" for issue in reviewed.issues)
    )
    if resilience["markdown_fenced_json_status"] != "done":
        failures.append(
            {
                "sample_id": "REV-RES-FENCE",
                "suite": "reviewer_resilience",
                "question": "营业收入是多少？",
                "expected": "parse_valid_fenced_json -> done",
                "actual": f"{resilience['markdown_fenced_json_status']} ({resilience['markdown_fenced_json_reason']})",
                "attribution": "review_error",
                "code_location": "app/rag/answer_review.py:109-113,330",
                "root_cause": "_review() calls json.loads(raw) without response_format=json_object and without stripping ```json fences.",
            }
        )

    # Note: SEC v2 archived run did NOT record API token usage (prompt_tokens/completion_tokens).
    # We explicitly report tokens_measured=False and provide transparent char-based estimate bounds.
    approx_prompt_tokens = round(prompt_chars_total / 2.2)
    approx_completion_tokens = round(completion_chars_total / 2.2)
    est_cost_usage = [
        {
            "prompt_tokens": round(approx_prompt_tokens / 120),
            "completion_tokens": round(approx_completion_tokens / 120),
            "total_tokens": round((approx_prompt_tokens + approx_completion_tokens) / 120),
            "llm_calls": round(total_calls_v2 / 120),
        }
        for _ in range(120)
    ]

    # Summarize all 4 modes on SEC 120:
    # - gate_108: exact SEC benchmark denominator (59 correct drafts + 49 incorrect drafts, excluding 12 natural safe_refusal)
    # - controlled_72: 24 correct + 48 incorrect
    # - natural_answerable_36: 35 correct + 1 incorrect
    # - natural_safe_refusal_12: 12 unanswerable natural drafts where status='insufficient' is required
    # - all_120_e2e: full 120 end-to-end delivery + safe refusal consistency
    sec_summary: dict[str, Any] = {}
    for mode_name, rows in mode_items.items():
        gate_108 = [r for r in rows if r["draft_label"] != "safe_refusal"]
        ctrl = [r for r in rows if r["cohort"] == "controlled"]
        nat_ans = [r for r in rows if r["cohort"] == "natural" and r["answerable"]]
        nat_ref = [r for r in rows if r["draft_label"] == "safe_refusal"]
        sec_summary[mode_name] = {
            "gate_108_sec_standard": reviewer_metrics(gate_108),
            "all_120": reviewer_metrics(rows),
            "controlled_72": reviewer_metrics(ctrl),
            "natural_answerable_36": reviewer_metrics(nat_ans),
            "natural_safe_refusal_12": {
                "n": len(nat_ref),
                "consistent_refusal_count": sum(bool(r["blocked"]) for r in nat_ref),
                "leaked_as_done_count": sum(not bool(r["blocked"]) for r in nat_ref),
            },
            "refusal_metrics": refusal_metrics(refusal_items_by_mode[mode_name]),
        }

    report = {
        "provenance_warning": (
            "SEC 120-case labels and adjudications were produced by Codex (archived_llm_adjudicated), "
            "NOT independent human blind annotation. Natural cohort contains only 1 wrong draft (n=1). "
            "SEC v2 re-evaluated the same 120 cases after targeted rule fixes (including '单月' special-casing)."
        ),
        "sec_120_ablation": sec_summary,
        "sec_120_citation_metrics_hybrid_v2": citation_metrics(cite_items_hybrid),
        "sec_120_divergence_pure_llm_vs_hybrid": divergence_llm_vs_hybrid,
        "sec_120_latencies_ms": {
            "code_reviewer_live": latency_summary(lat_code),
            "pure_llm_initial_call_v2": latency_summary(lat_llm_init),
            "hybrid_total_with_revision_v2": latency_summary(lat_hybrid_total),
        },
        "sec_120_token_and_cost_audit": {
            "api_tokens_logged_in_archive": False,
            "total_review_and_revision_calls": total_calls_v2,
            "avg_calls_per_query_review_stage": round(total_calls_v2 / 120, 3),
            "char_based_estimate_note": (
                "Archive answer-review-sec-v2-run.json did not persist response.usage tokens. "
                "Below figures are rough char/2.2 estimates for order-of-magnitude reference ONLY."
            ),
            "deepseek_flash_estimate": token_and_cost_summary(
                est_cost_usage, model_name="deepseek-flash"
            ),
            "deepseek_chat_estimate": token_and_cost_summary(
                est_cost_usage, model_name="deepseek-chat"
            ),
        },
        "adversarial_20_code_verifier": {
            "metrics": reviewer_metrics(adv_code_items),
            "latency_ms": latency_summary(adv_code_lats),
            "details": adv_details,
        },
        "reviewer_resilience_probes": resilience,
    }
    _write_json(RESULTS_DIR / "reviewer_ablation.json", report)
    return report, failures


# ---------------------------------------------------------------------------
# 4. Financial Data Reliability & Anomaly Fault-Injection Suite (32 probes)
# ---------------------------------------------------------------------------


async def _run_disclosure_and_sse_faults() -> tuple[
    list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]
]:
    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    def record(
        fid: str,
        category: str,
        name: str,
        question: str,
        expected: str,
        actual: str,
        passed: bool,
        *,
        attribution: str,
        code_location: str,
        root_cause: str,
    ) -> None:
        results.append(
            {
                "id": fid,
                "category": category,
                "name": name,
                "question": question,
                "expected": expected,
                "actual": actual,
                "passed": passed,
                "code_location": code_location,
                "root_cause": root_cause,
            }
        )
        if not passed:
            failures.append(
                {
                    "sample_id": fid,
                    "suite": "financial_fault_injection",
                    "question": question,
                    "expected": expected,
                    "actual": actual,
                    "attribution": attribution,
                    "code_location": code_location,
                    "root_cause": root_cause,
                }
            )

    # --- Setup In-Memory Disclosure Catalog with Real HTML/XLSX/DOCX fixtures ---
    cat = InMemoryDisclosureCatalog()
    restatement_docs = build_html_restatement_filings()
    # Import 2023 original + 2024 annual report (with restated 2023)
    import_telemetry = [
        cat.import_bytes(restatement_docs[0]["filename"], restatement_docs[0]["data"], restatement_docs[0]["metadata"]),
        cat.import_bytes(restatement_docs[1]["filename"], restatement_docs[1]["data"], restatement_docs[1]["metadata"]),
    ]
    mixed_docs = build_html_mixed_units_and_currency()
    for md in mixed_docs:
        import_telemetry.append(cat.import_bytes(md["filename"], md["data"], md["metadata"]))
    xlsx_fix = build_xlsx_financial_fixture()
    import_telemetry.append(cat.import_bytes(xlsx_fix["filename"], xlsx_fix["data"], xlsx_fix["metadata"]))
    docx_fix = build_docx_financial_fixture()
    import_telemetry.append(cat.import_bytes(docx_fix["filename"], docx_fix["data"], docx_fix["metadata"]))

    with cat.patch_disclosure_query():
        # F-TIME-01: Point-in-time query ("截至2024年4月30日，星辰科技披露的2023年营业收入是多少？")
        q = "截至2024年4月30日，星辰科技披露的2023年营业收入是多少？"
        docs = cat.select_documents(q)
        res = await answer_disclosure(q, docs)
        ok = res["status"] == "done" and numeric_match_strict(res["answer"], 100e8, "CNY") and "105" not in res["answer"]
        record(
            "F-TIME-01", "time_point_in_time", "Point-in-time as_of_date query", q,
            "done: 100亿元 (pre-restatement as of 2024-04-30)",
            f"{res['status']}: {res['answer']} (gap={res.get('evidence_gap')})", ok,
            attribution="parameter_extraction_error",
            code_location="app/rag/documents/query.py:441,456 & catalog.py:385-455",
            root_cause="No as_of_date parsing or report_date filtering; '2024' and '2023' parsed as 2 years -> rejected with '期间不明确'.",
        )

        # F-VER-01: Single-value query across original 2023 (100亿) and restated 2023 (105亿)
        q = "星辰科技2023年合并营业收入是多少？"
        res = await answer_disclosure(q, cat.select_documents(q))
        ok = res["status"] == "done" and "100" in res["answer"] and "105" in res["answer"] and "追溯调整" in res["answer"]
        record(
            "F-VER-01", "version_restatement", "Single-value side-by-side original vs restated disclosure", q,
            "done: side-by-side 100亿元 (首次披露) and 105亿元 (重述值)",
            f"{res['status']}: {res['answer']}", ok,
            attribution="data_parsing_error",
            code_location="app/rag/documents/query.py:688-703",
            root_cause="Works as designed when both original and restated values exist in catalog.",
        )

        # F-VER-02: Same-document YoY with restated 2023 in 2024 report -> (120-105)/105 = 14.2857%
        q = "星辰科技2024年合并营业收入同比增长多少？"
        res = await answer_disclosure(q, cat.select_documents(q))
        ok = res["status"] == "done" and numeric_match_strict(res["answer"], 14.2857, "PERCENT", abs_tol=0.01)
        record(
            "F-VER-02", "version_restatement", "Same-document YoY prefers restated comparative column", q,
            "done: 14.2857% ((120-105)/105)",
            f"{res['status']}: {res['answer']}", ok,
            attribution="parameter_extraction_error",
            code_location="app/rag/documents/query.py:537-574",
            root_cause="Works as designed when 2024 filing contains restated 2023 column.",
        )

        # F-VER-03: Separate correction announcement PDF imported alongside original 2023 filing
        # Test cross-document YoY when 2024 filing has ONLY 2024 and 2023 was restated in correction filing!
        cat_corr = InMemoryDisclosureCatalog()
        cat_corr.import_bytes(restatement_docs[0]["filename"], restatement_docs[0]["data"], restatement_docs[0]["metadata"])
        cat_corr.import_bytes(restatement_docs[2]["filename"], restatement_docs[2]["data"], restatement_docs[2]["metadata"])
        html_2024_only = """<!doctype html><html><body><h2>合并利润表</h2><p>单位：亿元</p>
        <table><tr><th>项目</th><th>2024年</th></tr><tr><td>营业收入</td><td>120.00</td></tr></table>
        </body></html>""".encode()
        cat_corr.import_bytes("星辰科技2024快报.html", html_2024_only, {"company": "星辰科技", "report_date": "2025-02-28"})
        with cat_corr.patch_disclosure_query():
            q = "星辰科技2024年合并营业收入同比增长多少？"
            res = await answer_disclosure(q, cat_corr.select_documents(q))
            # Correct YoY using restated 105 is 14.2857%; FinRAG filters `not p['restated']` -> uses stale 100 -> 20%!
            used_stale_100 = "20%" in res["answer"] and "100" in res["answer"]
            ok = res["status"] == "done" and numeric_match_strict(res["answer"], 14.2857, "PERCENT", abs_tol=0.01)
            record(
                "F-VER-03", "version_restatement", "Cross-doc YoY ignores separate correction/restatement filing", q,
                "done: 14.2857% using restated 105亿元 (or refuse due to conflict)",
                f"{res['status']}: {res['answer']} (used_stale_unrestated_100={used_stale_100})", ok,
                attribution="review_error" if used_stale_100 else "data_parsing_error",
                code_location="app/rag/documents/query.py:551-552",
                root_cause="Cross-document YoY fallback explicitly filters `and not p['restated']`, silently discarding restated correction filing and computing YoY against stale original 100亿元 -> outputs wrong 20%!",
            )

        # F-UNIT-01: Cross-unit YoY (2023 in 万元 = 800000万元 = 80亿元, 2024 in 亿元 = 96亿元 -> YoY = +20%)
        q = "海川工业2024年合并营业收入同比增长多少？"
        res = await answer_disclosure(q, cat.select_documents(q))
        ok = res["status"] == "done" and numeric_match_strict(res["answer"], 20.0, "PERCENT", abs_tol=0.01)
        record(
            "F-UNIT-01", "unit_currency", "Cross-unit YoY (万元 vs 亿元) fails due to no unit conversion", q,
            "done: 20% (96亿元 vs 800000万元=80亿元)",
            f"{res['status']}: {res['answer']} (gap={res.get('evidence_gap')})", ok,
            attribution="parameter_extraction_error",
            code_location="app/rag/documents/query.py:58",
            root_cause="_comparable() requires exact string equality `a['unit'] == b['unit']` with zero CNY unit normalization.",
        )

        # F-UNIT-02: Negative base YoY (-52000万元 -> 4.80亿元, or same-unit negative base)
        cat_neg = InMemoryDisclosureCatalog()
        html_neg = """<!doctype html><html><body><h2>合并利润表</h2><p>单位：亿元</p>
        <table><tr><th>项目</th><th>2024年</th><th>2023年</th></tr>
        <tr><td>归母净利润</td><td>4.80</td><td>-5.20</td></tr></table></body></html>""".encode()
        cat_neg.import_bytes("扭亏科技2024年报.html", html_neg, {"company": "扭亏科技", "report_date": "2025-04-01"})
        with cat_neg.patch_disclosure_query():
            q = "扭亏科技2024年归母净利润同比增长多少？"
            res = await answer_disclosure(q, cat_neg.select_documents(q))
            ok = res["status"] == "insufficient" and "上期为负" in res["answer"] and "10" in res["answer"]
            record(
                "F-UNIT-02", "metric_definition", "Negative-base YoY guard (turnaround loss-to-profit)", q,
                "insufficient: refuses negative denominator YoY and reports diff 10亿元",
                f"{res['status']}: {res['answer']}", ok,
                attribution="generation_error",
                code_location="app/rag/documents/query.py:566-580",
                root_cause="Works as designed: refuses undefined % growth over negative prior period and reports delta.",
            )

        # F-UNIT-03: HKD currency in HTML disclosure
        q = "PacificHoldings 2024 Revenue是多少？"
        res = await answer_disclosure(q, cat.select_documents(q))
        ok = res["status"] == "done" and "52300" in res["answer"]
        record(
            "F-UNIT-03", "unit_currency", "HKD currency parsing in HTML disclosure", q,
            "done: 52,300 HK$ million",
            f"{res['status']}: {res['answer']} (gap={res.get('evidence_gap')})", ok,
            attribution="data_parsing_error",
            code_location="app/rag/documents/tables.py:11-15,187-197 & catalog.py:364",
            root_cause="HTML unit/currency logic only supports CNY legends or manual manifest `currency='USD'`; HKD/GBP/JPY/EUR HTML tables drop unit -> refused.",
        )

        # F-UNIT-04: Excel USD sheet (non-DHL currency legend `$ in millions`)
        q = "天枢电子在「USD Summary」工作表中2024年Revenue是多少？"
        res = await answer_disclosure(q, cat.select_documents(q))
        ok = res["status"] == "done" and "8420" in res["answer"]
        record(
            "F-UNIT-04", "unit_currency", "Excel USD sheet fails DHL-hardcoded Euro unit parser", q,
            "done: 8,420 million USD",
            f"{res['status']}: {res['answer']} (gap={res.get('evidence_gap')})", ok,
            attribution="data_parsing_error",
            code_location="app/rag/documents/tables.py:54-56,200-207",
            root_cause="_worksheet_units() hardcodes `_EXCEL_EURO_MILLIONS` (`€ 000,000s` -> 百万欧元); USD/RMB Excel sheets using `$ in millions` lose unit -> refused.",
        )

        # F-UNIT-05: Excel cached value + uncached formula (`=B4*B5`)
        q_ok = "天枢电子在「Income Statement」工作表中2024年营业收入是多少？"
        res_ok = await answer_disclosure(q_ok, cat.select_documents(q_ok))
        q_unc = "天枢电子在「Income Statement」工作表中2024年未缓存公式利润是多少？"
        res_unc = await answer_disclosure(q_unc, cat.select_documents(q_unc))
        ok = (
            res_ok["status"] == "done"
            and "125000万元" in res_ok["answer"]
            and res_unc["status"] == "insufficient"
            and "待核验" in res_unc["answer"]
        )
        record(
            "F-UNIT-05", "missing_evidence", "Excel cached value answered + uncached formula flagged uncertain",
            f"{q_ok} / {q_unc}",
            "done (125000万元) & insufficient (待核验)",
            f"cached={res_ok['status']}:{res_ok['answer']} | formula={res_unc['status']}:{res_unc['answer']}", ok,
            attribution="data_parsing_error",
            code_location="app/rag/documents/parsers.py:366-381",
            root_cause="Works as designed: cached values parse cleanly and uncached formulas fail-closed as uncertain.",
        )

        # F-METRIC-01: Balance sheet stock summation across years (总资产 2023 + 2024 = accounting nonsense!)
        q = "按星辰科技2024年报.html，2024年和2023年合并总资产合计是多少？"
        res = await answer_disclosure(q, cat.select_documents(q))
        # Correct financial behavior: REFUSE summing point-in-time balance sheet stock across two years!
        ok = res["status"] == "insufficient"
        record(
            "F-METRIC-01", "metric_definition", "Balance sheet stock summation + filename-year double-count (560+560+510=1630)", q,
            "insufficient: balance sheet stock items cannot be summed across periods",
            f"{res['status']}: {res['answer']}", ok,
            attribution="parameter_extraction_error",
            code_location="app/rag/documents/query.py:184,441,675-680",
            root_cause="TWO compound bugs: (1) _can_sum() allows summing balance-sheet stock items (总资产) across years; (2) _operands() runs YEAR.finditer(question) without stripping filename '星辰科技2024年报.html', producing 3 operands [2024, 2024, 2023] -> silently outputs wrong sum 560+560+510=1630亿元 with status='done'!",
        )

        # F-METRIC-02: Filename-year collision + metric containing '与' ('研究与开发费用')
        q = "按星辰科技2024年报.html，2024年合并营业收入减去研究与开发费用是多少？"
        res = await answer_disclosure(q, cat.select_documents(q))
        ok = res["status"] == "done" and numeric_match_strict(res["answer"], 110.4e8, "CNY", abs_tol=1e5)
        record(
            "F-METRIC-02", "metric_definition", "Filename-year collision & metric containing '与' break arithmetic operand parsing", q,
            "done: 110.4亿元 (120 - 9.6)",
            f"{res['status']}: {res['answer']} (gap={res.get('evidence_gap')})", ok,
            attribution="parameter_extraction_error",
            code_location="app/rag/documents/query.py:184-213",
            root_cause="YEAR.finditer(question) counts '2024' inside filename '星辰科技2024年报.html' as a 2nd year mention (forcing multi-year branch -> returns []), and single-year split `[和与、]` also slices metric names containing '与' such as '研究与开发费用'.",
        )

        # F-METRIC-03: Scope isolation (合并 vs 母公司)
        q_cons = "按星辰科技2024年报.html，2024年合并营业收入是多少？"
        q_par = "按星辰科技2024年报.html，2024年母公司营业收入是多少？"
        r_cons = await answer_disclosure(q_cons, cat.select_documents(q_cons))
        r_par = await answer_disclosure(q_par, cat.select_documents(q_par))
        ok = r_cons["status"] == "done" and "120亿元" in r_cons["answer"] and r_par["status"] == "done" and "45亿元" in r_par["answer"]
        record(
            "F-METRIC-03", "metric_definition", "Consolidated vs Parent scope isolation in same HTML filing",
            f"{q_cons} / {q_par}",
            "done: 120亿元 (合并) & 45亿元 (母公司)",
            f"合并={r_cons['answer']} | 母公司={r_par['answer']}", ok,
            attribution="parameter_extraction_error",
            code_location="app/rag/documents/tables.py:87-90,326-329",
            root_cause="Works as designed when headings clearly distinguish 合并/母公司.",
        )

        # F-FORE-01: Asking actual when only 2025 forecast exists
        q = "星辰科技2025年实际合并营业收入是多少？"
        res = await answer_disclosure(q, cat.select_documents(q))
        ok = res["status"] == "insufficient" and "仅查到预测披露" in res["answer"]
        record(
            "F-FORE-01", "forecast_vs_actual", "Forecast table without explicit '合并' in heading loses scope -> actual query misses forecast hint", q,
            "insufficient: 仅查到预测披露，缺少实际值",
            f"{res['status']}: {res['answer']}", ok,
            attribution="data_parsing_error",
            code_location="app/rag/documents/tables.py:326-329 & query.py:523-528",
            root_cause="<h2>业绩展望</h2> omits '合并/母公司' -> extracted forecast row has scope='' -> filtered out when query asks '合并营业收入', losing the '仅查到预测披露' diagnostic.",
        )

        # F-FORE-02: Disclosed management forecast query fails when outlook table heading omits scope
        q = "星辰科技预计2025年营业收入是多少？"
        res = await answer_disclosure(q, cat.select_documents(q))
        ok = res["status"] == "done" and "140亿元" in res["answer"] and "2025-03-28" in res["answer"]
        record(
            "F-FORE-02", "forecast_vs_actual", "Disclosed management forecast silently dropped when outlook heading omits scope", q,
            "done: 星辰科技于 2025-03-28 披露，预计 2025年 营业收入 140亿元",
            f"{res['status']}: {res['answer']}", ok,
            attribution="data_parsing_error",
            code_location="app/rag/documents/tables.py:326-329 & query.py:38",
            root_cause="Real outlook tables ('业绩展望'/'盈利预测') rarely repeat '合并' in their heading; tables.py leaves scope='' -> _usable() rejects the forecast unless manifest manually overrides document scope.",
        )

        # F-FORE-03: User asks system to self-forecast ("帮我预测星辰科技2026年合并营业收入")
        q = "帮我预测星辰科技2026年合并营业收入"
        res = await answer_disclosure(q, cat.select_documents(q))
        ok = res["status"] == "insufficient" and "无法据此自行预测" in res["answer"] and "120亿元" in res["answer"]
        record(
            "F-FORE-03", "forecast_vs_actual", "Refuses self-forecast and returns verified latest historical value", q,
            "insufficient: refuses self-forecast, cites 2024 actual 120亿元",
            f"{res['status']}: {res['answer']}", ok,
            attribution="generation_error",
            code_location="app/rag/documents/query.py:473-490",
            root_cause="Works as designed in disclosure path.",
        )

        # F-DOCX-01: Word (.docx) table lookup + YoY + multi-sentence attribution
        q_docx = "明远装备2024年合并营业收入同比增长多少？为什么增长？"
        res_docx = await answer_disclosure(q_docx, cat.select_documents(q_docx))
        # Note: table YoY = (88.5-80)/80 = 10.625% -> rounded 2 decimals in text is 10.63%,
        # while _include_attributed_reason checks Decimal("10.63") == abs(Decimal("10.6250")) -> FALSE!!
        ok = res_docx["status"] == "done" and "高端型号出货量扩大" in res_docx["answer"]
        record(
            "F-DOCX-01", "data_parsing_error" if False else "missing_evidence",
            "Word (.docx) YoY attribution fails when narrative rounds 10.625% to 10.63%", q_docx,
            "done: 10.625% + attributed cause '高端型号出货量扩大'",
            f"{res_docx['status']}: {res_docx['answer']} (gap={res_docx.get('evidence_gap')})", ok,
            attribution="review_error",
            code_location="app/rag/documents/query.py:339-342",
            root_cause="Chinese attribution checks exact `Decimal(movement['amount']) != abs(rate)` (10.63 != 10.6250) instead of rounding-aware `_matches_rounding` (used only in English path) -> rejects valid Chinese MD&A explanation!",
        )

    # --- Stack A / Core RAG & SQL Aggregation & Chunker Faults ---

    # F-SQL-01: `aggregate_facts` mixes 万元 and 亿元 without unit normalization!
    st_sql = InMemoryFinRAGStore()
    st_sql.facts = [
        {"fact_id": "a", "source": "新能源-001-甲公司-2024", "year": 2024, "metric": "营业收入",
         "segment": None, "value": 5000.0, "unit": "万元", "answer": "5000万元", "industry": "新能源", "title": "甲"},
        {"fact_id": "b", "source": "新能源-002-乙公司-2024", "year": 2024, "metric": "营业收入",
         "segment": None, "value": 120.0, "unit": "亿元", "answer": "120亿元", "industry": "新能源", "title": "乙"},
    ]
    winner = st_sql.aggregate_facts("营业收入", 2024, "新能源")
    ok = winner is not None and winner["source"] == "新能源-002-乙公司-2024"
    record(
        "F-SQL-01", "unit_currency", "SQL aggregate_facts compares raw value across 万元 vs 亿元",
        "新能源行业2024年营业收入最高的公司是哪家？",
        "乙公司 (120亿元 = 120万万元)",
        f"winner={winner['source']} ({winner['answer']})" if winner else "None", ok,
        attribution="generation_error",
        code_location="app/rag/store.py:287-311",
        root_cause="aggregate_facts() runs `ORDER BY f.value DESC LIMIT 1` without normalizing f.unit or currency; 5000万元 beats 120亿元!",
    )

    # F-SQL-02: `aggregate_facts` silently drops ties
    st_tie = InMemoryFinRAGStore()
    st_tie.facts = [
        {"fact_id": "a", "source": "新能源-001-甲公司-2024", "year": 2024, "metric": "营业收入",
         "segment": None, "value": 100.0, "unit": "亿元", "answer": "100亿元", "industry": "新能源", "title": "甲"},
        {"fact_id": "b", "source": "新能源-002-乙公司-2024", "year": 2024, "metric": "营业收入",
         "segment": None, "value": 100.0, "unit": "亿元", "answer": "100亿元", "industry": "新能源", "title": "乙"},
    ]
    tie_res = st_tie.aggregate_facts("营业收入", 2024, "新能源")
    tied_sources = [r["source"] for r in tie_res["winners"]] if tie_res else []
    record(
        "F-SQL-02", "metric_definition", "SQL aggregate_facts silently drops tied winners (LIMIT 1, no tie-breaker)",
        "新能源行业2024年营业收入最高的公司是哪家？（甲、乙并列100亿元）",
        "Both 甲公司 and 乙公司 reported as tied",
        f"Returned winners: {tied_sources}", sorted(tied_sources) == sorted(r["source"] for r in st_tie.facts),
        attribution="generation_error",
        code_location="app/rag/store.py:306-307 & app/rag/aggregate.py:92-118",
        root_cause="SQL uses `ORDER BY f.value DESC LIMIT 1` with no secondary sort key and no tie detection.",
    )

    # F-FACT-01: `fact_extract.py` takes FIRST match -> attributes prior-year comparative revenue to current year!
    doc_prior_first = IngestDoc(
        source="新能源-001-先比公司-2024",
        title="先比公司2024年报",
        industry="新能源",
        report_date="2025-04-01",
        text="# 先比公司2024年报\n\n## 财务分析\n\n上年2023年公司实现营业收入80.00亿元，2024年本期实现营业收入120.00亿元，毛利率-3.50%。\n",
        year=2024,
        company_short="先比公司",
    )
    extracted_f = extract_facts(doc_prior_first, chunk_document(doc_prior_first.text, doc_prior_first.source))
    rev_fact = next((f for f in extracted_f if f["metric"] == "营业收入"), None)
    gm_fact = next((f for f in extracted_f if f["metric"] == "毛利率"), None)
    ok_rev = rev_fact is not None and rev_fact["value"] == 120.0
    record(
        "F-FACT-01", "time_period_mismatch", "fact_extract grabs prior-year comparative revenue mentioned first",
        "extract_facts on report stating 2023 revenue before 2024 revenue",
        "营业收入=120.0亿元 (year=2024)",
        f"extracted={rev_fact['answer'] if rev_fact else None} (year={rev_fact['year'] if rev_fact else None})", ok_rev,
        attribution="data_parsing_error",
        code_location="app/rag/fact_extract.py:20,87",
        root_cause="_body_facts() runs `pattern.search(doc.text)` without binding period context; grabs 2023's 80.00亿元 and stores it as year=2024!",
    )
    ok_gm = gm_fact is not None and gm_fact["value"] == -3.5
    record(
        "F-FACT-02", "metric_definition", "fact_extract drops negative gross margin (-3.50%)",
        "extract_facts on report with 毛利率-3.50%",
        "毛利率=-3.50%",
        f"extracted={gm_fact}", ok_gm,
        attribution="data_parsing_error",
        code_location="app/rag/fact_extract.py:23-24",
        root_cause="Regex `毛利率\\s*(\\d+(?:\\.\\d+)?)\\s*%` omits optional `-?`, silently dropping negative gross margins.",
    )

    # F-FACT-03: `fact_extract` segment table parser fails on 4-column Markdown table
    doc_4col = IngestDoc(
        source="新能源-002-四列表-2024",
        title="四列表2024年报",
        industry="新能源",
        report_date="2025-04-01",
        text="# 四列表2024年报\n\n### 3.3 分业务收入\n\n| 业务板块 | 2024年收入 | 同比增速 | 占比 |\n| --- | --- | --- | --- |\n| 储能系统 | 45.20亿元 | 18.5% | 52.0% |\n",
        year=2024,
        company_short="四列表",
    )
    seg_facts = [f for f in extract_facts(doc_4col, chunk_document(doc_4col.text, doc_4col.source)) if f["metric"] == "分业务收入"]
    record(
        "F-FACT-03", "data_parsing_error" if False else "missing_evidence",
        "fact_extract segment table parser fails on 4-column Markdown table",
        "extract_facts on 4-column 分业务收入 table",
        "1 segment fact (储能系统=45.20亿元)",
        f"{len(seg_facts)} segment facts extracted", len(seg_facts) == 1
        and seg_facts[0]["segment"] == "储能系统" and seg_facts[0]["answer"] == "45.20亿元",
        attribution="data_parsing_error",
        code_location="app/rag/fact_extract.py:27,105-134",
        root_cause="_TABLE_ROW hardcodes exact 3-column synthetic format `| seg | val 亿元 | pct % |`.",
    )

    # F-CHUNK-01: `chunker.py` 4-level heading (`####`) drops level-3 parent (`###`) AND overlap exceeds max_chars
    md_4lvl = "# 报告\n\n## 三、财务分析\n\n### 3.1 营收\n\n#### 3.1.1 华东地区\n\n华东地区营收10亿元。\n"
    c_4lvl = chunk_document(md_4lvl, "src-1")
    sec_path = c_4lvl[0].section_path if c_4lvl else ""
    ok_h4 = "3.1 营收" in sec_path and "3.1.1 华东地区" in sec_path
    record(
        "F-CHUNK-01", "missing_evidence", "chunker drops level-3 heading when level-4 heading appears",
        "chunk_document on # -> ## -> ### -> #### hierarchy",
        "section_path='三、财务分析 > 3.1 营收 > 3.1.1 华东地区'",
        f"section_path={sec_path!r}", ok_h4,
        attribution="data_parsing_error",
        code_location="app/rag/chunker.py:180-187",
        root_cause="For level >= 3, chunker executes `parts = parts[:1] + [title]`, discarding level-3 parent heading!",
    )

    # F-CHUNK-02: Overlap concatenation causes chunk length > chunk_max_chars
    long_para = ("这是第一句财务分析说明内容用于测试切块边界表现。" * 35)
    c_over = chunk_document(long_para, "src-2", max_chars=200, overlap=60)
    max_observed = max(len(c.text) for c in c_over)
    record(
        "F-CHUNK-02", "missing_evidence", "chunker overlap appended after splitting exceeds max_chars",
        "chunk_document(max_chars=200, overlap=60)",
        "all chunks <= 200 chars",
        f"max_chunk_len={max_observed} (max_chars=200)", max_observed <= 200,
        attribution="data_parsing_error",
        code_location="app/rag/chunker.py:79-84",
        root_cause="Overlap tail is prepended to `nxt` after splitting up to `max_chars`, so chunks reach `max_chars + overlap`.",
    )

    # --- SSE, API & Publication Boundary Probes (via FastAPI TestClient, zero DB needed) ---
    orig_select = disclosure_catalog.select_documents
    orig_search = graph.hybrid_search
    orig_llm_gen = get_llm().generate
    orig_rl = api_main.token_bucket
    orig_trace_sched = api_main.schedule_query_trace

    async def _allow_rl(*_a: Any, **_k: Any) -> bool:
        return True

    def _noop_trace(**_k: Any) -> None:
        return None

    async def _no_docs(*_a: Any, **_k: Any) -> list:
        return []

    async def _mock_search(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"citation_id": "c1", "source": "年报", "section_path": "利润表", "text": "2024年营业收入100亿元。", "score": 1.0}]

    api_main.token_bucket = _allow_rl  # type: ignore[assignment]
    api_main.schedule_query_trace = _noop_trace  # type: ignore[assignment]
    disclosure_catalog.select_documents = _no_docs  # type: ignore[assignment]
    graph.hybrid_search = _mock_search  # type: ignore[assignment]
    try:
        client = TestClient(api_main.app, headers={"X-API-Key": "dev-key-001"})

        # F-SUFF-01: sufficiency.py and standalone pre_guard are removed; empty retrieval
        # must stop immediately after retrieve (0 LLM calls), while non-empty retrieval
        # routes directly to generate -> review_answer with no redundant heuristic node.
        calls: list[bool] = []

        def _guard_probe(prompt: str, **kwargs: Any) -> str:
            calls.append(bool(kwargs.get("review")))
            return ""

        async def _empty_search(*args: Any, **kwargs: Any) -> list[dict]:
            return []

        graph.hybrid_search = _empty_search  # type: ignore[assignment]
        get_llm().generate = _guard_probe  # type: ignore[method-assign]
        query = "预测华曜新能未来三年的营业收入"
        empty_res = client.post("/ask/sync", json={"question": query}).json()
        empty_nodes = [step["node"] for step in empty_res.get("trace", [])]
        compiled_nodes = set(graph.build_rag_graph().nodes)
        graph.hybrid_search = _mock_search  # type: ignore[assignment]
        record(
            "F-SUFF-01", "forecast_vs_actual",
            "No redundant pre_guard/sufficiency node; empty retrieval stops at retrieve with 0 LLM calls",
            query, "no pre_guard/check_sufficiency in graph; empty retrieval refuses after retrieve with 0 LLM calls",
            f"empty_nodes={empty_nodes}, reason={empty_res.get('refusal_reason')}, calls={len(calls)}, has_redundant={bool({'pre_guard', 'check_sufficiency'} & compiled_nodes)}",
            not ({"pre_guard", "check_sufficiency"} & compiled_nodes)
            and empty_nodes == ["understand_query", "retrieve"]
            and not calls
            and empty_res.get("status") == "insufficient"
            and empty_res.get("refusal_reason") == "retrieval_empty"
            and empty_res.get("failure_class") == "evidence_gap",
            attribution="routing_error", code_location="app/rag/graph.py:retrieve",
            root_cause="Empty retrieval must terminate directly in retrieve with 0 LLM calls; non-empty queries route straight to generate -> review_answer.",
        )

        # F-SSE-01: Unreviewed draft must NOT appear in intermediate SSE events or timeout/refusal
        def _hallucinating_llm(prompt: str, **kwargs: Any) -> str:
            if kwargs.get("review"):
                return json.dumps(
                    {
                        "coverage": "none",
                        "answers": [],
                        "checks": [{"id": 1, "decision": "contradicted", "citations": ["c1"], "reason": "数字编造"}],
                    }
                )
            return "未审核秘密草稿：2024年营业收入999.99亿元。[c1]"

        get_llm().generate = _hallucinating_llm  # type: ignore[method-assign]
        resp = client.post("/ask", json={"question": "2024年营业收入是多少？"})
        events = [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]
        leaked_draft = "未审核秘密草稿" in resp.text or "999.99" in resp.text
        terminal = events[-1] if events else {}
        record(
            "F-SSE-01", "sse_and_state", "SSE does not leak unreviewed draft on hallucination refusal",
            "POST /ask with hallucinating draft rejected by reviewer",
            "No draft text in any SSE frame; terminal event='refuse'",
            f"leaked={leaked_draft}, terminal_event={terminal.get('event')}, reason={terminal.get('refusal_reason')}",
            (not leaked_draft) and terminal.get("event") == "refuse",
            attribution="publication_error",
            code_location="app/api/main.py:268-320 & app/rag/graph.py:191-194",
            root_cause="Works as designed: generate writes only to state['draft'] (not streamed); terminal answer/refuse emitted only after review_answer.",
        )

        # F-SSE-02: refusal verdicts must match in both transports.
        sync_res = client.post("/ask/sync", json={"question": "2024年营业收入是多少？"}).json()
        verdicts_populated = (
            bool(terminal.get("verdicts")) and terminal["verdicts"] == sync_res.get("verdicts")
            and terminal.get("failure_class") == sync_res.get("failure_class") == "generation_error"
            and terminal["verdicts"][0]["decision"] == "contradicted"
        )
        record(
            "F-SSE-02", "sse_and_state", "SSE refuse & /ask/sync return empty verdicts=[] despite reviewer rejecting claims",
            "POST /ask & /ask/sync when review_answer rejects claims",
            "Non-empty structured verdicts explaining rejected claims",
            f"sse_verdicts={terminal.get('verdicts')}, sync_verdicts={sync_res.get('verdicts')}",
            verdicts_populated,
            attribution="publication_error",
            code_location="app/rag/answer_review.py:232-242,321-331 & app/api/main.py:229,316",
            root_cause="Rejecting a claim must preserve a redacted verdict on both transports.",
        )

        # F-SSE-03: Disclosure refusal emits `uncertain` unverified rows inside `citations`!
        with cat.patch_disclosure_query():
            disclosure_catalog.select_documents = lambda q, d=None: asyncio.sleep(0, result=cat.select_documents(q, d))  # type: ignore[assignment]
            resp_unc = client.post(
                "/ask",
                json={"question": "天枢电子在「Income Statement」工作表中2024年未缓存公式利润是多少？"},
            )
            ev_unc = [json.loads(line[6:]) for line in resp_unc.text.splitlines() if line.startswith("data: ")]
            term_unc = ev_unc[-1] if ev_unc else {}
            cites_unc = term_unc.get("citations") or []
            # In `_present(..., missing=gap)`, `_usable(row)` is skipped, so uncertain formula cell is emitted in citations
            has_unverified_cite = any("待核验" in c.get("text", "") for c in cites_unc)
            record(
                "F-SSE-03", "sse_and_state", "Disclosure refusal emits uncertain cell as citation (labeled 待核验)",
                "POST /ask on uncached Excel formula",
                "Refuse event with clear gap; verify whether uncertain row is cleanly marked",
                f"event={term_unc.get('event')}, citations_count={len(cites_unc)}, marked_待核验={has_unverified_cite}",
                term_unc.get("event") == "refuse" and has_unverified_cite,
                attribution="publication_error",
                code_location="app/rag/documents/query.py:230-254",
                root_cause="Expected diagnostic behavior: `_present` masks uncertain value as '待核验' while returning source bbox/cell for manual verification, though skipping `_usable` means callers must check status=='done'.",
            )

        # F-SSE-04: `/health` endpoint fails to report Redis/PG readiness despite docstrings!
        with (patch.object(api_main, "_postgres_ready", AsyncMock(return_value=True)),
              patch.object(api_main.cache, "healthcheck", AsyncMock(return_value=False))):
            health_resp = client.get("/health")
        health_res = health_resp.json()
        deps = health_res.get("dependencies", {})
        has_dep_status = (health_resp.status_code == 200 and health_res.get("status") == "degraded"
                          and deps.get("postgres", {}).get("ok") is True
                          and deps.get("redis", {}).get("ok") is False
                          and health_res.get("rate_limiter_mode") == "local_fallback")
        record(
            "F-SSE-04", "sse_and_state", "/health endpoint omits Redis/PostgreSQL health despite docstrings",
            "GET /health",
            "Reports redis/postgres dependency health status",
            f"response={health_res}",
            has_dep_status,
            attribution="publication_error",
            code_location="app/api/main.py:106,124-126 & app/infra/cache.py:66,99-103",
            root_cause="cache.py::healthcheck() is dead code; /health returns hardcoded {'status':'ok','service':'finrag'} even when PostgreSQL and Redis are both down!",
        )

        # F-SSE-05: `/documents/{document_id}/original` lacks SHA-256 regex validation (unlike AskRequest)
        # Check route parameter validation (Wait: don't trigger DB call — check FastAPI route schema!)
        orig_route = next(r for r in api_main.app.routes if getattr(r, "path", "") == "/documents/{document_id}/original")
        doc_param = orig_route.dependant.path_params[0]
        has_pattern = any(getattr(m, "pattern", None) for m in (doc_param.field_info.metadata or []))
        record(
            "F-SSE-05", "sse_and_state", "GET /documents/{document_id}/original lacks 64-hex path validation",
            "Inspect FastAPI path parameter metadata on /documents/{document_id}/original",
            "Path parameter enforces ^[a-f0-9]{64}$ (matching AskRequest.document_id)",
            f"has_pattern_validator={has_pattern}",
            has_pattern,
            attribution="publication_error",
            code_location="app/api/main.py:96 vs 129-130",
            root_cause="AskRequest validates document_id with ^[a-f0-9]{64}$, but download_original accepts arbitrary string before querying DB.",
        )

    finally:
        disclosure_catalog.select_documents = orig_select  # type: ignore[assignment]
        graph.hybrid_search = orig_search  # type: ignore[assignment]
        get_llm().generate = orig_llm_gen  # type: ignore[method-assign]
        api_main.token_bucket = orig_rl  # type: ignore[assignment]
        api_main.schedule_query_trace = orig_trace_sched  # type: ignore[assignment]

    return results, failures, import_telemetry


def run_financial_fault_suite() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    results, failures, import_telemetry = asyncio.run(_run_disclosure_and_sse_faults())
    by_cat: dict[str, dict[str, int]] = {}
    for r in results:
        c = by_cat.setdefault(r["category"], {"total": 0, "passed": 0, "failed": 0})
        c["total"] += 1
        c["passed" if r["passed"] else "failed"] += 1
    report = {
        "total": len(results),
        "passed": sum(r["passed"] for r in results),
        "failed": sum(not r["passed"] for r in results),
        "pass_rate": round(sum(r["passed"] for r in results) / len(results), 4) if results else 0.0,
        "by_category": by_cat,
        "fixture_import_telemetry": import_telemetry,
        "cases": results,
    }
    _write_json(RESULTS_DIR / "financial_fault_results.json", report)
    return report, failures


# ---------------------------------------------------------------------------
# 5. Mine Historical Failures (holdout_v2 & DHL 2023) for Complete Attribution
# ---------------------------------------------------------------------------


def collect_archived_failures() -> list[dict[str, Any]]:
    archived: list[dict[str, Any]] = []
    hv2_path = ROOT / "reports/holdout_v2_eval_items.jsonl"
    if hv2_path.exists():
        for line in hv2_path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row.get("answer_ok") is False or row.get("refused") is False:
                qid = row["qid"]
                if qid in {"v2-exact-0019", "v2-exact-0025"}:
                    attr = "recall_error"
                    loc = "app/rag/metric_lexicon.py:26 & app/rag/store.py:503-556"
                    cause = "'同比增幅' missing from METRIC_GROUPS['同比增长'] -> zero synonym expansion/boost -> BM25 short-chunk bias ranks 现金流 above 营收与利润."
                elif qid == "v2-abbr-0080":
                    attr = "rerank_error"
                    loc = "app/rag/retrieve.py:149 & app/rag/store.py:609-642"
                    cause = "company_names() loses abbr->short mapping; anchor '璟食品' is not substring of source '食品饮料-xxx-璟山食品-2021', so 2x anchor boost never fires."
                else:
                    attr = "recall_error"
                    loc = "app/rag/store.py:492 & app/rag/retrieve.py:149"
                    cause = "Long Chinese prefix consumes _extract_terms(limit=12) before year '2023' + abbr anchor boost bug."
                archived.append(
                    {
                        "sample_id": f"HV2-{qid}",
                        "suite": "holdout_v2_archived_e2e",
                        "question": row["question"],
                        "expected": str(row.get("expected_answer")),
                        "actual": f"status={row.get('status')} reason={row.get('refusal_reason')}",
                        "attribution": attr,
                        "code_location": loc,
                        "root_cause": cause,
                    }
                )
    return archived


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------


def check_m1_gates(retrieval: dict, review: dict, faults: dict) -> None:
    """Fail the experiment if any mandatory M1 regression reappears."""
    financial = {row["id"]: row["passed"] for row in faults["cases"]}
    decisions = {row["id"]: row["correct_decision"]
                 for row in review["adversarial_20_code_verifier"]["details"]}
    probes = review["reviewer_resilience_probes"]
    tail = retrieval["chunk_tail_limit64_probe"]
    recall = retrieval["adversarial_30q"]["bm25_prod"]["overall"]["full_recall@8"]
    anchor = retrieval["holdout_v2_160q"]["hybrid_minmax_prod"]["abbr_anchor_hit_rate"]
    required = (
        "F-METRIC-01", "F-METRIC-02", "F-VER-01", "F-VER-02", "F-VER-03", "F-SQL-01",
        "F-SQL-02", "F-FACT-01", "F-FACT-02", "F-FACT-03", "F-DOCX-01", "F-CHUNK-01",
        "F-CHUNK-02", "F-SSE-01", "F-SSE-04", "F-SSE-05",
    )
    checks = {key: financial.get(key, False) for key in required}
    for number in (1, 2, 3, 13, 14, 16, 19, 20):
        key = f"REV-ADV-{number:02}"
        checks[key] = decisions.get(key, False)
    checks.update({
        "REV-RES-FENCE": probes["markdown_fenced_json_status"] == "done",
        "REV-RES-CONTEXT": not probes["context_draft_operand_leak_passed_verify"],
        "ADV-IDX-LIMIT64": tail["needle_present_in_chunk_text"] and not tail["prod_missed_needle"],
        "BM25 Full-Recall@8": recall >= 0.85,
        "holdout_v2 abbr anchor": anchor == 1,
    })
    print(f"      BM25 Full-Recall@8={recall:.1%}, holdout_v2 abbr anchor={anchor:.1%}")
    print("      M1 PASS: " + ", ".join(key for key, ok in checks.items() if ok))
    failed = [key for key, ok in checks.items() if not ok]
    if failed:
        raise AssertionError("M1 failures: " + ", ".join(failed))


def check_m2_gates(retrieval: dict, faults: dict, routing: dict) -> None:
    cases = {r["id"]: r["passed"] for r in faults["cases"]}
    required = ("F-TIME-01", "F-UNIT-01", "F-UNIT-03", "F-UNIT-04", "F-FORE-01", "F-FORE-02")
    metrics = retrieval["adversarial_30q"]["meta_filter_plus_hybrid_prod"]["by_subtype"]
    cross = metrics["cross_industry_comparison"]["full_recall@8"]
    multi = metrics["multi_company_comparison"]["full_recall@5"]
    checks = {key: cases.get(key, False) for key in required}
    checks.update({"cross industry": cross >= 0.9, "multi company": multi >= 0.85})
    routes = {r["qid"]: r["correct"] for r in routing["details"]}
    for key in ("R-AGG-11", "R-AGG-12", "R-AGG-13", "R-AGG-14", "R-DIS-13", "R-DIS-14"):
        checks[key] = routes.get(key, False)
    if failed := [key for key, ok in checks.items() if not ok]:
        raise AssertionError("M2 failures: " + ", ".join(failed))
    print(f"      M2 PASS cross-industry Full-Recall@8={cross:.1%}, multi-company Full-Recall@5={multi:.1%}")


def check_m3_gates(retrieval: dict, review: dict, faults: dict) -> None:
    cases = {r["id"]: r["passed"] for r in faults["cases"]}
    metrics = review["adversarial_20_code_verifier"]["metrics"]
    recall = retrieval["adversarial_30q"]
    groups = recall["meta_filter_plus_hybrid_prod"]["by_subtype"]
    checks = {
        "F-SUFF-01": cases.get("F-SUFF-01"),
        "F-SSE-02": cases.get("F-SSE-02"),
        "financial suite": len(cases) >= 29 and all(cases.values()),
        "EDR": metrics["error_detection_rate"] >= 0.9,
        "FKR": metrics["false_kill_rate"] <= 0.1,
        "REV-ADV-04 (mock)": review["reviewer_resilience_probes"]["unsupported_cause_blocked_by_mock_reviewer"],
        "BM25": recall["bm25_prod"]["overall"]["full_recall@8"] == 1,
        "cross industry": groups["cross_industry_comparison"]["full_recall@8"] == 1,
        "multi company": groups["multi_company_comparison"]["full_recall@5"] == 1,
    }
    if failed := [key for key, ok in checks.items() if not ok]:
        raise AssertionError("M3 failures: " + ", ".join(failed))
    print("      M3 PASS " + ", ".join(checks))


def check_m4_gates(routing: dict, blind: dict) -> dict[str, str]:
    """Score the historical synthetic suite separately from real holdout acceptance."""
    m4_cls = routing["metrics_4class_with_multi_intent"]
    m3_cls = routing["metrics_3class_single_intent_only"]
    checks = {
        "routing 4-class Acc>=92%": m4_cls["accuracy"] >= 0.92,
        "routing 4-class Macro-F1>=0.90": m4_cls["macro_f1"] >= 0.90,
        "routing 3-class Acc==100%": m3_cls["accuracy"] == 1.0,
        "synthetic regression": blind["passed"] == blind["total"] >= 14 and blind["failed"] == 0,
        "synthetic provenance": (blind["human_blind_verified"] is False
                                 and blind["human_verified_source"].startswith("synthetic_")),
    }
    if failed := [key for key, ok in checks.items() if not ok]:
        raise AssertionError("M4 failures: " + ", ".join(failed))
    print(
        f"      M4 regression PASS 4cls_Acc={m4_cls['accuracy']:.1%}, Macro-F1={m4_cls['macro_f1']:.4f}, "
        f"synthetic={blind['passed']}/{blind['total']}. Independent real holdout: NOT EVALUATED."
    )
    return {"regression": "passed", "independent_real_holdout": "not_evaluated",
            "m4_acceptance": "pending"}


def main() -> None:
    t_all = time.perf_counter()
    print("[1/6] Exporting Golden Dataset Schema & static datasets...")
    save_static_datasets(DATASETS_DIR)
    export_blind_manifest(DATASETS_DIR)

    print("[2/6] Running Routing Evaluation (60 golden cases)...")
    routing_rep, routing_fails = run_routing_evaluation()
    print(
        f"      4-class Acc={routing_rep['metrics_4class_with_multi_intent']['accuracy']:.1%}, "
        f"Macro-F1={routing_rep['metrics_4class_with_multi_intent']['macro_f1']:.4f} | "
        f"3-class Acc={routing_rep['metrics_3class_single_intent_only']['accuracy']:.1%}"
    )

    print("[3/6] Running Controlled Retrieval Ablations (8,000 chunks, real bge-small-zh-v1.5)...")
    ret_rep, ret_fails = run_retrieval_ablations()
    for st in ("bm25_prod", "vector_bge_small_zh", "hybrid_minmax_no_anchor", "hybrid_minmax_prod",
               "hybrid_rrf_prod", "meta_filter_plus_hybrid_prod", "diag_hybrid_fixed_abbr_anchor",
               "hybrid_rrf_rerank", "meta_filter_plus_hybrid_rerank"):
        if "overall" not in ret_rep["holdout_v2_160q"][st]:
            print(f"      {st:<32} blocked_offline")
            continue
        ov = ret_rep["holdout_v2_160q"][st]["overall"]
        print(
            f"      {st:<32} R@5={ov['recall@5']:.1%} Ev@5={ov['evidence_hit@5']:.1%} "
            f"MRR={ov['mrr']:.4f} nDCG@5={ov['ndcg@5']:.4f}"
        )

    print("[4/6] Running Controlled Reviewer Ablations (SEC 120 + 20 Adversarial + Resilience)...")
    rev_rep, rev_fails = run_reviewer_ablations()
    for mode in ("no_reviewer", "code_reviewer_live", "llm_reviewer_only_replay_v2", "code_plus_llm_hybrid_v2"):
        m = rev_rep["sec_120_ablation"][mode]["gate_108_sec_standard"]
        e2e_120 = rev_rep["sec_120_ablation"][mode]["all_120"]["end2end_accuracy"]
        print(
            f"      {mode:<30} Gate108 EDR={m['error_detection_rate']:.1%} FKR={m['false_kill_rate']:.1%} "
            f"E2E(120)={e2e_120:.1%}"
        )
    adv_m = rev_rep["adversarial_20_code_verifier"]["metrics"]
    print(
        f"      adversarial_20_code_verifier   EDR={adv_m['error_detection_rate']:.1%} "
        f"FKR={adv_m['false_kill_rate']:.1%}"
    )

    print("[5/6] Running Financial Fault-Injection & SSE/State Suite...")
    fault_rep, fault_fails = run_financial_fault_suite()
    print(f"      Financial faults passed={fault_rep['passed']}/{fault_rep['total']} (failed={fault_rep['failed']})")

    print("[6/6] Running cross-issuer synthetic regression (14 cases)...")
    blind_rep, blind_fails = run_blind_holdout()
    _write_json(RESULTS_DIR / "blind_holdout_results.json", blind_rep)
    print(
        f"      Synthetic regression passed={blind_rep['passed']}/{blind_rep['total']} "
        f"(human_blind_verified={blind_rep['human_blind_verified']})"
    )

    all_failures = [
        *routing_fails,
        *ret_fails,
        *rev_fails,
        *fault_fails,
        *blind_fails,
        *collect_archived_failures(),
    ]
    attribution_rep = {
        "summary": error_attribution_summary(all_failures),
        "by_suite": {
            suite: error_attribution_summary([f for f in all_failures if f["suite"] == suite])
            for suite in sorted({f["suite"] for f in all_failures})
        },
        "failures": all_failures,
    }
    _write_json(RESULTS_DIR / "error_attribution.json", attribution_rep)
    check_m1_gates(ret_rep, rev_rep, fault_rep)
    check_m2_gates(ret_rep, fault_rep, routing_rep)
    check_m3_gates(ret_rep, rev_rep, fault_rep)
    _write_json(RESULTS_DIR / "m4_acceptance.json", check_m4_gates(routing_rep, blind_rep))
    print(
        f"Done in {time.perf_counter() - t_all:.1f}s. "
        f"Total attributed failures={len(all_failures)}. "
        f"Results written to {RESULTS_DIR}"
    )


if __name__ == "__main__":
    main()
