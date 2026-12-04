"""持久化导入的原件与披露值。与研报合成库共用 PostgreSQL。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections import Counter
from datetime import date
from pathlib import Path

from app.rag import store
from app.rag.documents.parsers import EXTENSIONS, parse
from app.rag.documents.tables import Cell, extract_values, number_of

PARSER_VERSION = 1

SCHEMA_SQL = """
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

_MAX_BYTES = 80 * 1024 * 1024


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
        try:
            result = await _import_original(original["original"], doc_id, original["filename"],
                                            {}, True)
        except Exception as exc:  # noqa: BLE001 - 每份原件保留独立结果
            result = {"id": doc_id, "status": "failed", "reason": type(exc).__name__}
        results.append({"file": original["filename"], **result})
    return results


async def _import_original(data: bytes, doc_id: str, filename: str, metadata: dict,
                           reparse: bool) -> dict:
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
        metadata = {**preserved, **metadata}
    _validate_metadata(metadata)
    passages: list[Cell] = []
    tables = await asyncio.to_thread(parse, path, data,
                                     external=metadata.get("external_vision") is True,
                                     passages=passages)
    company = metadata.get("company", "")
    if not company:
        # 仅识别文件名中连续且带“公司”后缀的主体。其他主体可通过清单明确提供。
        match = re.match(
            r"([^\W\d_]{2,40}?公司)"
            r"|([^\W\d_]{2,40}?)(?=20\d{2}|19\d{2}|年度报告|年报|财务报表)", path.stem,
        )
        company = next((value for value in match.groups() if value), "") if match else ""
    values = extract_values(tables, metadata)
    async with pool.acquire() as conn, conn.transaction():
        revision = 1
        inserted = await conn.fetchval(
            "INSERT INTO rag.disclosure_documents "
            "(id, filename, company, metadata, original, parser_version) "
            "VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT DO NOTHING RETURNING id",
            doc_id, filename, company, json.dumps(metadata, ensure_ascii=False), data, PARSER_VERSION,
        )
        if not inserted:
            if not reparse:
                return {"id": doc_id, "status": "skipped"}
            revision = await _prepare_reparse(conn, doc_id, values)
            await conn.execute(
                """UPDATE rag.disclosure_documents SET metadata=$2,
                   company=COALESCE(NULLIF($3,''),company),
                   parser_version=$4, parse_revision=$5 WHERE id=$1""",
                doc_id, json.dumps(metadata, ensure_ascii=False), company, PARSER_VERSION, revision,
            )
            await conn.execute("DELETE FROM rag.disclosure_passages WHERE document_id=$1", doc_id)
        await conn.executemany(
            "INSERT INTO rag.disclosure_values (document_id, ordinal, year, metric, payload) "
            "VALUES ($1,$2,$3,$4,$5)",
            [(doc_id, i, v["year"], v["metric"], json.dumps(v, ensure_ascii=False))
             for i, v in enumerate(values, start=1)],
        )
        await conn.executemany(
            "INSERT INTO rag.disclosure_passages (document_id, ordinal, text, location) "
            "VALUES ($1,$2,$3,$4)",
            [(doc_id, i, p.text, json.dumps(p.location)) for i, p in enumerate(passages, 1)
             if p.text.strip() and not p.uncertain],
        )
    return {
        "id": doc_id, "status": "imported" if inserted else "reparsed",
        "tables": len(tables), "values": len(values), "parser_version": PARSER_VERSION,
        "pending": [{"ordinal": i, "parse_revision": revision, "locator": _locator(v),
                     "parser_version": PARSER_VERSION,
                     **v["location"]}
                    for i, v in enumerate(values, 1)
                    if v["uncertain"] or not v["unit"] or not v["scope"]],
    }


def _locator(value: dict) -> dict:
    location = {key: val for key, val in value["location"].items() if key != "headers"}
    return {**{name: value.get(name) for name in ("metric", "period", "scope", "prediction",
                                                 "restated", "fiscal_year_end")},
            "location": location}


async def _prepare_reparse(conn, doc_id: str, values: list[dict]) -> int:
    revision = await conn.fetchval(
        "SELECT parse_revision FROM rag.disclosure_documents WHERE id=$1 FOR UPDATE", doc_id,
    )
    raw = await conn.fetch(
        "SELECT ordinal, payload FROM rag.disclosure_values WHERE document_id=$1 ORDER BY ordinal",
        doc_id,
    )
    before = [json.loads(r["payload"]) for r in raw]
    reviewed: dict[str, list[dict]] = {}
    for value in before:
        if value.get("reviewed"):
            reviewed.setdefault(json.dumps(_locator(value), sort_keys=True), []).append(value)
    locators = [json.dumps(_locator(v), sort_keys=True) for v in values]
    locator_counts = Counter(locators)
    for value, locator in zip(values, locators):
        matches = reviewed.get(locator, [])
        if (len(matches) == 1 and locator_counts[locator] == 1
                and value["unit"] in ("", matches[0]["unit"])):
            for name in ("value", "unit", "uncertain", "reviewed"):
                value[name] = matches[0][name]
        elif matches:
            value["uncertain"] = True
    await _record(conn, doc_id, {"type": "reparse", "before": before, "after": values,
                                "before_ordinals": [r["ordinal"] for r in raw],
                                "before_revision": revision})
    await conn.execute("DELETE FROM rag.disclosure_values WHERE document_id=$1", doc_id)
    return revision + 1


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
            after = {**before, "value": value, "unit": unit, "uncertain": False, "reviewed": True}
            await _record(conn, doc_id, {
                "type": "correction", "ordinal": ordinal, "reason": reason.strip(),
                "before": before, "after": after,
            })
            await conn.execute(
                "UPDATE rag.disclosure_values SET payload=$3 WHERE document_id=$1 AND ordinal=$2",
                doc_id, ordinal, json.dumps(after, ensure_ascii=False),
            )
            results.append({**result, "status": "corrected"})
    return results


async def _correction_target(conn, document, item: dict) -> tuple[int, dict] | None:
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


async def _record(conn, doc_id: str, change: dict) -> None:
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
    for key in ("company", "publisher", "report_date", "scope"):
        if key in metadata and not isinstance(metadata[key], str):
            raise TypeError(f"{key} 必须是文本")
    if metadata.get("report_date"):
        date.fromisoformat(metadata["report_date"])
    if metadata.get("scope") not in {None, "", "合并", "母公司"}:
        raise ValueError("scope 只能是合并或母公司")
    html_tables = metadata.get("html_tables", {})
    if not isinstance(html_tables, dict) or any(
        not re.fullmatch(r"[1-9][0-9]*", index)
        or not isinstance(info, dict)
        or set(info) - {"scope", "currency"}
        or info.get("scope", "") not in ("", "合并", "母公司")
        or info.get("currency", "") not in ("", "USD")
        for index, info in html_tables.items()
    ):
        raise ValueError("html_tables 按表序号配置，scope 为合并或母公司，currency 支持 USD")
    sheets = metadata.get("excel_sheets", {})
    if not isinstance(sheets, dict) or any(
        not name or not isinstance(info, dict) or set(info) != {"scope"}
        or info["scope"] not in ("合并", "母公司")
        for name, info in sheets.items()
    ):
        raise ValueError("excel_sheets 按原工作表名称配置，scope 为合并或母公司")
    aliases = metadata.get("aliases", [])
    if not isinstance(aliases, list) or not all(isinstance(a, str) and a for a in aliases):
        raise TypeError("aliases 必须是文本数组")
    groups = metadata.get("additive_groups", [])
    if not isinstance(groups, list) or not all(
        isinstance(group, list) and all(isinstance(g, str) for g in group) for group in groups
    ):
        raise TypeError("additive_groups 必须是互斥指标组的数组")


async def select_documents(question: str, document_id: str | None) -> list[dict]:
    pool = store.get_pool()
    if document_id:
        rows = await pool.fetch(
            """
            SELECT id, filename, company, metadata FROM rag.disclosure_documents AS selected
            WHERE id=$1 AND NOT EXISTS (
                SELECT 1 FROM rag.disclosure_documents AS other
                WHERE other.company <> '' AND other.company <> selected.company
                AND NOT (selected.company <> '' AND strpos(selected.company, other.company) > 0)
                AND strpos($2, other.company) > 0
            )
            """, document_id, question,
        )
    else:
        rows = await pool.fetch(
            """
            SELECT id, filename, company, metadata FROM rag.disclosure_documents
            WHERE (company <> '' AND strpos($1, company) > 0)
               OR strpos($1, filename) > 0
               OR EXISTS (
                  SELECT 1 FROM jsonb_array_elements_text(
                      COALESCE(metadata->'aliases','[]'::jsonb)
                  ) AS name WHERE name <> '' AND strpos($1, name) > 0
               )
            ORDER BY filename, id
            """, question,
        )
        explicit = [r for r in rows if r["filename"] in question]
        rows = explicit or rows
    return [{**r, "metadata": json.loads(r["metadata"])} for r in rows]


async def select_values(
    documents: list[dict], years: list[int], *, anchor_year: int | None = None,
    metric: str | None = None,
) -> list[dict]:
    rows = await store.get_pool().fetch(
        """
        SELECT v.document_id, v.ordinal, v.payload, d.parser_version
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
    values = []
    for row in rows:
        value = json.loads(row["payload"])
        if row["parser_version"] < PARSER_VERSION:
            value["uncertain"] = True
        values.append({**value, "document": lookup[row["document_id"]], "ordinal": row["ordinal"]})
    return values


async def select_passages(document_ids: list[str], terms: list[str]) -> list[dict]:
    rows = await store.get_pool().fetch(
        """
        SELECT document_id, text, location FROM rag.disclosure_passages
        WHERE document_id=ANY($1::text[]) AND EXISTS (
            SELECT 1 FROM unnest($2::text[]) term WHERE strpos(lower(text), lower(term)) > 0
        )
        ORDER BY document_id, ordinal LIMIT 80
        """,
        document_ids, terms,
    )
    return [{**row, "location": json.loads(row["location"])} for row in rows]


async def original_document(document_id: str):
    return await store.get_pool().fetchrow(
        "SELECT filename, original FROM rag.disclosure_documents WHERE id=$1", document_id,
    )
