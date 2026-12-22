"""持久化导入的原件与披露值。与研报合成库共用 PostgreSQL。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import Counter
from datetime import date
from pathlib import Path

from asyncpg import Connection, Record

from app.core.logging import get_logger
from app.rag import store
from app.rag.documents.parsers import EXTENSIONS, NATIVE_EXTENSIONS, parse
from app.rag.documents.protocol import DocumentParser, LocalDocumentParser
from app.rag.documents.tables import Cell, Table, extract_values, number_of, period_headers
from app.rag.documents.unified import sync_disclosure
from app.rag.units import MONEY_CODES

PARSER_VERSION = 11
parser: DocumentParser = LocalDocumentParser()
_VALUE_PARSER_VERSION = 1
_HTML_PERIOD_PARSER_VERSION = 5
log = get_logger("disclosure.catalog")

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS rag;
CREATE TABLE IF NOT EXISTS rag.disclosure_documents (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    company TEXT NOT NULL,
    metadata JSONB NOT NULL,
    original BYTEA NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS disclosure_company_idx ON rag.disclosure_documents(company);
ALTER TABLE rag.disclosure_documents ADD COLUMN IF NOT EXISTS parser_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE rag.disclosure_documents ADD COLUMN IF NOT EXISTS parse_revision INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS rag.disclosure_tables (
    document_id TEXT NOT NULL REFERENCES rag.disclosure_documents(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    section TEXT NOT NULL DEFAULT '',
    markdown TEXT NOT NULL,
    location JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (document_id, ordinal)
);

CREATE TABLE IF NOT EXISTS rag.disclosure_passages (
    document_id TEXT NOT NULL REFERENCES rag.disclosure_documents(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    location JSONB NOT NULL,
    PRIMARY KEY (document_id, ordinal)
);

CREATE TABLE IF NOT EXISTS rag.disclosure_values (
    document_id TEXT NOT NULL REFERENCES rag.disclosure_documents(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    year INTEGER,
    metric TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (document_id, ordinal)
);
CREATE INDEX IF NOT EXISTS disclosure_year_idx
ON rag.disclosure_values (document_id, year, metric);
CREATE TABLE IF NOT EXISTS rag.disclosure_history (
    revision BIGSERIAL PRIMARY KEY,
    document_id TEXT NOT NULL REFERENCES rag.disclosure_documents(id) ON DELETE CASCADE,
    change JSONB NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS disclosure_history_document_idx
ON rag.disclosure_history (document_id, revision);
"""

MAX_UPLOAD_BYTES = 80 * 1024 * 1024
_MAX_BYTES = MAX_UPLOAD_BYTES


async def ensure_schema(conn: Connection) -> None:
    await conn.execute(SCHEMA_SQL)


def _markdown_table(table: Table) -> str:
    def render(cell: Cell) -> str:
        if cell.uncertainty_kind == "ocr_uncertain":
            return "[OCR待核验]"
        return " ".join(cell.text.split()).replace("\\", "\\\\").replace("|", "\\|")

    def line(values: list[str]) -> str:
        return "| " + " | ".join(values) + " |"

    prefix = ["## " + " ".join(table.section.split())] if table.section else []
    prefix.extend(dict.fromkeys(render(c) for c in [*table.context, *table.inherited_context]
                                if c.text.strip()))
    width = max((len(row) for row in table.rows), default=0)
    if not width:
        return ""
    # Some native tables start with a merged caption or a group of period headers.
    header = next((i for i, row in enumerate(table.rows)
                   if period_headers(row, worksheet=table.is_worksheet)), 0)
    for i, row in enumerate(table.rows):
        values = [render(c) for c in row]
        if i < header:
            prefix.append(" · ".join(dict.fromkeys(filter(None, values))))
            continue
        prefix.append(line(values + [""] * (width - len(row))))
        if i == header:
            prefix.append(line(["---"] * width))
    return "\n".join(prefix)


def validate_upload(filename: str, size: int | None) -> str:
    name = Path(filename.replace("\\", "/")).name
    if size is not None and size > _MAX_BYTES:
        raise OverflowError("文件超过 80 MiB 上限")
    if size == 0 or "\x00" in name or Path(name).suffix.lower() not in EXTENSIONS:
        raise ValueError("文件为空或格式不受支持")
    return name


async def import_uploaded_bytes(
    data: bytes, filename: str, metadata: dict, *, reparse: bool = False,
) -> dict:
    filename = validate_upload(filename, len(data))
    meta = dict(metadata)
    for flag in ("external_text_review", "external_vision"):
        meta[flag] = meta.get(flag) is True
    doc_id = hashlib.sha256(data).hexdigest()
    return await _import_original(data, doc_id, filename, meta, reparse)


async def list_documents(limit: int = 30, offset: int = 0, q: str | None = None) -> dict:
    match = """WHERE strpos(lower(a.filename), lower($1)) > 0
                  OR strpos(lower(a.company), lower($1)) > 0"""
    term = (q or "").strip()
    async with store.get_pool().acquire() as conn, conn.transaction(isolation="repeatable_read"):
        total = await conn.fetchval(
            f"SELECT count(*) FROM rag.disclosure_documents a {match}", term,
        )
        rows = await conn.fetch(
            f"""WITH page AS MATERIALIZED (
                   SELECT a.id, a.filename, a.company, a.metadata, a.parser_version,
                          a.parse_revision, a.created_at
                   FROM rag.disclosure_documents a {match}
                   ORDER BY a.created_at DESC, a.id LIMIT $2 OFFSET $3
                )
                SELECT p.id, p.filename, p.company,
                       coalesce(d.document_type,p.metadata->>'document_type','') AS document_type,
                       coalesce(d.meta->>'report_year',p.metadata->>'report_year')::int
                           AS report_year,
                       d.filing_date, p.parser_version, p.parser_version < $4 AS needs_reparse,
                       p.parse_revision, v.values_count,
                       v.pending_count + coalesce((
                           SELECT jsonb_array_length(h.change->'unresolved')
                           FROM rag.disclosure_history h
                           WHERE h.document_id=p.id AND h.change->>'type'='reparse'
                             AND (h.change->>'before_revision')::int = p.parse_revision - 1
                           ORDER BY h.revision DESC LIMIT 1
                       ), 0) AS pending_count,
                       chunks.*,
                       (p.metadata->'external_text_review' = 'true'::jsonb) IS TRUE
                           AS external_text_review,
                       (p.metadata->'external_vision' = 'true'::jsonb) IS TRUE AS external_vision,
                       p.created_at
                FROM page p LEFT JOIN rag.documents d ON d.disclosure_doc_id=p.id
                CROSS JOIN LATERAL (
                    SELECT count(*) AS values_count, count(*) FILTER (
                        WHERE payload->'uncertain'='true'::jsonb OR coalesce(payload->>'unit','')=''
                           OR coalesce(payload->>'scope','')=''
                    ) AS pending_count FROM rag.disclosure_values WHERE document_id=p.id
                ) v
                CROSS JOIN LATERAL (
                    SELECT count(*) AS chunks_count, count(*) FILTER (WHERE EXISTS (
                           SELECT FROM rag.chunk_sparse_terms st WHERE st.chunk_id=c.id
                    )) AS sparse_chunks_count FROM rag.chunks c WHERE c.document_id=p.id
                ) chunks ORDER BY p.created_at DESC, p.id""", term, limit, offset, PARSER_VERSION,
        )
    return {"total": total, "limit": limit, "offset": offset, "items": [dict(r) for r in rows]}


async def delete_document(doc_id: str) -> bool:
    if not re.fullmatch(r"[a-f0-9]{64}", doc_id):
        raise ValueError("需要原件 ID")
    async with store.get_pool().acquire() as conn, conn.transaction():
        # Match the row-lock order of reparse and manual corrections.
        if not await conn.fetchval(
            "SELECT id FROM rag.disclosure_documents WHERE id=$1 FOR UPDATE", doc_id,
        ):
            return False
        await store.lock_chunk_writes(conn)
        rows = await conn.fetch(
            """SELECT c.id FROM rag.chunks c JOIN rag.documents d USING(source)
               WHERE d.disclosure_doc_id=$1""", doc_id,
        )
        if rows:
            await store.decay_chunk_terms(conn, [r["id"] for r in rows])
        await conn.execute("DELETE FROM rag.disclosure_documents WHERE id=$1", doc_id)
        await store.finalize_chunk_deletions(conn)
    store.invalidate_company_cache()
    return True


async def import_directory(
    directory: Path, metadata: dict | None = None, *, reparse: bool = False,
) -> list[dict]:
    root = directory.resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    results = []
    seen = set()
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() not in EXTENSIONS or path.is_symlink() or not path.is_file():
            continue
        if not path.resolve().is_relative_to(root):
            continue
        filename = path.relative_to(root).as_posix()
        try:
            item = await _import_file(
                path, filename, (metadata or {}).get(filename, {}), reparse, seen,
            )
        except Exception as exc:  # noqa: BLE001 - 每份文件是独立的批处理边界
            item = {"status": "failed", "reason": str(exc) if isinstance(exc, (ValueError, TypeError))
                    else type(exc).__name__}
        results.append({"file": filename, **item})
    return results


async def _import_file(path: Path, filename: str, metadata: dict, reparse: bool, seen: set) -> dict:
    if path.stat().st_size > _MAX_BYTES:
        raise ValueError("文件超过 80 MiB")
    data = await asyncio.to_thread(path.read_bytes)
    doc_id = hashlib.sha256(data).hexdigest()
    if doc_id in seen:
        return {"id": doc_id, "status": "skipped"}
    result = await _import_original(data, doc_id, filename, metadata, reparse)
    seen.add(doc_id)
    return result


async def reparse_stored(selection: str) -> list[dict]:
    pool = store.get_pool()
    if selection != "all" and not re.fullmatch(r"[a-f0-9]{64}", selection):
        raise ValueError("需要原件 ID 或 all")
    documents = await pool.fetch(
        """SELECT id FROM rag.disclosure_documents
           WHERE id=$1 OR ($1='all' AND parser_version < $2) ORDER BY id""",
        selection, PARSER_VERSION,
    )
    results = []
    for item in documents:
        doc_id = item["id"]
        original = await original_document(doc_id)
        if original is None:
            results.append({"id": doc_id, "status": "failed", "reason": "原件已删除"})
            continue
        try:
            result = await _import_original(
                original["original"], doc_id, original["filename"], {}, True, stored_only=True,
            )
        except Exception as exc:  # noqa: BLE001 - 每份原件保留独立结果
            result = {"id": doc_id, "status": "failed", "reason": type(exc).__name__}
        results.append({"file": original["filename"], **result})
    return results


async def _import_original(
    data: bytes, doc_id: str, filename: str, metadata: dict, reparse: bool,
    *, stored_only: bool = False,
) -> dict:
    path = Path(filename)
    pool = store.get_pool()
    previous = await pool.fetchrow(
        "SELECT filename, metadata FROM rag.disclosure_documents WHERE id=$1", doc_id,
    )
    if previous and not reparse:
        return {"id": doc_id, "status": "skipped"}
    if not isinstance(metadata, dict):
        raise TypeError("文档元数据必须是 JSON 对象")
    if previous:
        # 权限依据本次导入清单重新明确授予，不沿用上次的授权开关。
        preserved = json.loads(previous["metadata"])
        preserved.pop("external_vision", None)
        preserved.pop("external_text_review", None)
        metadata = {**preserved, **metadata}
    _validate_metadata(metadata)
    parsed = await asyncio.to_thread(parser.parse, data, filename, dict(metadata))
    tables, passages = parsed.tables, parsed.passages
    if parsed.metadata_hints:
        # Parser hints describe the source. Only the current manifest can grant access.
        hints = {k: v for k, v in parsed.metadata_hints.items()
                 if k not in {"external_vision", "external_text_review"}}
        metadata = {**hints, **metadata}
        _validate_metadata(metadata)
    company = metadata.get("company", "")
    if not company:
        # 仅识别文件名中连续且带“公司”后缀的主体。其他主体可通过清单明确提供。
        match = re.match(
            r"([^\W\d_]{2,40}?公司)"
            r"|([^\W\d_]{2,40}?)(?=20\d{2}|19\d{2}|年度报告|年报|财务报表)", path.stem,
        )
        company = next((value for value in match.groups() if value), "") if match else ""
    if not metadata.get("document_type") and re.search(r"更正|修订|correction", filename, re.IGNORECASE):
        metadata["document_type"] = "correction"
    values = extract_values(tables, metadata)
    unresolved = []
    async with pool.acquire() as conn, conn.transaction():
        revision = 1
        # A concurrent delete during parsing must not resurrect a stored original.
        if stored_only and not await conn.fetchval(
            "SELECT id FROM rag.disclosure_documents WHERE id=$1 FOR UPDATE", doc_id,
        ):
            raise ValueError("原件已删除")
        inserted = await conn.fetchval(
            "INSERT INTO rag.disclosure_documents "
            "(id, filename, company, metadata, original, parser_version) "
            "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT DO NOTHING RETURNING id",
            doc_id, filename, company, json.dumps(metadata, ensure_ascii=False), data, PARSER_VERSION,
        )
        if not inserted:
            if not reparse:
                return {"id": doc_id, "status": "skipped"}
            revision, unresolved = await _prepare_reparse(conn, doc_id, values)
            await conn.execute(
                """UPDATE rag.disclosure_documents SET metadata=$2,
                   company=COALESCE(NULLIF($3,''),company),
                   parser_version=$4, parse_revision=$5 WHERE id=$1""",
                doc_id, json.dumps(metadata, ensure_ascii=False), company, PARSER_VERSION, revision,
            )
            await conn.execute("DELETE FROM rag.disclosure_passages WHERE document_id=$1", doc_id)
            await conn.execute("DELETE FROM rag.disclosure_tables WHERE document_id=$1", doc_id)
        await conn.copy_records_to_table(
            "disclosure_tables", schema_name="rag",
            columns=("document_id", "ordinal", "section", "markdown", "location"),
            records=[
                (doc_id, i, table.section, markdown,
                 json.dumps(next((c.location for row in table.rows for c in row if c.location), {})))
                for i, table in enumerate(tables, 1) if (markdown := _markdown_table(table))
            ],
        )
        await conn.copy_records_to_table(
            "disclosure_values", schema_name="rag",
            columns=("document_id", "ordinal", "year", "metric", "payload"),
            records=[(doc_id, i, v["year"], v["metric"], json.dumps(v, ensure_ascii=False))
                     for i, v in enumerate(values, start=1)],
        )
        await conn.copy_records_to_table(
            "disclosure_passages", schema_name="rag",
            columns=("document_id", "ordinal", "text", "location"),
            records=[(doc_id, i, p.text, json.dumps(p.location)) for i, p in enumerate(passages, 1)
                     if p.text.strip() and not p.uncertain],
        )
        await sync_disclosure(conn, doc_id)
    store.invalidate_company_cache()
    return {
        "id": doc_id, "status": "imported" if inserted else "reparsed",
        "tables": len(tables), "values": len(values), "parser_version": PARSER_VERSION,
        "pending": [{"ordinal": i, "parse_revision": revision, "locator": _locator(v),
                     "parser_version": PARSER_VERSION,
                     **v["location"]}
                    for i, v in enumerate(values, 1)
                    if v["uncertain"] or not v["unit"] or not v["scope"]] + unresolved,
    }


def _locator(value: dict) -> dict:
    location = _position(value)
    return {**{name: value.get(name) for name in ("metric", "period", "scope", "prediction",
                                                 "restated", "fiscal_year_end")},
            "location": location}


def _position(value: dict) -> dict:
    return {key: val for key, val in value["location"].items() if key != "headers"}


async def _prepare_reparse(conn: Connection, doc_id: str, values: list[dict]) -> tuple[int, list[dict]]:
    revision = await conn.fetchval(
        "SELECT parse_revision FROM rag.disclosure_documents WHERE id=$1 FOR UPDATE", doc_id,
    )
    raw = await conn.fetch(
        "SELECT ordinal, payload FROM rag.disclosure_values WHERE document_id=$1 ORDER BY ordinal",
        doc_id,
    )
    before = [json.loads(r["payload"]) for r in raw]
    reviewed: dict[str, list[dict]] = {}
    reviewed_positions = set()
    for value in before:
        if value.get("reviewed") or value.get("recheck_required"):
            reviewed.setdefault(json.dumps(_locator(value), sort_keys=True), []).append(value)
            reviewed_positions.add(json.dumps(_position(value), sort_keys=True))
    locators = [json.dumps(_locator(v), sort_keys=True) for v in values]
    locator_counts = Counter(locators)
    new_positions = set()
    for value, locator in zip(values, locators):
        matches = reviewed.get(locator, [])
        # v10 HTML used "leaf lowercased-parent" as the metric. Accept that
        # spelling only at the identical original cell, period and scope.
        if (not matches and value.get("parent_metric")
                and value["location"].get("kind") == "html"):
            parent = value["parent_metric"].split(" > ")[-1].casefold()
            legacy = {**_locator(value), "metric": f"{value['metric']} {parent}"}
            matches = [m for m in reviewed.get(json.dumps(legacy, sort_keys=True), [])
                       if "parent_metric" not in m]
        position = json.dumps(_position(value), sort_keys=True)
        new_positions.add(position)
        if (len(matches) == 1 and matches[0].get("reviewed") and locator_counts[locator] == 1
                and value["unit"] in ("", matches[0]["unit"])
                and all(matches[0].get(key, value.get(key)) == value.get(key)
                        for key in ("parent_metric", "accounting_basis"))):
            for name in ("value", "unit", "uncertain", "reviewed"):
                value[name] = matches[0][name]
            value["uncertainty_kind"] = ""
        elif position in reviewed_positions:
            value.update(uncertain=True, recheck_required=True,
                         uncertainty_kind=value.get("uncertainty_kind") or "parse_incomplete")
    unresolved = [{"ordinal": row["ordinal"], "parse_revision": revision, "locator": _locator(old),
                   "reason": "新解析结果无法定位旧核验位置", **old["location"]}
                  for row, old in zip(raw, before)
                  if (old.get("reviewed") or old.get("recheck_required"))
                  and json.dumps(_position(old), sort_keys=True) not in new_positions]
    await _record(conn, doc_id, {"type": "reparse", "before": before, "after": values,
                                "before_ordinals": [r["ordinal"] for r in raw],
                                "before_revision": revision, "unresolved": unresolved})
    await conn.execute("DELETE FROM rag.disclosure_values WHERE document_id=$1", doc_id)
    return revision + 1, unresolved


async def apply_corrections(items: list[dict]) -> list[dict]:
    if not isinstance(items, list):
        raise TypeError("更正文件必须是 JSON 数组")
    results = []
    pool = store.get_pool()
    for item in items:
        if not isinstance(item, dict):
            results.append({"status": "failed", "reason": "更正项必须是 JSON 对象"})
            continue
        doc_id, ordinal = item.get("document_id"), item.get("ordinal")
        reason = item.get("reason")
        value, provided_unit = number_of(str(item.get("value", "")))
        if not (isinstance(doc_id, str) and re.fullmatch(r"[0-9a-f]{64}", doc_id)
                and type(ordinal) is int and 0 < ordinal <= 2147483647
                and isinstance(reason, str) and reason.strip() and value is not None):
            results.append({"status": "failed", "reason": "需要原件 ID、序号、读数及核验依据"})
            continue
        result = {"document_id": doc_id, "ordinal": ordinal}
        async with pool.acquire() as conn, conn.transaction():
            document = await conn.fetchrow(
                "SELECT parse_revision FROM rag.disclosure_documents WHERE id=$1 FOR UPDATE", doc_id,
            )
            matched = await _correction_target(conn, document, item)
            if matched is None:
                results.append({**result, "status": "failed",
                                "reason": "原格无法唯一确认，请使用最新待核验清单"})
                continue
            ordinal, before = matched
            unit = provided_unit or before["unit"]
            if not unit:
                results.append({**result, "status": "failed", "reason": "核验值缺少单位"})
                continue
            after = {**before, "value": value, "unit": unit, "uncertain": False,
                     "uncertainty_kind": "", "reviewed": True}
            after.pop("recheck_required", None)
            await _record(conn, doc_id, {
                "type": "correction", "ordinal": ordinal, "reason": reason.strip(),
                "before": before, "after": after,
            })
            await conn.execute(
                "UPDATE rag.disclosure_values SET payload=$3 WHERE document_id=$1 AND ordinal=$2",
                doc_id, ordinal, json.dumps(after, ensure_ascii=False),
            )
            await sync_disclosure(conn, doc_id)
            results.append({**result, "status": "corrected"})
        store.invalidate_company_cache()
    return results


async def _correction_target(
    conn: Connection, document: Record | None, item: dict,
) -> tuple[int, dict] | None:
    if document is None:
        return None
    doc_id, ordinal = item["document_id"], item["ordinal"]
    rows = await conn.fetch(
        "SELECT ordinal, payload FROM rag.disclosure_values WHERE document_id=$1", doc_id,
    )
    current = {r["ordinal"]: json.loads(r["payload"]) for r in rows}
    locator = item.get("locator")
    if locator is None:
        revision = item.get("parse_revision")
        candidates = []
        if ordinal in current and revision in (None, document["parse_revision"]):
            candidates.append(_locator(current[ordinal]))
        if revision != document["parse_revision"]:
            for record in await conn.fetch(
                """SELECT change FROM rag.disclosure_history
                   WHERE document_id=$1 AND change->>'type'='reparse'""", doc_id,
            ):
                snapshot = json.loads(record["change"])
                if revision is not None and revision != snapshot.get("before_revision"):
                    continue
                before = snapshot["before"]
                ordinals = snapshot.get("before_ordinals", range(1, len(before) + 1))
                candidates.extend(_locator(v) for i, v in zip(ordinals, before) if i == ordinal)
        if not candidates or any(key != candidates[0] for key in candidates):
            return None
        locator = candidates[0]
    matches = [(i, value) for i, value in current.items() if _locator(value) == locator]
    return matches[0] if len(matches) == 1 else None


async def _record(conn: Connection, doc_id: str, change: dict) -> None:
    await conn.execute(
        "INSERT INTO rag.disclosure_history (document_id, change) VALUES ($1,$2)",
        doc_id, json.dumps(change, ensure_ascii=False),
    )


async def revision_history(doc_id: str) -> list[dict]:
    rows = await store.get_pool().fetch(
        "SELECT change, recorded_at FROM rag.disclosure_history "
        "WHERE document_id=$1 ORDER BY revision", doc_id,
    )
    return [{**json.loads(r["change"]), "recorded_at": r["recorded_at"].isoformat()} for r in rows]


def _validate_metadata(metadata: dict) -> None:
    for key in ("company", "publisher", "report_date", "scope", "fiscal_year_end", "industry",
                "company_id", "document_type", "supersedes_document_id", "filing_date", "currency"):
        if key in metadata and not isinstance(metadata[key], str):
            raise TypeError(f"{key} 必须是文本")
    if "report_year" in metadata and (
        type(metadata["report_year"]) is not int or not 1900 <= metadata["report_year"] <= 2099
    ):
        raise ValueError("report_year 必须是四位年份")
    if metadata.get("currency") and metadata["currency"] not in MONEY_CODES:
        raise ValueError("不支持的披露币种")
    if metadata.get("filing_date"):
        date.fromisoformat(metadata["filing_date"])
    if metadata.get("report_date"):
        date.fromisoformat(metadata["report_date"])
    if metadata.get("fiscal_year_end"):
        if not re.fullmatch(r"\d{2}-\d{2}", metadata["fiscal_year_end"]):
            raise ValueError("fiscal_year_end 使用 MM-DD 格式")
        date.fromisoformat("2000-" + metadata["fiscal_year_end"])
    if metadata.get("scope") not in {None, "", "合并", "母公司", "single_entity"}:
        raise ValueError("scope 只能是合并、母公司或 single_entity")
    html_tables = metadata.get("html_tables", {})
    if not isinstance(html_tables, dict) or any(
        not re.fullmatch(r"[1-9][0-9]*", index)
        or not isinstance(info, dict)
        or set(info) - {"scope", "currency"}
        or info.get("scope", "") not in ("", "合并", "母公司", "single_entity")
        or info.get("currency", "") not in ("", *MONEY_CODES)
        for index, info in html_tables.items()
    ):
        raise ValueError("html_tables 按表序号配置，scope 为合并、母公司或 single_entity，currency 支持 CNY/USD/HKD/EUR/JPY/GBP/AUD")
    sheets = metadata.get("excel_sheets", {})
    if not isinstance(sheets, dict) or any(
        not name or not isinstance(info, dict) or set(info) != {"scope"}
        or info["scope"] not in ("合并", "母公司", "single_entity")
        for name, info in sheets.items()
    ):
        raise ValueError("excel_sheets 按原工作表名称配置，scope 为合并、母公司或 single_entity")
    aliases = metadata.get("aliases", [])
    if not isinstance(aliases, list) or not all(isinstance(a, str) and a for a in aliases):
        raise TypeError("aliases 必须是文本数组")
    groups = metadata.get("additive_groups", [])
    if not isinstance(groups, list) or not all(
        isinstance(group, list) and all(isinstance(g, str) for g in group) for group in groups
    ):
        raise TypeError("additive_groups 必须是互斥指标组的数组")


async def select_documents(
    question: str, document_id: str | None, *, as_of_date: date | None = None,
) -> list[dict]:
    pool = store.get_pool()
    if document_id:
        rows = await pool.fetch(
            """
            SELECT id, filename, company, metadata,
                   (SELECT default_scope FROM rag.documents WHERE disclosure_doc_id=selected.id) AS parsed_scope
            FROM rag.disclosure_documents AS selected
            WHERE id=$1 AND ($3::date IS NULL OR
                COALESCE(NULLIF(metadata->>'filing_date',''),NULLIF(metadata->>'report_date',''))::date <= $3)
            AND NOT EXISTS (
                SELECT 1 FROM rag.disclosure_documents AS other
                WHERE other.company <> '' AND lower(other.company) <> lower(selected.company)
                AND NOT (selected.company <> '' AND strpos(lower(selected.company), lower(other.company)) > 0)
                AND strpos(lower($2), lower(other.company)) > 0
            )
            """, document_id, question, as_of_date,
        )
    else:
        rows = await pool.fetch(
            """
            SELECT id, filename, company, metadata,
                   (SELECT default_scope FROM rag.documents WHERE disclosure_doc_id=selected.id) AS parsed_scope
            FROM rag.disclosure_documents AS selected
            WHERE ($2::date IS NULL OR
                COALESCE(NULLIF(metadata->>'filing_date',''),NULLIF(metadata->>'report_date',''))::date <= $2)
            AND ((company <> '' AND strpos(lower($1), lower(company)) > 0)
               OR strpos(lower($1), lower(filename)) > 0
               OR EXISTS (
                  SELECT 1 FROM jsonb_array_elements_text(
                      COALESCE(metadata->'aliases','[]'::jsonb)
                  ) AS name WHERE name <> '' AND strpos(lower($1), lower(name)) > 0
               ))
            ORDER BY filename, id
            """, question, as_of_date,
        )
        explicit = [r for r in rows if r["filename"].casefold() in question.casefold()]
        rows = explicit or rows
    return [{**r, "metadata": json.loads(r["metadata"])} for r in rows]


async def select_values(
    documents: list[dict], years: list[int], *, anchor_year: int | None = None,
    metric: str | None = None,
) -> list[dict]:
    rows = await store.get_pool().fetch(
        """
        SELECT v.document_id, v.ordinal, v.payload, d.parser_version, d.parse_revision
        FROM rag.disclosure_values AS v JOIN rag.disclosure_documents AS d ON d.id=v.document_id
        WHERE document_id=ANY($1::text[]) AND year=ANY($2::int[])
          AND ($4::text IS NULL OR lower(metric)=lower($4))
          AND ($3::int IS NULL OR EXISTS (
              SELECT 1 FROM rag.disclosure_values
              WHERE document_id=v.document_id AND year=$3
          ))
        ORDER BY document_id, ordinal
        """,
        [d["id"] for d in documents], years, anchor_year, metric,
    )
    lookup = {d["id"]: d for d in documents}
    legacy = {row["document_id"]: (row["parse_revision"], row["parser_version"]) for row in rows
              if _requires_original(lookup[row["document_id"]]["filename"], row["parser_version"])}
    native = {key: revision for key, revision in legacy.items()
              if Path(lookup[key]["filename"]).suffix.lower() in NATIVE_EXTENSIONS}
    checked = await _verify_legacy_originals(native) if native else {}
    values = []
    for row in rows:
        value = json.loads(row["payload"])
        if row["document_id"] in legacy:
            options = checked.get(row["document_id"], {})
            candidates = options.get(_legacy_key(value), [])
            if len(candidates) == 1 and _legacy_value_matches(value, candidates[0]):
                value["location"] = candidates[0]["location"]
                if candidates[0].get("period_kind"):
                    value["period_kind"] = candidates[0]["period_kind"]
            else:
                value["uncertain"] = True
        values.append({**value, "document": lookup[row["document_id"]], "ordinal": row["ordinal"]})
    return values


def _requires_original(filename: str, parser_version: int) -> bool:
    minimum = (_HTML_PERIOD_PARSER_VERSION if Path(filename).suffix.lower() in {".htm", ".html"}
               else _VALUE_PARSER_VERSION)
    return parser_version < minimum


def _legacy_key(value: dict) -> str:
    return json.dumps(_locator(value), sort_keys=True)


def _legacy_value_matches(saved: dict, current: dict) -> bool:
    if saved["raw"] != current["raw"]:
        return False
    if saved.get("reviewed"):
        return current["unit"] in {"", saved["unit"]}
    return (not current["uncertain"] and saved["unit"] == current["unit"]
            and saved["value"] == current["value"])


async def _verify_legacy_originals(revisions: dict[str, tuple[int, int]]) -> dict[str, dict[str, list[dict]]]:
    checked = {}
    pool = store.get_pool()
    for doc_id, (revision, parser_version) in revisions.items():
        document = await pool.fetchrow(
            """SELECT filename, metadata, original FROM rag.disclosure_documents
               WHERE id=$1 AND parse_revision=$2 AND parser_version=$3""",
            doc_id, revision, parser_version,
        )
        if document is None:
            continue
        try:
            checked[doc_id] = await asyncio.to_thread(_read_legacy_values, document)
        except Exception:  # noqa: BLE001 - 原件无法核实时保留待核验状态
            log.warning("disclosure.legacy_original_unavailable", extra={"context": {"document_id": doc_id}})
    return checked


def _read_legacy_values(document: Record) -> dict[str, list[dict]]:
    tables = parse(Path(document["filename"]), document["original"], native_only=True)
    values = {}
    for value in extract_values(tables, json.loads(document["metadata"])):
        values.setdefault(_legacy_key(value), []).append(value)
    return values


async def select_passages(document_ids: list[str], terms: list[str], cues: tuple[str, ...]) -> list[dict]:
    rows = await store.get_pool().fetch(
        """
        SELECT document_id, text, location FROM rag.disclosure_passages
        WHERE document_id=ANY($1::text[]) AND EXISTS (
            SELECT 1 FROM unnest($2::text[]) term WHERE strpos(lower(text), lower(term)) > 0
        ) AND EXISTS (
            SELECT 1 FROM unnest($3::text[]) cue WHERE strpos(lower(text), cue) > 0
        )
        ORDER BY document_id, ordinal LIMIT 80
        """,
        document_ids, terms, cues,
    )
    return [{**row, "location": json.loads(row["location"])} for row in rows]


async def original_document(document_id: str):
    return await store.get_pool().fetchrow(
        "SELECT filename, original FROM rag.disclosure_documents WHERE id=$1", document_id,
    )
