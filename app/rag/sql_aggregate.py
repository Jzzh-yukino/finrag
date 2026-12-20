"""One issuer per comparable reporting period. SQL owns ranks and numeric totals."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

import asyncpg

from app.rag.units import CURRENCIES, FACT_UNITS

if TYPE_CHECKING:
    from app.rag.aggregate import AggregateSpec

_REAL_CURRENCIES = frozenset(CURRENCIES.values())
_MULTIPLIER = " ".join(f"WHEN '{unit}' THEN {factor}" for unit, (_, factor) in FACT_UNITS.items())
_CURRENCY = " ".join(f"WHEN '{unit}' THEN '{code}'" for unit, (code, _) in FACT_UNITS.items())
_METRICS = {
    "营业收入": ["营业收入", "营收", "revenue", "revenues"],
    "归母净利润": ["归母净利润", "归属于母公司股东的净利润"],
    "经营性现金流": ["经营性现金流", "经营性现金流净额", "经营活动产生的现金流量净额"],
}


def metric_names(metric: str) -> list[str]:
    return _METRICS.get(metric, [metric.lower()])


def aggregate_result(
    rows: list[dict], members: list[str], metric: str, year: int, industry: str | None,
    direction: str, top_n: int, scope: str, currency: str | None,
) -> dict | None:
    """Share the presentation and coverage rules with the offline mirror."""
    if not members or len({r["company"] for r in rows}) != len(rows):
        return None
    missing = sorted(set(members) - {r["company"] for r in rows})
    totals = direction in {"avg", "sum", "count", "compare"}
    winners = [r for r in rows if totals or r["rank_no"] <= top_n]
    raw_currency = rows[0]["currency"] if rows else (currency or "")
    display_currency = raw_currency if raw_currency in _REAL_CURRENCIES else ""
    coverage = {
        "industry": industry or "所有行业", "year": year, "metric": metric, "scope": scope,
        "currency": display_currency,
        "covered_companies": len(rows), "total_companies": len(members),
        "coverage_ratio": len(rows) / len(members), "missing_companies": missing,
        "has_ties": (not totals) and (len({r["rank_no"] for r in winners}) < len(winners)),
    }
    if not winners:
        return {"winners": [], "coverage_disclosure": coverage}
    result = {**winners[0], "winners": winners, "coverage_disclosure": coverage}
    if direction in {"avg", "sum", "count"}:
        result["aggregate_value"] = Decimal(winners[0][direction + "_value"])
    return result


async def aggregate(
    conn: asyncpg.Connection, spec: AggregateSpec, *, as_of_date: date | None = None,
) -> dict | None:
    metric, year, industry = spec.metric, spec.year, spec.industry_filter
    direction, top_n = spec.direction, spec.top_n
    scope, period_kind, currency, companies = spec.scope, spec.period_kind, spec.currency, spec.companies
    if direction not in {"max", "min", "top", "avg", "sum", "count", "compare"} or top_n < 1:
        raise ValueError("unknown aggregation or rank")
    order = "ASC" if direction == "min" else "DESC"
    rows = await conn.fetch(
        f"""
        WITH docs AS (
            SELECT d.*, COALESCE(e.canonical_name,d.meta->>'short',d.title) AS company,
                   COALESCE(d.company_id,d.source) AS issuer
            FROM rag.documents d LEFT JOIN rag.entities e ON e.company_id=d.company_id
            WHERE ($3::text IS NULL OR COALESCE(d.industry,e.industry)=$3)
              AND ($4::date IS NULL OR COALESCE(NULLIF(d.meta->>'filing_date','')::date,
                       d.filing_date,d.report_date) <= $4)
              AND ($4::date IS NULL OR d.disclosure_doc_id IS NULL OR d.filing_date <= $4)
              AND ($8::text[] IS NULL OR e.canonical_name=ANY($8))
              AND (d.disclosure_doc_id IS NULL OR d.company_id IS NOT NULL)
        ), candidates AS (
            SELECT f.source, f.value, f.unit, f.answer, f.metric, f.year, f.chunk_index,
                   d.title, d.industry, d.company, d.issuer, d.disclosure_doc_id, f.location,
                   (d.meta->'external_text_review' = 'true'::jsonb) AS external_text_review,
                   f.period_start, f.period_end, f.scope, f.is_restated, f.is_forecast,
                   COALESCE(f.filing_date,d.filing_date,d.report_date) AS filing_date,
                   f.currency AS declared_currency, CASE f.unit {_CURRENCY} END AS currency,
                   COALESCE(f.canonical_value,
                       CASE f.unit {_MULTIPLIER} END * f.value::text::numeric) AS norm_val
            FROM rag.facts f JOIN docs d ON d.source=f.source
            WHERE lower(f.metric)=ANY($1::text[]) AND f.year=$2 AND f.segment IS NULL
              AND NOT f.is_forecast AND NOT f.uncertain
              AND COALESCE(f.scope,d.default_scope,'合并')=$5
              AND COALESCE(f.period_kind,'annual')=$6
              AND ($4::date IS NULL OR COALESCE(f.filing_date,d.filing_date,d.report_date) <= $4)
        ), eligible AS (
            SELECT * FROM candidates WHERE $7::text IS NULL OR currency=$7
        ), versions AS (
            SELECT *, DENSE_RANK() OVER (
                PARTITION BY issuer ORDER BY is_restated DESC,
                CASE WHEN is_restated THEN filing_date END DESC NULLS LAST
            ) AS version_no
            FROM eligible
        ), checked AS (
            SELECT issuer FROM versions GROUP BY issuer
            HAVING count(DISTINCT norm_val) FILTER (WHERE NOT is_restated) <= 1
               AND count(DISTINCT norm_val) FILTER (WHERE version_no=1) = 1
               AND NOT (bool_or(is_restated AND filing_date IS NULL)
                        AND count(DISTINCT norm_val) FILTER (WHERE is_restated)>1)
               AND NOT COALESCE(
                    bool_or(is_restated)
                    AND max(filing_date) FILTER (WHERE NOT is_restated)
                        > COALESCE(max(filing_date) FILTER (WHERE is_restated), '-infinity'::date),
                    FALSE
               )
        ), effective AS (
            SELECT DISTINCT ON (issuer) * FROM versions JOIN checked USING (issuer)
            WHERE version_no=1 ORDER BY issuer, filing_date DESC NULLS LAST, source, chunk_index
        ), ranked AS (
            SELECT *, DENSE_RANK() OVER (ORDER BY norm_val {order}) AS rank_no,
                   SUM(norm_val) OVER () AS sum_value, AVG(norm_val) OVER () AS avg_value,
                   COUNT(*) OVER () AS count_value
            FROM effective
        ), cohort AS (
            SELECT ARRAY(SELECT DISTINCT company FROM docs ORDER BY company) AS members
            WHERE (SELECT count(DISTINCT issuer) FROM eligible)=(SELECT count(*) FROM checked)
              AND (SELECT count(*)=0 OR (
                    COUNT(DISTINCT currency)=1
                    AND COUNT(DISTINCT
                        COALESCE(period_start::text,
                                 CASE WHEN $6='annual' THEN $2::text || '-01-01' ELSE '' END)
                        || '|' ||
                        COALESCE(period_end::text,
                                 CASE WHEN $6='annual' THEN $2::text || '-12-31' ELSE '' END)
                    )=1
                    AND bool_and(currency IS NOT NULL AND norm_val IS NOT NULL
                            AND norm_val::text NOT IN ('NaN', 'Infinity', '-Infinity')
                            AND (declared_currency IS NULL OR declared_currency=currency))
                  ) FROM eligible)
        )
        SELECT * FROM cohort LEFT JOIN ranked ON true ORDER BY rank_no, source
        """,
        metric_names(metric), year, industry, as_of_date, scope, period_kind, currency,
        list(companies) or None,
    )
    if not rows:
        return None
    members = list(companies) or rows[0]["members"]
    ranked = [{k: v for k, v in row.items() if k != "members"} for row in rows if row["source"]]
    return aggregate_result(ranked, members, metric, year, industry, direction, top_n, scope, currency)
