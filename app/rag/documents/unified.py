"""Project the audited disclosure snapshot into the searchable corpus in its transaction."""
from __future__ import annotations

import asyncio
import calendar
import json
import re
from datetime import date, timedelta
from decimal import Decimal

import numpy as np
from asyncpg import Connection

from app.rag import store
from app.rag.chunker import Chunk, chunk_document
from app.rag.documents.tables import primary_scope
from app.rag.embeddings import get_embedder
from app.rag.units import FACT_UNITS, MONEY_CODES


def _period(row: dict, kind: str | None) -> tuple[str, date | None, date | None]:
    from app.rag.documents.query import _granularity

    year = row["year"]
    precision = _granularity(row["period"])
    period_kind = row.get("period_kind", "")
    if period_kind == "year":
        period_kind = "annual"
    if not period_kind:
        if precision.startswith("Q"):
            period_kind = "quarter"
        elif precision.startswith("YTDQ"):
            period_kind = "ytd"
        elif precision.startswith("H"):
            period_kind = "half"
        elif precision and not re.search(r"\d+月\d+日", row["period"]):
            return "unknown", None, None
        else:
            period_kind = "annual"
    if row.get("fiscal_year_label") and not (row.get("period_end") or row.get("fiscal_year_end")):
        # An end year alone does not establish the closing month or day.
        return ("point" if kind == "stock" else period_kind), None, None
    end = row.get("period_end") or row.get("fiscal_year_end") or row["period"]
    if match := re.search(r"(\d{1,2})月(\d{1,2})日", end):
        try:
            last = date(year, int(match[1]), int(match[2]))
        except ValueError:
            return "unknown", None, None
    else:
        month = 12
        if precision.startswith(("Q", "YTDQ")):
            month = int(precision[-1]) * 3
        elif precision == "H1":
            month = 6
        last = date(year, month, calendar.monthrange(year, month)[1])
    if kind == "stock" or period_kind == "point":
        return "point", None, last
    if period_kind == "ytd":
        return period_kind, date(year, 1, 1), last
    months = {"annual": 12, "half": 6, "quarter": 3}.get(period_kind)
    if not months:
        return "unknown", None, None
    y, m = divmod(year * 12 + last.month - 1 - months, 12)
    day = min(last.day, calendar.monthrange(y, m + 1)[1])
    if last.day == calendar.monthrange(year, last.month)[1]:
        day = calendar.monthrange(y, m + 1)[1]
    return period_kind, date(y, m + 1, day) + timedelta(days=1), last


def _metadata(meta: dict, values: list[dict], filename: str) -> dict:
    actual = [v for v in values if not v["prediction"]]
    years = [v["year"] for v in actual if v["year"]]
    currencies = {FACT_UNITS[v["unit"]][0] for v in actual if v["unit"] in FACT_UNITS}
    currencies &= MONEY_CODES
    doc_type = "annual_report"
    if meta.get("supersedes_document_id") or re.search(r"更正|修订|correction", filename, re.IGNORECASE):
        doc_type = "correction"
    elif re.search(r"季度|季报|quarter", filename, re.IGNORECASE):
        doc_type = "quarterly_report"
    elif re.search(r"半年|中报|interim", filename, re.IGNORECASE):
        doc_type = "interim_report"
    return {
        **meta,
        "report_year": meta.get("report_year") or max(years, default=None),
        "scope": meta.get("scope") or primary_scope(values),
        "currency": meta.get("currency") or (currencies.pop() if len(currencies) == 1 else ""),
        "document_type": meta.get("document_type") or doc_type,
    }


async def sync_disclosure(conn: Connection, doc_id: str) -> None:
    """Read after manual edits or review carry-over, never from a stale parser buffer."""
    doc = await conn.fetchrow(
        "SELECT company, filename, metadata FROM rag.disclosure_documents WHERE id=$1", doc_id,
    )
    values = [json.loads(r["payload"]) for r in await conn.fetch(
        "SELECT payload FROM rag.disclosure_values WHERE document_id=$1 ORDER BY ordinal", doc_id,
    )]
    meta = _metadata(json.loads(doc["metadata"]), values, doc["filename"])
    company = doc["company"]
    source = f"disclosure:{doc_id}"
    await store.write_document(
        conn, source, doc["filename"], meta.get("industry"), meta.get("report_date"),
        {**meta, "company": company}, disclosure_id=doc_id,
    )
    chunks: list[Chunk] = []
    facts: list[dict] = []
    for passage in await conn.fetch(
        "SELECT text, location FROM rag.disclosure_passages WHERE document_id=$1 ORDER BY ordinal",
        doc_id,
    ):
        location = json.loads(passage["location"])
        section = location.get("heading", {}).get("text") or location.get("sheet") or doc["filename"]
        for part in chunk_document(passage["text"], source):
            chunks.append(Chunk(part.text, source, section, len(chunks),
                                location.get("chunk_kind", part.kind), {"location": location}))
    for ordinal, row in enumerate(values, 1):
        if row["value"] is None or not row["year"]:
            continue
        unit = row["unit"]
        uncertain = bool(row["uncertain"] or not (unit and row["scope"] and row["location"]))
        kind = store.fact_kind(row["metric"], unit, row["section"])
        period, start, end = _period(row, kind)
        index = len(chunks)
        answer = row["value"] + unit
        restated = bool(row["restated"])
        label = ("预测" if row["prediction"] else "实际") + ("（重述）" if restated else "")
        text = (f"{company} {row['scope']} {row['period']} {label} "
                f"{row['metric']}：{'待核验' if uncertain else answer}")
        chunks.append(Chunk(text, source, row["section"], index, "table", {"location": row["location"]}))
        facts.append({
            "fact_id": f"{source}:{ordinal}", "year": row["year"], "metric": row["metric"],
            "value": Decimal(row["value"]), "unit": unit, "answer": answer, "chunk_index": index,
            "period_start": start, "period_end": end, "period_kind": period, "scope": row["scope"],
            "accounting_kind": kind, "is_restated": restated, "is_forecast": row["prediction"],
            "uncertain": uncertain or period == "unknown", "location": row["location"],
        })
    vectors = await asyncio.to_thread(get_embedder().embed, [c.text for c in chunks]) if chunks else np.empty(0)
    await store.write_facts(conn, source, facts)
    count = await conn.fetchval("SELECT count(*) FROM rag.facts WHERE source=$1", source)
    if count != len(facts):
        raise ValueError("披露事实未完整写入")
    await store.write_chunks(conn, source, chunks, vectors)
