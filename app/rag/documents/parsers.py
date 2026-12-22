"""面向目录入库的原件解析适配器。"""
from __future__ import annotations

import base64
import binascii
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from app.rag.documents.tables import (
    Cell,
    Table,
    apply_document_evidence,
    explanatory_table_text,
    html_unit_legend,
    statement_scope_heading,
)

if TYPE_CHECKING:
    from bs4 import Tag

EXTENSIONS = {".xlsx", ".xls", ".html", ".htm", ".pdf", ".docx", ".doc"}
NATIVE_EXTENSIONS = EXTENSIONS - {".doc", ".xls"}
_PERCENT_FORMAT = re.compile(r"^0(?:\.(0{1,12}))?%")
_MULTIPLE_FORMAT = re.compile(r'\(?-?0(?:\.(0{1,12}))? *(?:\\[xX×]|"[xX×]")(?:_\)|\))?')
_LEADING_CAUSE = re.compile(r"主要受|主要由于|主要因为|主要系|主要原因是|归因于")
_HTML_STATEMENT_HEADING = re.compile(
    r"(?:condensed\s+)?consolidated\s+(?:balance sheets?|statements?\s+of\s+"
    r"(?:income|operations|earnings|profit or loss|comprehensive income|financial position|cash flows?|changes in equity))"
    r"|(?:合并|合併|綜合|综合|母公司|本公司)(?:资产负债表|資產負債表|财务状况表|財務狀況表|利润表|利潤表|损益表|損益表|全面收益表|收益表|现金流量表|現金流量表)",
    re.IGNORECASE,
)
_CELL_CLEAN = str.maketrans({"\u00a0": " ", "\u200b": "", "\ufeff": ""})
_SEC_FORM = re.compile(r"form\s+10\s*[-–‑]\s*[kq](?:/a)?", re.IGNORECASE)
_USD_DECLARATION = re.compile(
    r"(?:\b(?:all (?:dollar )?amounts|financial statements|figures|dollar amounts)"
    r"\s+(?:are |have been )?(?:(?:expressed|presented|reported|stated|shown) )?in\s+"
    r"|(?:reporting|presentation) currency (?:is |:\s*)?(?:the )?|^)"
    r"(?:u\.?s\.? dollars?|USD)\b(?=$|[.,;]|\s+(?:unless|except))", re.IGNORECASE,
)
_NON_USD = re.compile(
    r"\b(?:CAD|AUD|NZD|HKD|EUR|GBP|CNY|RMB|JPY|SGD|euros?|"
    r"(?:Canadian|Australian|Singapore|Hong Kong|New Zealand) dollars?)\b|(?:HK|CA|AU|C|A)\$|[€£¥]",
    re.IGNORECASE,
)


def _clean_cell(text: str) -> str:
    return " ".join(re.sub(r"\u00ad\s*", "", text).translate(_CELL_CLEAN).split())
_HTML_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_HTML_BLOCKS = ("div", "p", "li", "table", *_HTML_HEADINGS)
_HTML_NONCONTENT = {"nav", "aside", "footer", "script", "style", "template", "noscript"}
_HTML_HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
                                re.IGNORECASE)


@dataclass
class _ParagraphContext:
    heading: Cell | None = None
    previous: Cell | None = None

    def passage(self, paragraph: Cell) -> Cell:
        location = dict(paragraph.location)
        text = paragraph.text
        if self.heading is not None:
            location["heading"] = {**self.heading.location, "text": self.heading.text}
        if self.previous is not None and _LEADING_CAUSE.match(text.lstrip()):
            location["preceding"] = self.previous.location
            text = f"{self.previous.text}\n{text}"
        self.previous = paragraph
        return Cell(text, location)


def parse(path: Path, data: bytes, *, external: bool = False, native_only: bool = False,
          passages: list[Cell] | None = None) -> list[Table]:
    passages = [] if passages is None else passages
    extension = path.suffix.lower()
    if native_only and extension not in NATIVE_EXTENSIONS:
        return []
    if extension in {".doc", ".xls"}:
        data = _convert(data, extension)
        extension += "x"
    if extension == ".pdf":
        from app.rag.documents.pdf import parse_pdf

        return parse_pdf(data, external=external, native_only=native_only, passages=passages)
    if extension in {".html", ".htm"}:
        return _html(data, external=external, native_only=native_only, passages=passages)
    if extension == ".docx":
        return _docx(data, external=external, native_only=native_only, passages=passages)
    return _xlsx(data, external=external, native_only=native_only, passages=passages)


def _table_passages(rows: list[list[Cell]], passages: list[Cell]) -> None:
    seen = set()
    for row in rows:
        for cell in row:
            if cell.uncertain or id(cell) in seen or not explanatory_table_text(cell.text):
                continue
            seen.add(id(cell))
            label = row[0]
            location = {**cell.location, "chunk_kind": "table"}
            text = cell.text
            if label is not cell and label.text and not label.uncertain:
                text = f"{label.text} {text}"
                location["headers"] = [label.location]
            passages.append(Cell(text, location))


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


def _docx(data: bytes, *, external: bool, native_only: bool, passages: list[Cell]) -> list[Table]:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    from app.rag.documents.vision import image_tables

    original = Document(BytesIO(data))
    section = ""
    context = []
    tables = []
    narrative = _ParagraphContext()
    blocks = []
    chapter = None
    table_index = image_index = 0
    for block_index, block in enumerate(original.iter_inner_content(), 1):
        element = block._p if isinstance(block, Paragraph) else block._tbl
        figures = []
        for drawing in ([] if native_only else element.xpath(".//a:blip")):
            image_index += 1
            embedded = drawing.get(qn("r:embed"))
            part = original.part.related_parts.get(embedded)
            if part:
                figures.append((part.blob, {"kind": "word", "image": image_index,
                                           "paragraph": block_index}))
        if isinstance(block, Paragraph):
            paragraph = Cell(block.text, {"kind": "word", "paragraph": block_index})
            blocks.append(paragraph)
            chapter = statement_scope_heading(paragraph, chapter)
            if block.style and block.style.name.startswith("Heading"):
                section = block.text
                context = []
                narrative = _ParagraphContext(heading=paragraph)
            elif block.text:
                passages.append(narrative.passage(paragraph))
            if block.text:
                context.append(paragraph)
            for image, location in figures:
                tables.extend(image_tables(image, location, section, context, external=external))
            continue
        narrative.previous = None
        table_index += 1
        anchors = {}
        rows = []
        for r, row in enumerate(block.rows, 1):
            cells = [Cell("", {}) for _ in range(row.grid_cols_before)]
            for c, item in enumerate(row.cells, row.grid_cols_before + 1):
                if item._tc not in anchors:
                    anchors[item._tc] = Cell(
                        _clean_cell(item.text),
                        {"kind": "word", "table": table_index, "row": r, "column": c},
                        indent=float(item.paragraphs[0].paragraph_format.left_indent or 0)
                        if item.paragraphs else 0,
                    )
                cells.append(anchors[item._tc])
            rows.append(cells)
        _table_passages(rows, passages)
        tables.append(Table(section, rows, context, chapter_scope=chapter))
        for image, location in figures:
            tables.extend(image_tables(image, location, section, context, external=external))
        context = []
    apply_document_evidence(tables, blocks)
    return tables


def _html_visible(node: Tag) -> bool:
    return not any(
        tag.name in _HTML_NONCONTENT or tag.has_attr("hidden") or tag.get("aria-hidden") == "true"
        or _HTML_HIDDEN_STYLE.search(tag.get("style", ""))
        for tag in (node, *node.parents)
    )


def _html_text(node: Tag) -> str:
    visible = (str(part) for part in node.strings if part.parent is not None and _html_visible(part.parent))
    text = " ".join(" ".join(visible).split())
    return re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", text)


def _html_block_location(node: Tag, block: int) -> dict:
    path = []
    for tag in (node, *node.parents):
        if tag.name == "[document]":
            break
        ordinal = 1 + sum(previous.name == tag.name for previous in tag.previous_siblings
                          if hasattr(previous, "name"))
        name = tag.name.replace(":", r"\:")
        path.append(f"{name}:nth-of-type({ordinal})")
    return {"kind": "html", "block": block, "selector": " > ".join(reversed(path))}


def _html_narrative_heading(node: Tag, text: str) -> bool:
    if node.get("role") == "heading":
        return True
    if len(text) > 80 or re.search(r"[。.!！？?]", text):
        return False
    bold = node.find(["b", "strong"])
    return bold is not None and _html_text(bold) == text


def _apply_usd_evidence(tables: list[Table], blocks: list[Cell]) -> None:
    form = next((c for c in blocks if _SEC_FORM.fullmatch(c.text)), None)
    declaration = next((c for c in blocks if _USD_DECLARATION.search(c.text)), None)
    if not (form or declaration) or any(
        _NON_USD.search(c.text) and re.search(
            r"reporting currency|presentation currency|(?:all amounts|financial statements).{0,40}\bin\b",
            c.text, re.IGNORECASE,
        ) for c in blocks
    ):
        return
    for table in tables:
        if table.html_index is None:
            continue
        cells = [*table.context, *(c for row in table.rows for c in row if c.text)]
        if any(_NON_USD.search(c.text) for c in cells):
            continue
        if declaration:
            table.usd_evidence = [declaration]
        elif form:
            # A form identifies the jurisdiction, not a scale or even a currency.
            # Require a dollar marker on this table in addition to the cover.
            marker = next((c for c in cells if re.search(
                r"^(?:\(?\s*)?(?:US)?\$|(?:thousands|millions|billions) of dollars\b", c.text, re.IGNORECASE,
            )), None)
            if marker:
                table.usd_evidence = [form, marker]


def _html(data: bytes, *, external: bool, native_only: bool, passages: list[Cell]) -> list[Table]:
    from bs4 import BeautifulSoup

    from app.rag.documents.vision import image_tables

    try:
        raw = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raw = data
    soup = BeautifulSoup(raw, "html.parser")
    tables = []
    blocks: list[Cell] = []
    section = ""
    narrative = _ParagraphContext()
    context = []
    ordinal = image_index = index = 0
    inferred_heading = False
    heading_parent = None
    previous_parent = None

    def start_narrative(heading: Cell | None = None, parent: Tag | None = None) -> None:
        nonlocal narrative, heading_parent, previous_parent
        narrative = _ParagraphContext(heading=heading)
        heading_parent = parent
        previous_parent = None

    def append_passage(node: Tag, paragraph: Cell) -> None:
        nonlocal previous_parent
        if heading_parent is not None and all(parent is not heading_parent for parent in node.parents):
            start_narrative()
        if node.parent is not previous_parent:
            narrative.previous = None
        passages.append(narrative.passage(paragraph))
        previous_parent = node.parent

    chapter = None
    for node in soup.select(",".join((*_HTML_BLOCKS, "img"))):
        if node.name in {"div", "li"}:
            if node.find_parent("table") or node.find(_HTML_BLOCKS) or not _html_visible(node):
                continue
            text = _html_text(node)
            if not text:
                continue
            index += 1
            block = Cell(text, _html_block_location(node, index))
            blocks.append(block)
            chapter = statement_scope_heading(block, chapter)
            if node.name == "div" and _HTML_STATEMENT_HEADING.fullmatch(text):
                section = text
                start_narrative(block, node.parent)
                context = [block]
                inferred_heading = True
            elif node.name == "div" and html_unit_legend(text):
                context.append(block)
            elif _html_narrative_heading(node, text):
                start_narrative(block, node.parent)
            else:
                append_passage(node, block)
            continue
        index += 1
        if node.name == "img":
            if native_only:
                continue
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
        if node.name in _HTML_HEADINGS:
            if not _html_visible(node):
                continue
            section = _html_text(node)
            heading = Cell(section, _html_block_location(node, index))
            blocks.append(heading)
            chapter = statement_scope_heading(heading, chapter)
            start_narrative(heading, node.parent)
            context = [heading]
            inferred_heading = False
            continue
        if node.name == "p":
            if not _html_visible(node):
                continue
            paragraph = Cell(_html_text(node), _html_block_location(node, index))
            blocks.append(paragraph)
            chapter = statement_scope_heading(paragraph, chapter)
            context.append(paragraph)
            if _html_narrative_heading(node, paragraph.text):
                start_narrative(paragraph, node.parent)
            elif paragraph.text:
                append_passage(node, paragraph)
            continue
        narrative.previous = None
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
                if col == 1:
                    style = ";".join([tag.get("style", ""), tr.get("style", ""),
                                      *(e.get("style", "") for e in tag.find_all(style=True))])
                    indent = re.search(r"(?:padding-left|margin-left|text-indent)\s*:\s*([\d.]+)", style, re.IGNORECASE)
                    cell.indent = float(indent[1]) if indent and re.fullmatch(r"\d+(?:\.\d+)?", indent[1]) else (
                        len(tag.text) - len(tag.text.lstrip("\xa0"))
                    )
                    cell.bold = bool(tag.find(["b", "strong"]) or re.search(
                        r"font-weight\s*:\s*(?:bold|[6-9]00)", style, re.IGNORECASE,
                    ))
                for rr in range(r, r + _span(tag.get("rowspan"))):
                    for cc in range(col, col + _span(tag.get("colspan"))):
                        grid[(rr, cc)] = cell
                col += _span(tag.get("colspan"))
            width = max((c for rr, c in grid if rr == r), default=0)
            rows.append([grid.get((r, c), Cell("", {})) for c in range(1, width + 1)])
        if _html_visible(node):
            _table_passages(rows, passages)
        tables.append(Table(table_section, rows, context, html_index=ordinal, chapter_scope=chapter))
        context = []
        # SEC filings sometimes place the statement heading in a one-cell
        # layout table. Preserve its original coordinates and consume it once.
        unique = {id(c): c for row in rows for c in row if c.text}
        if len(unique) == 1 and _html_visible(node):
            title = next(iter(unique.values()))
            if _HTML_STATEMENT_HEADING.fullmatch(_clean_cell(title.text)):
                section = title.text
                context = [title]
                inferred_heading = True
                continue
        if inferred_heading:
            section = ""
            start_narrative()
            inferred_heading = False
    _apply_usd_evidence(tables, blocks)
    apply_document_evidence(tables, blocks)
    return tables


def _span(raw: str | None) -> int:
    return min(max(int(raw), 1), 100) if raw and raw.isdecimal() and len(raw) <= 3 else 1


def _display_multiple(value: float, number_format: str) -> str | None:
    sections = number_format.split(";")
    formats = [_MULTIPLE_FORMAT.fullmatch(section.strip()) for section in sections[:3]]
    if not any(formats):
        return None
    index = 1 if value < 0 and len(formats) > 1 else 2 if value == 0 and len(formats) > 2 else 0
    precision = formats[index]
    if not precision:
        return "—倍"
    number = Decimal(str(value))
    if not number.is_finite() or abs(number) >= 10**12:
        return "—倍"
    step = Decimal(1).scaleb(-len(precision[1] or ""))
    return f"{number.quantize(step, rounding=ROUND_HALF_UP):f}倍"


def _xlsx(data: bytes, *, external: bool, native_only: bool, passages: list[Cell]) -> list[Table]:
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
                    cell = (
                        _clean_cell(str(value))
                        if value is not None else ("公式结果缺失" if uncertain else "")
                    )
                    if type(value) in {int, float}:
                        if "%" in anchor.number_format:
                            percentage = Decimal(str(value)) * 100
                            precision = _PERCENT_FORMAT.match(anchor.number_format)
                            if precision and abs(percentage) < 10**12:
                                step = Decimal(1).scaleb(-len(precision[1] or ""))
                                percentage = percentage.quantize(step, rounding=ROUND_HALF_UP)
                            cell = f"{percentage:f}%"
                        else:
                            cell = _display_multiple(value, anchor.number_format) or cell
                    cells.append(Cell(cell, {
                        "kind": "excel", "sheet": sheet.title, "cell": anchor.coordinate,
                    }, indent=float(anchor.alignment.indent or 0),
                        uncertainty_kind="ocr_uncertain" if uncertain else ""))
                    if (isinstance(value, str) and anchor.data_type != "f" and len(value) >= 12
                            and source.coordinate == anchor.coordinate):
                        passages.append(Cell(cell, {**cells[-1].location, "chunk_kind": "table"}))
                if any(c.text for c in cells):
                    rows.append(cells)
            tables.append(Table(sheet.title, rows, is_worksheet=True))
            if native_only:
                continue
            context = [c for row in rows[:5] for c in row if c.text]
            for index, image in enumerate(sheet._images, 1):
                origin = {"kind": "excel", "sheet": sheet.title, "image": index}
                tables.extend(image_tables(
                    image._data(), origin, sheet.title, context, external=external,
                ))
    finally:
        original.close()
        cached.close()
    apply_document_evidence(tables, [
        c for t in tables for row in t.rows if sum(bool(c.text) for c in row) == 1
        for c in row if c.text
    ])
    return tables
