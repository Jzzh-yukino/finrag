"""面向目录入库的原件解析适配器。"""
from __future__ import annotations

import base64
import binascii
import os
import re
import shutil
import subprocess
import tempfile
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from pathlib import Path

from app.rag.documents.tables import Cell, Table

EXTENSIONS = {".xlsx", ".xls", ".html", ".htm", ".pdf", ".docx", ".doc"}
_PERCENT_FORMAT = re.compile(r"^0(?:\.(0{1,12}))?%")


def parse(path: Path, data: bytes, *, external: bool = False,
          passages: list[Cell] | None = None) -> list[Table]:
    passages = [] if passages is None else passages
    extension = path.suffix.lower()
    if extension in {".doc", ".xls"}:
        data = _convert(data, extension)
        extension += "x"
    if extension == ".pdf":
        from app.rag.documents.pdf import parse_pdf

        return parse_pdf(data, external=external, passages=passages)
    if extension in {".html", ".htm"}:
        return _html(data, external=external, passages=passages)
    if extension == ".docx":
        return _docx(data, external=external, passages=passages)
    return _xlsx(data, external=external, passages=passages)


def _convert(data: bytes, extension: str) -> bytes:
    executable = os.environ.get("FINRAG_SOFFICE") or shutil.which("soffice")
    if not executable:
        raise ValueError("旧版 Office 转换需要本地 LibreOffice（FINRAG_SOFFICE）")
    with tempfile.TemporaryDirectory(prefix="finrag-office-") as directory:
        work = Path(directory)
        profile = work / "profile"
        (profile / "user").mkdir(parents=True)
        # 单次转换使用独立配置，设置最高宏安全级别。
        (profile / "user" / "registrymodifications.xcu").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
            '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
            '</item></oor:items>',
            encoding="utf-8",
        )
        source = work / f"original{extension}"
        source.write_bytes(data)
        target = extension[1:] + "x"
        try:
            result = subprocess.run(
                [executable, f"-env:UserInstallation={profile.as_uri()}", "--headless",
                 "--convert-to", target, "--outdir", str(work), str(source)],
                capture_output=True, timeout=60, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("本地 Office 转换器不可用或超时") from exc
        output = work / f"original.{target}"
        if result.returncode != 0 or not output.is_file():
            raise ValueError(f"LibreOffice 无法转换 {extension} 原件")
        return output.read_bytes()


def _docx(data: bytes, *, external: bool, passages: list[Cell]) -> list[Table]:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    from app.rag.documents.vision import image_tables

    original = Document(BytesIO(data))
    section = ""
    context = []
    tables = []
    table_index = image_index = 0
    for block_index, block in enumerate(original.iter_inner_content(), 1):
        element = block._p if isinstance(block, Paragraph) else block._tbl
        figures = []
        for drawing in element.xpath(".//a:blip"):
            image_index += 1
            embedded = drawing.get(qn("r:embed"))
            part = original.part.related_parts.get(embedded)
            if part:
                figures.append((part.blob, {"kind": "word", "image": image_index,
                                           "paragraph": block_index}))
        if isinstance(block, Paragraph):
            if block.style and block.style.name.startswith("Heading"):
                section = block.text
                context = []
            if block.text:
                context.append(Cell(block.text, {"kind": "word", "paragraph": block_index}))
                passages.append(context[-1])
            for image, location in figures:
                tables.extend(image_tables(image, location, section, context, external=external))
            continue
        table_index += 1
        anchors = {}
        rows = []
        for r, row in enumerate(block.rows, 1):
            cells = [Cell("", {}) for _ in range(row.grid_cols_before)]
            for c, item in enumerate(row.cells, row.grid_cols_before + 1):
                if item._tc not in anchors:
                    anchors[item._tc] = Cell(item.text.strip(), {
                        "kind": "word", "table": table_index, "row": r, "column": c,
                    })
                cells.append(anchors[item._tc])
            rows.append(cells)
        tables.append(Table(section, rows, context))
        for image, location in figures:
            tables.extend(image_tables(image, location, section, context, external=external))
        context = []
    return tables


def _html(data: bytes, *, external: bool, passages: list[Cell]) -> list[Table]:
    from bs4 import BeautifulSoup

    from app.rag.documents.vision import image_tables

    try:
        raw = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raw = data
    soup = BeautifulSoup(raw, "html.parser")
    tables = []
    section = ""
    context = []
    ordinal = image_index = 0
    for index, node in enumerate(soup.select("h1,h2,h3,h4,h5,h6,p,table,img"), 1):
        if node.name == "img":
            image_index += 1
            source = node.get("src", "")
            header, _, content = source.partition(",")
            if header.startswith("data:image/") and header.endswith(";base64"):
                try:
                    image = base64.b64decode(content, validate=True)
                except binascii.Error:
                    continue
                origin = {"kind": "html", "image": image_index, "block": index}
                tables.extend(image_tables(image, origin, section, context, external=external))
            continue
        if node.find_parent("table"):
            continue
        if node.name.startswith("h"):
            section = node.get_text(" ", strip=True)
            context = [Cell(section, {"kind": "html", "block": index})]
            continue
        if node.name == "p":
            context.append(Cell(node.get_text(" ", strip=True), {"kind": "html", "block": index}))
            passages.append(context[-1])
            continue
        ordinal += 1
        caption = node.find("caption", recursive=False)
        table_section = caption.get_text(" ", strip=True) if caption else section
        grid = {}
        rows = []
        for r, tr in enumerate(node.find_all("tr"), 1):
            if tr.find_parent("table") is not node:
                continue
            col = 1
            for tag in tr.find_all(["td", "th"], recursive=False):
                while (r, col) in grid:
                    col += 1
                cell = Cell(tag.get_text(" ", strip=True), {
                    "kind": "html", "table": ordinal, "row": r, "column": col,
                })
                for rr in range(r, r + _span(tag.get("rowspan"))):
                    for cc in range(col, col + _span(tag.get("colspan"))):
                        grid[(rr, cc)] = cell
                col += _span(tag.get("colspan"))
            width = max((c for rr, c in grid if rr == r), default=0)
            rows.append([grid.get((r, c), Cell("", {})) for c in range(1, width + 1)])
        tables.append(Table(table_section, rows, context, html_index=ordinal))
        context = []
    return tables


def _span(raw: str | None) -> int:
    return min(max(int(raw), 1), 100) if raw and raw.isdecimal() and len(raw) <= 3 else 1


def _xlsx(data: bytes, *, external: bool, passages: list[Cell]) -> list[Table]:
    from openpyxl import load_workbook

    from app.rag.documents.vision import image_tables

    original = load_workbook(BytesIO(data), data_only=False, keep_links=False)
    cached = load_workbook(BytesIO(data), data_only=True, keep_links=False)
    tables = []
    try:
        for sheet in original:
            sheet_cached = cached[sheet.title]
            if sheet.max_row * sheet.max_column > 2_000_000:
                raise ValueError(f"工作表 {sheet.title} 超过可解析的单元格范围")
            merged = {
                (r, c): sheet.cell(region.min_row, region.min_col)
                for region in sheet.merged_cells.ranges
                for r in range(region.min_row, region.max_row + 1)
                for c in range(region.min_col, region.max_col + 1)
            }
            rows = []
            for row in sheet.iter_rows():
                cells = []
                for source in row:
                    anchor = merged.get((source.row, source.column), source)
                    value = sheet_cached[anchor.coordinate].value
                    uncertain = anchor.data_type == "f" and value is None
                    cell = str(value) if value is not None else ("公式结果缺失" if uncertain else "")
                    if type(value) in {int, float} and "%" in anchor.number_format:
                        percentage = Decimal(str(value)) * 100
                        precision = _PERCENT_FORMAT.match(anchor.number_format)
                        if precision and abs(percentage) < 10**12:
                            step = Decimal(1).scaleb(-len(precision[1] or ""))
                            percentage = percentage.quantize(step, rounding=ROUND_HALF_UP)
                        cell = f"{percentage:f}%"
                    cells.append(Cell(cell, {
                        "kind": "excel", "sheet": sheet.title, "cell": anchor.coordinate,
                    }, uncertain))
                    if (isinstance(value, str) and anchor.data_type != "f" and len(value) >= 12
                            and source.coordinate == anchor.coordinate):
                        passages.append(cells[-1])
                if any(c.text for c in cells):
                    rows.append(cells)
            tables.append(Table(sheet.title, rows, is_worksheet=True))
            context = [c for row in rows[:5] for c in row if c.text]
            for index, image in enumerate(sheet._images, 1):
                origin = {"kind": "excel", "sheet": sheet.title, "image": index}
                tables.extend(image_tables(
                    image._data(), origin, sheet.title, context, external=external,
                ))
    finally:
        original.close()
        cached.close()
    return tables
