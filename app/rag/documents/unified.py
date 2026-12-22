"""Project the audited disclosure snapshot into the searchable corpus in its transaction."""
from __future__ import annotations

import asyncio
import calendar
import json
import re
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from itertools import groupby

from asyncpg import Connection, Record

from app.rag import store
from app.rag.chunker import Chunk, _split_long_paragraph, _split_table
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


def _passage_chunks(passages: list[Record], source: str, filename: str) -> list[Chunk]:
    chunks: list[Chunk] = []

    def append(text: str, section: str, locations: list[dict], kind: str = "text") -> None:
        chunks.append(Chunk(text, source, section, len(chunks), kind,
                            {"location": locations[0], "locations": locations}))

    def records() -> Iterator[tuple[tuple[str, str, int | None], str, dict]]:
        for i, passage in enumerate(passages):
            loc = json.loads(passage["location"])
            section = (loc.get("heading", {}).get("text") or loc.get("section")
                       or loc.get("sheet") or filename)
            kind = loc.get("chunk_kind", "text")
            text = passage["text"].strip()
            if text:
                # Long paragraphs and table annotations form their own boundaries.
                isolated = i if kind != "text" or len(text) > 1000 else None
                yield (section, kind, isolated), text, loc

    for (section, kind, isolated), group in groupby(records(), key=lambda r: r[0]):
        if isolated is not None:
            _, text, loc = next(group)
            for part in _split_long_paragraph(text, 1000, 120):
                append(part, section, [loc], kind)
            continue
        paragraphs, spans = [], []
        offset = 0
        for _, text, loc in group:
            paragraphs.append(text)
            spans.append((offset, offset + len(text), loc))
            offset += len(text) + 1
        body = "\n".join(paragraphs)
        start = first = 0
        while start < len(body):
            end = min(start + 1000, len(body))
            if end < len(body):
                boundary = body.rfind("\n", start + 800, end)
                if boundary >= 0:
                    end = boundary
            while spans[first][1] <= start:
                first += 1
            locations = []
            for idx in range(first, len(spans)):
                if spans[idx][0] >= end:
                    break
                locations.append(spans[idx][2])
            append(body[start:end], section, locations)
            if end == len(body):
                break
            start = end - 120
    return chunks


def _raw_table_chunks(markdown: str) -> list[str]:
    lines = markdown.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("|")), len(lines))
    if start == len(lines):
        return []
    end = min(start + 2, len(lines))
    # Repeat column subheadings as well as the year header. Never repeat
    # data rows just because the first column was blank.
    while end < len(lines):
        line = lines[end]
        if not (re.match(r"^\|\s*\|", line) and not re.search(r"\d", line)
                and line.strip("| ") and "[OCR待核验]" not in line):
            break
        end += 1
    header = "\n".join(lines[:end])
    # A pathological wide header cannot fit in 1200 chars. Reserve room for
    # rows instead of slicing the body into individual characters.
    return _split_table([header, *lines[end:]], max(1200, len(header) + 300))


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
    passages = await conn.fetch(
        "SELECT text, location FROM rag.disclosure_passages WHERE document_id=$1 ORDER BY ordinal",
        doc_id,
    )
    chunks = _passage_chunks(passages, source, doc["filename"])
    facts: list[dict] = []
    for ordinal, row in enumerate(values, 1):
        if row["value"] is None or not row["year"]:
            continue
        unit = row["unit"]
        if row["uncertain"] or not (unit and row["scope"] and row["location"]):
            continue
        kind = store.fact_kind(row["metric"], unit, row["section"])
        period, start, end = _period(row, kind)
        index = len(chunks)
        answer = row["value"] + unit
        restated = bool(row["restated"])
        label = ("预测" if row["prediction"] else "实际") + ("（重述）" if restated else "")
        if row.get("accounting_basis") == "non_gaap":
            label += "（Non-GAAP）"
        path = " > ".join(filter(None, [row.get("parent_metric"), row["metric"]]))
        text = (f"{company} {row['scope']} {row['period']} {label} "
                f"{path}：{answer}")
        chunks.append(Chunk(text, source, row["section"], index, "table", {"location": row["location"]}))
        facts.append({
            "fact_id": f"{source}:{ordinal}", "year": row["year"], "metric": row["metric"],
            "value": Decimal(row["value"]), "unit": unit, "answer": answer, "chunk_index": index,
            "period_start": start, "period_end": end, "period_kind": period, "scope": row["scope"],
            "accounting_kind": kind, "is_restated": restated, "is_forecast": row["prediction"],
            "uncertain": period == "unknown", "location": row["location"],
        })
    for table in await conn.fetch(
        "SELECT section, markdown, location FROM rag.disclosure_tables "
        "WHERE document_id=$1 ORDER BY ordinal", doc_id,
    ):
        location = json.loads(table["location"])
        for part in _raw_table_chunks(table["markdown"]):
            chunks.append(Chunk(part, source, table["section"], len(chunks),
                                "raw_table", {"location": location}))
    encoded = await asyncio.to_thread(lambda: get_embedder().encode([c.text for c in chunks]))
    await store.write_facts(conn, source, facts)
    count = await conn.fetchval("SELECT count(*) FROM rag.facts WHERE source=$1", source)
    if count != len(facts):
        raise ValueError("披露事实未完整写入")
    await store.write_chunks(conn, source, chunks, encoded.dense, encoded.sparse)
