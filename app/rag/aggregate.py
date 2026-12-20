"""Deterministic financial aggregation and evidence checks."""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.rag import store
from app.rag.as_of import split_cutoff
from app.rag.documents.tables import scope_of
from app.rag.fact_extract import supports_body_fact
from app.rag.units import CURRENCIES, FACT_UNITS, MONEY_CODES, normalize_fact


def industry_words() -> tuple[str, ...]:
    from app.rag.corpus import INDUSTRIES

    return tuple(INDUSTRIES)


METRIC_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("归母净利润", ("归母净利润", "归属于母公司股东的净利润", "净利润", "净利")),
    ("营业收入", ("营业收入", "营收", "总收入", "收入", "revenue")),
    ("毛利率", ("毛利率",)),
    ("研发费用率", ("研发费用率", "研发投入占比")),
    ("经营性现金流", ("经营性现金流", "经营现金流")),
    ("同比增长", ("同比增长", "同比增速")),
    ("总资产", ("总资产",)),
)
AGG_OPERATIONS = {
    "min": r"最低|最小|最少|垫底|\bmin\b",
    "max": r"最高|最大|第一(?!季度)|居首|榜首|最多|\bmax\b",
    "avg": r"平均|均值|\bavg\b",
    "sum": r"合计|总和|加总|总计|\bsum\b",
    "count": r"多少家|几家|家数|公司数量|企业数量|计数|\bcount\b",
}
YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
TOP_N_RE = re.compile(
    r"(?:前|top)\s*([1-9]\d{0,2}(?!\d)|[一二两三四五六七八九十])(?!季|年|月)", re.IGNORECASE,
)
RANK_MAP = dict(zip("一二三四五六七八九十", range(1, 11), strict=True)) | {"两": 2}


@dataclass(frozen=True)
class AggregateSpec:
    industry: str
    year: int
    metric: str
    direction: str = "max"
    top_n: int = 1
    scope: str = "合并"
    period_kind: str = "annual"
    currency: str | None = None
    companies: tuple[str, ...] = ()

    @property
    def industry_filter(self) -> str | None:
        return None if self.industry in {"所有行业", "指定公司"} else self.industry

    @property
    def question_label(self) -> str:
        return f"{self.year}年{self.industry}行业{self.metric}最高的公司"


def detect_aggregate(
    question: str, industries: tuple[str, ...] | None = None, *, companies: tuple[str, ...] = (),
) -> AggregateSpec | None:
    q = split_cutoff(question)[0].casefold()
    years = set(YEAR_RE.findall(q))
    if len(years) != 1 or re.search(r"预测|预计|展望|季度|半年|累计|\bq[1-4]", q):
        return None
    vocab = industries or industry_words()
    names = [i for i in vocab if i and i.casefold() in q]
    names = [i for i in names if not any(i != j and i in j for j in names)]
    if len(names) > 1 and not companies:
        return None
    industry = names[0] if len(names) == 1 else ""
    if re.search(r"所有行业|全行业|全部行业|各行业", q):
        industry = "所有行业"
    elif not industry and (match := re.search(r"([\u4e00-\u9fff]{2,12})行业", q)):
        industry = re.sub(r"^(请问|请查询|请查|找出|年)", "", match[1])
    if not industry and not companies:
        return None
    direction = next((key for key, pattern in AGG_OPERATIONS.items() if re.search(pattern, q)), "")
    top = TOP_N_RE.search(q)
    top_n = 1
    if top:
        top_n = int(top[1]) if top[1].isdigit() else RANK_MAP[top[1]]
        if direction != "min":
            direction = "top"
    if companies and not direction:
        direction = "compare"
    if not direction:
        return None
    metrics = [name for name, synonyms in METRIC_PATTERNS if any(s in q for s in synonyms)]
    if len(metrics) != 1:
        return None
    currencies = {code for name, code in CURRENCIES.items() if name != "元" and name in q}
    currencies.update(c for c in MONEY_CODES if c.lower() in q)
    if "人民币" in q:
        currencies.add("CNY")
    scope = scope_of(q)
    if len(currencies) > 1 or (not scope and "母公司" in q and "合并" in q):
        return None
    return AggregateSpec(
        industry or "指定公司", int(next(iter(years))), metrics[0], direction, top_n,
        scope or "合并", "point" if metrics[0] == "总资产" else "annual",
        next(iter(currencies), None), companies,
    )


async def _evidence(row: dict, spec: AggregateSpec) -> dict | None:
    try:
        code, amount = normalize_fact(row)
    except ValueError:
        return None
    if (code is None or amount is None or amount != row.get("norm_val", amount)
            or not row["answer"].endswith(row["unit"])):
        return None
    chunks = await store.chunks_for_source(row["source"])
    chunks.sort(key=lambda c: c["chunk_index"] != row["chunk_index"])
    if not (doc_id := row.get("disclosure_doc_id")):
        return next((c for c in chunks if supports_body_fact(
            c["text"], spec.metric, row["answer"], spec.year
        )), None)
    chunk = next((c for c in chunks if c["chunk_index"] == row["chunk_index"]), None)
    if (not chunk or not chunk["text"].endswith(f"{row['metric']}：{row['answer']}")
            or str(spec.year) not in chunk["text"] or spec.scope not in chunk["text"]
            or "实际" not in chunk["text"] or not row.get("location")):
        return None
    return {**chunk, "source": row["title"], "document_id": doc_id,
            "external_text_review": row.get("external_text_review") is True,
            "original_url": f"/documents/{doc_id}/original", "location": json.loads(row["location"])}


def _display(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


async def answer_aggregate(spec: AggregateSpec, *, as_of_date: date | None = None) -> dict | None:
    industry = spec.industry_filter
    result = await store.aggregate_facts(spec, as_of_date=as_of_date)
    if not result:
        return None
    coverage = result.get("coverage_disclosure")
    if coverage and coverage["coverage_ratio"] < 0.5:
        gap = (f"可比数据覆盖率过低（{coverage['covered_companies']}/{coverage['total_companies']}，"
               f"{coverage['coverage_ratio']:.1%}），低于 50%，无法可靠计算。")
        return {"coverage_disclosure": coverage, "evidence_gap": gap, "answer": gap,
                "refusal_reason": "aggregate_low_coverage" if coverage["covered_companies"] else "aggregate_empty",
                "retrieved": []}
    companies, parts, citations = [], [], []
    winners = result.get("winners", [result])
    ranks = Counter(row.get("rank_no") for row in winners)
    for i, row in enumerate(winners, 1):
        source = row["source"]
        company = row.get("company") or (source.split("-")[2] if source.count("-") >= 2 else row["title"])
        chunk = await _evidence(row, spec)
        if chunk is None:
            return None
        filed = row.get("filing_date")
        citations.append({
            **chunk, "citation_id": f"c{i}", "score": 1.0, "company": company,
            "scope": spec.scope, "period": f"{spec.year}年",
            "operand": {"label": f"{company}{spec.year}年{spec.scope}{spec.metric}",
                        "value": row["answer"].removesuffix(row["unit"]), "unit": row["unit"]},
            "filing_date": filed.isoformat() if isinstance(filed, date) else filed,
            "is_restated": bool(row.get("is_restated")), "is_forecast": False,
        })
        # 单份原文只证明指标值。审核排名还需同一条已核实证据对应的 SQL 结果。
        if coverage and spec.direction in {"max", "min", "top"} and row.get("rank_no"):
            citations[-1]["sql_rank"] = {
                "company": company, "industry": "指定公司" if spec.companies else spec.industry,
                "year": spec.year, "metric": spec.metric, "scope": spec.scope,
                "direction": spec.direction, "rank": row["rank_no"],
                "tied": ranks[row["rank_no"]] > 1,
                "covered": coverage["covered_companies"], "total": coverage["total_companies"],
            }
        companies.append(company)
        prefix = f"第{row['rank_no']}名 " if spec.top_n > 1 else ""
        parts.append(f"{prefix}{company}（{row['answer']}）[c{i}]")
    if not parts:
        return None
    label = spec.industry if industry is None else industry + "行业"
    lead = f"{spec.year}年{label}{spec.scope}{spec.metric}"
    detail = "、".join(parts)
    value = result["value"]
    if spec.direction in {"avg", "sum", "count"}:
        op = {"avg": "平均值", "sum": "合计", "count": "有可比数据的公司数"}[spec.direction]
        value = result["aggregate_value"]
        unit = result["unit"]
        if spec.direction == "count":
            unit = "家"
        else:
            if spec.direction == "sum" and result["currency"] not in MONEY_CODES:
                return None
            value /= FACT_UNITS[unit][1]
        shown = _display(round(value, 6))
        answer = f"{lead}{op}为 {shown}{unit}。依据为{detail}。"
    elif spec.direction == "compare":
        answer = f"{lead}分别为{detail}。"
    else:
        tie = "并列" if len(parts) > 1 and spec.top_n == 1 else ""
        extreme = "最低" if spec.direction == "min" else "最高"
        rank = f"前{spec.top_n}名" if spec.top_n > 1 else ""
        answer = f"{lead}{tie}{extreme}的公司{rank}是{detail}。"
    if coverage and coverage["missing_companies"]:
        answer += (f"仅覆盖 {coverage['covered_companies']}/{coverage['total_companies']} 家，"
                   f"缺少可比数据的公司为{'、'.join(coverage['missing_companies'])}。")
    winner_claims = []
    if len(parts) > 1 and spec.direction not in {"avg", "sum", "count"}:
        winner_claims = [f"{lead}：{part}" for part in parts]
    return {"answer": answer, "retrieved": citations, "company": "、".join(companies),
            "winner_claims": winner_claims,
            "value": str(value), "coverage_disclosure": coverage}
