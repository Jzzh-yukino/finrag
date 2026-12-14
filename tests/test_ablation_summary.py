"""同一批候选、真实存档与缺项夹具的消融验证。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.config import get_settings
from app.eval import runner
from app.rag import graph, llm, store
from scripts.build_ablation_summary import ROOT, build_summary


def test_rrf_without_anchor_preserves_rank(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "embedding_mode", "mock")
    rows = [
        {"source": "易混公司", "score": 1.0, "chunk_index": 0},
        {"source": "目标公司", "score": 0.8, "chunk_index": 0},
    ]
    plain = runner.rank_with_strategy("问题", "rrf_no_anchor", [], rows, "目标公司", 2)
    anchored = runner.rank_with_strategy("问题", "rrf", [], rows, "目标公司", 2)
    assert plain[0]["source"] == "易混公司"
    assert anchored[0]["source"] == "目标公司"
    assert anchored[0]["score"] == 2 * plain[1]["score"]


async def test_runner_writes_timings_and_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ask(question: str, session_id: str) -> dict:
        await asyncio.to_thread(llm.MockLLM().generate, question)
        return {"status": "done" if session_id == "exact" else "insufficient", "answer": "10亿元"}

    benchmark = [
        SimpleNamespace(
            qid=cat,
            category=cat,
            subtype=cat,
            question="公司营业收入是多少？",
            source="公司",
            expected="",
            answer="10亿元",
            evidence_terms=["10亿元"],
        )
        for cat in ("exact", "refusal")
    ]
    connection = AsyncMock()
    pool = Mock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=connection)
    pool.acquire.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(store, "_pool", pool)
    monkeypatch.setattr(store, "close_store", AsyncMock())
    monkeypatch.setattr(store, "corpus_stats", AsyncMock(return_value=(1, 10)))
    monkeypatch.setattr(store, "vector_search", AsyncMock(return_value=[]))
    rows = [{"source": "公司", "chunk_index": 0, "score": 1, "text": "营业收入10亿元"}]
    monkeypatch.setattr(store, "keyword_search", AsyncMock(return_value=rows))
    monkeypatch.setattr(store, "company_names", AsyncMock(return_value=["公司"]))
    monkeypatch.setattr(runner, "seed_eval_corpus", AsyncMock(return_value=([], "test_eval")))
    monkeypatch.setattr(runner, "build_holdout_v2", Mock(return_value=benchmark))
    monkeypatch.setattr(runner, "_oracle_chunks", AsyncMock(return_value=rows))
    monkeypatch.setattr(runner, "embed_query_async", AsyncMock(return_value=[]))
    monkeypatch.setattr(graph, "ask", ask)
    result = await runner.run_eval(holdout=2, strategies=("rrf_no_anchor", "rrf"))
    stored, detail = map(json.loads, connection.execute.await_args.args[-2:])
    assert stored == result
    assert stored["end2end"]["llm_calls"] == stored["end2end"]["n"] == 2
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        assert stored["end2end"][key] == 0
    for key in ("avg_ms", "p50_ms", "p95_ms"):
        assert stored["end2end"][key] >= 0
    for strategy, values in stored["retrieval"].items():
        assert values["avg_ms"] == values["p95_ms"] >= 0
        assert detail["items"][0]["retrieval"][strategy]["latency_ms"] == values["avg_ms"]
    assert all(row["usage"]["llm_calls"] == 1 for row in detail["items"])


def test_real_archives_are_reproducible() -> None:
    report = build_summary()
    assert "留出集 v2（200 题）" in report and "真实 SEC 120 题" in report
    assert "49/49 (100.0%)" in report and "102/102 (100.0%)" in report
    assert "278 |" in report and "248 |" in report
    assert "0.331 | 0.180 | 1.130" in report
    assert "742.3 | 1140.7" in report and "rrf_no_anchor" in report
    assert report == (ROOT / "reports" / "ablation_summary.md").read_text(encoding="utf-8")


def test_custom_snapshot_and_missing_fields(tmp_path: Path) -> None:
    folder = tmp_path / "docs" / "eval"
    folder.mkdir(parents=True)
    source = tmp_path / "metrics.json"
    source.write_text(
        json.dumps(
            {
                "split": "holdout_v2",
                "n_questions": 3,
                "retrieval": {
                    "rrf_no_anchor": {
                        "exact": {"n": 2, "recall@5": 1.0, "evidence_hit": 0.5, "mrr": 1.0},
                        "abbr": {"n": 1, "recall@5": 0.0, "evidence_hit": 0.0, "mrr": 0.0},
                        "avg_ms": 2.5,
                        "p95_ms": 3.5,
                    }
                },
                "end2end": {
                    "prompt_tokens": 40,
                    "completion_tokens": 7,
                    "total_tokens": 47,
                    "llm_calls": 4,
                },
            }
        ),
        encoding="utf-8",
    )
    for version in ("v1", "v2"):
        (folder / f"answer-review-sec-{version}-adjudication.json").write_text(
            json.dumps(
                {
                    "metrics": {
                        k: {"agent_wrong_draft_blocked": [0, 0]} for k in ("controlled", "natural")
                    }
                }
            ),
            encoding="utf-8",
        )
    report = build_summary(tmp_path, source)
    assert "rrf_no_anchor | 3 | 66.67% | 33.33% | 0.6667 | 2.500 | 3.500" in report
    assert "40 | 7 | 47 | 4" in report and "NaN" not in report and "0/0" not in report
    assert "Agent 审核 v2 | —" in report
    for version in ("v1", "v2"):
        (folder / f"answer-review-sec-{version}-run.json").write_text(
            json.dumps({"cases_sha256": version}),
            encoding="utf-8",
        )
    with pytest.raises(ValueError, match="题库"):
        build_summary(tmp_path, source)
