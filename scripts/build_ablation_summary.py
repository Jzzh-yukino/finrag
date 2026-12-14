"""从本地留出集和 SEC 冻结评测生成消融总表，无网络或数据库依赖。"""

from __future__ import annotations

import argparse
import json
import math
import statistics
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CATEGORIES = ("exact", "abbr", "calculation")
STRATEGIES = ("vector_only", "keyword_only", "hybrid", "rrf_no_anchor", "rrf", "rrf_rerank")
MISSING = "—"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}


def _fmt(value: Any, spec: str = "") -> str:
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return MISSING
    return format(value, spec)


def _row(*cells: str) -> str:
    return "| " + " | ".join(cells) + " |"


def _aggregate(strategy: dict, metric: str) -> float | None:
    cells = [strategy.get(cat, {}) for cat in CATEGORIES]
    sampled = [c for c in cells if c.get("n", 0) > 0]
    if not sampled or any(c.get(metric) is None for c in sampled):
        return None
    return sum(c["n"] * c[metric] for c in sampled) / sum(c["n"] for c in sampled)


def _retrieval(data: dict) -> list[str]:
    strategies = data.get("retrieval", {})
    lines = [
        (
            f"语料种子 {_fmt(data.get('corpus_seed'))}，Embedding `{data.get('mode', MISSING)}`，"
            f"LLM `{data.get('llm_mode', MISSING)}`。"
        ),
        "",
        "| 检索策略 | 可答题数 | Recall@5 | 证据命中 | MRR | 平均 ms | P95 ms |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in dict.fromkeys([*STRATEGIES, *strategies]):
        s = strategies.get(name, {})
        n = sum(s.get(cat, {}).get("n", 0) for cat in CATEGORIES)
        lines.append(
            _row(
                name,
                str(n) if n else MISSING,
                _fmt(_aggregate(s, "recall@5"), ".2%"),
                _fmt(_aggregate(s, "evidence_hit"), ".2%"),
                _fmt(_aggregate(s, "mrr"), ".4f"),
                _fmt(s.get("avg_ms"), ".3f"),
                _fmt(s.get("p95_ms"), ".3f"),
            )
        )
    fallback = strategies.get("rrf_rerank", {}).get("fallback_count")
    if fallback is not None:
        lines.extend(["", f"重排回退到 RRF 的题数为 {fallback}。"])
    return lines


def _end2end(data: dict) -> list[str]:
    latency = data.get("latency_ms", {})
    end = data.get("end2end", {})
    accuracy = data.get("answer_accuracy", {})
    miss = data.get("refusal_miss_rate")
    refusal = 1 - miss if isinstance(miss, (int, float)) and end.get("refusal_n") != 0 else None
    return [
        "### 端到端问答",
        "",
        (
            f"可答题实测 {_fmt(data.get('end2end_sample'))} 道。"
            f"端到端融合配置为 `{end.get('fusion_strategy', MISSING)}`。"
            "每题只跑一次问答，不能给每个检索策略单独归因。拒答率按应拒题的 1 − 漏拒率计算。"
        ),
        "",
        "| 精确 | 简称 | 计算 | 可答题准确率 | 应拒题正确拒答率 | 总准确率 |",
        "| ---: | ---: | ---: | ---: | ---: | ---: |",
        _row(
            *(_fmt(accuracy.get(cat), ".2%") for cat in CATEGORIES),
            _fmt(
                data.get("answer_accuracy_overall") if data.get("end2end_sample") != 0 else None,
                ".2%",
            ),
            _fmt(refusal, ".2%"),
            _fmt(data.get("overall_accuracy"), ".2%"),
        ),
        "",
        "| 平均 ms | P50 ms | P95 ms | Prompt Token | Completion Token | 总 Token | LLM 调用 |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        _row(
            *(_fmt(end.get(f"{key}_ms", latency.get(key)), ".1f") for key in ("avg", "p50", "p95")),
            *(
                _fmt(end.get(k))
                for k in ("prompt_tokens", "completion_tokens", "total_tokens", "llm_calls")
            ),
        ),
    ]


def _rate(metrics: dict, key: str, cohorts: tuple[str, ...]) -> str:
    pairs = [metrics.get(group, {}).get(key) for group in cohorts]
    if not all(
        isinstance(p, list) and len(p) == 2 and all(type(x) is int for x in p) for p in pairs
    ):
        return MISSING
    numerator, denominator = map(sum, zip(*pairs, strict=True))
    return f"{numerator}/{denominator} ({numerator / denominator:.1%})" if denominator else MISSING


def _sec(directory: Path) -> list[str]:
    rows, links, groups = [], [], []
    snapshots = set()
    sizes = set()
    for version in ("v1", "v2"):
        prefix = f"answer-review-sec-{version}"
        judgment = _load(directory / f"{prefix}-adjudication.json")
        metrics = judgment.get("metrics", {})
        run = _load(directory / f"{prefix}-run.json")
        runtime = metrics.get("runtime", {})
        for key in ("cases", "drafts"):
            expected = judgment.get("input_sha256", {}).get(key)
            actual = run.get(f"{key}_sha256")
            if actual and expected and actual != expected:
                raise ValueError(f"{version} 的 {key} 与判分快照不一致")
        if run.get("cases_sha256"):
            snapshots.add((run["cases_sha256"], run.get("drafts_sha256")))
        results = run.get("results", [])
        if results:
            sizes.add(len(results))
        times = sorted(
            r["baseline_ms"] for r in results if isinstance(r.get("baseline_ms"), (int, float))
        )
        baseline = (
            (
                statistics.fmean(times),
                statistics.median(times),
                times[math.ceil(0.95 * len(times)) - 1],
            )
            if times and len(times) == len(results)
            else (None, None, None)
        )
        agent = tuple(runtime.get(k) for k in ("mean_ms", "p50_ms", "p95_ms"))
        for kind, label, delays, calls in (
            ("numeric", "仅确定性数字及引用校验", baseline, None),
            ("agent", "Agent 审核", agent, runtime.get("review_requests")),
        ):
            both = ("controlled", "natural")
            blocked = f"{kind}_wrong_draft_blocked"
            false_positive = f"{kind}_correct_draft_blocked"
            delivery = "final_answerable_correct"
            name = f"{label} {version}"
            rows.append(
                _row(
                    name,
                    _rate(metrics, blocked, both),
                    _rate(metrics, false_positive, both),
                    _rate(metrics, delivery, both) if kind == "agent" else MISSING,
                    *(_fmt(t, ".3f") for t in delays),
                    _fmt(calls),
                )
            )
            groups.append(
                _row(
                    name,
                    *(_rate(metrics, blocked, (c,)) for c in both),
                    *(_rate(metrics, false_positive, (c,)) for c in both),
                    *(_rate(metrics, delivery, (c,)) if kind == "agent" else MISSING for c in both),
                )
            )
        source = directory / f"{prefix}-results.md"
        if source.is_file():
            title = source.read_text(encoding="utf-8-sig").splitlines()[0].lstrip("# ")
            links.append(f"[{title}](../docs/eval/{source.name})")
    if len(snapshots) > 1 or len(sizes) > 1:
        raise ValueError("SEC 两批运行使用的题库、草稿或题数不同")
    count = next(iter(sizes), MISSING)
    return [
        f"## 二、真实 SEC {count} 题生成后答案审核",
        "",
        " · ".join(links),
        "",
        (
            "冻结证据和草稿，合并受控与自然组的分子、分母。拦错率和误拦率只看初审，"
            "正确交付要求可答题最终正文正确且状态为 done。判分由 Codex 完成，尚无独立人工盲标。"
        ),
        "",
        "| 校验方案 | 拦错率 | 误拦率 | 正确交付率 | 平均 ms | P50 ms | P95 ms | 审核调用 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        *rows,
        "",
        "| 校验方案 | 受控拦错 | 自然拦错 | 受控误拦 | 自然误拦 | 受控正确交付 | 自然正确交付 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        *groups,
        "",
        (
            "两版数字校验规则有变化，分别列基线。确定性校验只判草稿能否发布，"
            "未记录独立终稿交付和模型调用。其单题时延取各版 run.json 的 baseline_ms，"
            "P95 用最近秩。Agent 指标取各版 adjudication.json 的 metrics，"
            "耗时和调用含修订与复审，不含生成草稿。自然组错稿很少，不能外推线上拦错率。"
        ),
    ]


def build_summary(root: Path = ROOT, metrics_path: Path | None = None) -> str:
    reports = root / "reports"
    source = metrics_path or reports / "holdout_v2_eval_metrics.json"
    data = _load(source)
    if not source.is_file():
        raise FileNotFoundError(source)
    if data.get("split", "holdout_v2") != "holdout_v2":
        raise ValueError("主表必须使用 holdout_v2 指标")
    historical = reports / "real_eval_800_v3_metrics.json"
    history = _load(historical)
    lines = [
        "# FinRAG 同快照消融总表",
        "",
        (
            "仅在同一题库与快照内比较。— 表示该档未运行、存档未采集或指标不适用。"
            "历史文件缺少逐策略耗时、无锚定对照和 Token 时不作估算。"
        ),
        "",
        f"## 一、留出集 v2（{_fmt(data.get('n_questions'))} 题）",
        "",
        (
            f"来源为 `{source.name}`。按可答题各档样本量加权汇总已存档的分档指标，"
            "四舍五入可能带来尾差。Recall@5 看来源，证据命中看块内目标值。"
        ),
        "",
        *_retrieval(data),
        "",
        (
            "逐题计时复用同一批候选，累加各策略用到的向量、关键词、锚定和排序阶段。"
            "rrf_no_anchor 省去公司名识别与加权，rrf_rerank 包含重排。"
        ),
        "",
        *_end2end(data),
        "",
    ]
    if history:
        lines.extend(
            [
                f"### 独立历史参照（{_fmt(history.get('n_questions'))} 题）",
                "",
                f"训练集 `{historical.name}` 仅作背景，不与留出集拼接或计算增益。",
                "",
                *_retrieval(history),
                "",
            ]
        )
    lines.extend(
        [
            *_sec(root / "docs" / "eval"),
            "",
            "## 三、复跑命令",
            "",
            "在仓库根目录用虚拟环境执行。第一条只读本地存档并重建本表。",
            "",
            "```powershell",
            "python scripts/build_ablation_summary.py",
            "```",
            "",
            (
                "重新评测需隔离的 PostgreSQL/pgvector 评测库，运行器会清空评测语料。"
                "下列真实模式需要本地模型和已配置的 LLM 凭据，会产生调用费用。"
                "新文件保留历史快照，逐题耗时和用量存入 eval.runs，汇总自动导出。"
            ),
            "",
            "```powershell",
            "$env:EMBEDDING_MODE = 'local'",
            "$env:LLM_MODE = 'real'",
            "python -m app.eval.runner --holdout 2 `",
            "  --strategies vector_only,keyword_only,hybrid,rrf_no_anchor,rrf,rrf_rerank `",
            "  --output reports/holdout_v2_latest.json",
            "python scripts/build_ablation_summary.py --metrics reports/holdout_v2_latest.json `",
            "  --output reports/ablation_latest.md",
            "```",
            "",
            "SEC 复用冻结草稿。重新审核会调用真实模型，新输出需按冻结金标重新判分。",
            "",
            "```powershell",
            "python scripts/run_answer_review_benchmark.py review --concurrency 3 `",
            "  --cases docs/eval/answer-review-sec-v1.json `",
            "  --drafts docs/eval/answer-review-sec-v1-drafts.json `",
            "  --output reports/sec_review_latest.json",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metrics", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "reports" / "ablation_summary.md")
    args = parser.parse_args()
    args.output.write_text(build_summary(metrics_path=args.metrics), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
