"""Read native PDF tables and recover scan layouts without flattening coordinates."""
from __future__ import annotations

import re
from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING

from app.core.config import get_settings
from app.rag.documents.tables import (
    SCOPES,
    Cell,
    Table,
    apply_document_evidence,
    html_unit_legend,
    is_note_boundary,
    number_of,
    period_headers,
    scope_of,
    statement_scope_heading,
    unit_in_legend,
)
from app.rag.documents.vision import (
    CONTINUED,
    chart_values,
    layout,
    line_groups,
    printed_values,
    read_heading_without_red,
    read_image,
)

if TYPE_CHECKING:
    from pdfplumber.page import Page

_STATEMENT_TITLE = re.compile(
    r"(?:合并|合併|母公司|本公司|(?:簡明|简明)?(?:綜合|综合))?"
    r"(?:资产负债表|資產負債表|财务状况表|財務狀況表|利润表|利潤表|损益表|損益表|"
    r"全面收益表|收益表|现金流量表|現金流量表|所有者权益变动表|權益變動表|权益变动表)"
    r"|(?:condensed\s+)?(?:(?:consolidated|parent company)\s+)?"
    r"(?:income statement|statement of (?:income|profit or loss|comprehensive income|"
    r"financial position|cash flows?|changes in equity)|balance sheet|cash flow statement)",
    re.IGNORECASE,
)
_CONTINUATION_SUFFIX = re.compile(
    r"(?:[（(]\s*(?:续|續|continued)\s*[）)]|\s+continued)$",
    re.IGNORECASE,
)
_PAGE_COUNTER = re.compile(r"([1-9]\d*)[/／]([1-9]\d*)")


def _match_statement_title(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    base = _CONTINUATION_SUFFIX.sub("", cleaned).strip()
    return cleaned if _STATEMENT_TITLE.fullmatch(base) else ""


def _row_top(row: list[Cell]) -> float | None:
    return next((c.location["bbox"][1] for c in row if c.location.get("bbox")), None)
_CAUSE_LINE = re.compile(r"主要受|主要由于|主要因为|主要系|主要原因是|归因于")
_MOVEMENT = re.compile(r"下降|下滑|减少|增长|上升|增加")
_SECTION_UNIT_DECLARATION = re.compile(
    r"除特别[注说]明外|除特別[註說]明外|若未特别注明|若未特別註明|未特别说明|未特別說明"
    r"|财务附注中?报表的?单位|財務附註中?報表的?單位|财务报表的?单位|財務報表的?單位"
    r"|unless otherwise (?:stated|noted|specified)",
    re.IGNORECASE,
)
_FINANCIAL_CHAPTER = re.compile(
    r"财务报告|財務報告|财务报表|財務報表|审计报告|審計報告|财务附注|財務附註|报表附注|報表附註"
    r"|financial\s+(?:statements?|reports?)|notes\s+to\s+(?:the\s+)?(?:consolidated\s+)?financial\s+statements?",
    re.IGNORECASE,
)
_TOP_CHAPTER = re.compile(
    r"^\s*(?:第[一二三四五六七八九十百]+[节章节篇]|section\s+[ivx0-9]+\b|chapter\s+[ivx0-9]+\b)",
    re.IGNORECASE,
)
_TOC_LINE = re.compile(r"(?:…{1,}|[.·]{3,})\s*\d+\s*$")


def _page_text_lines(words: list[Cell], origin: dict) -> list[Cell]:
    lines = []
    for group in line_groups(words):
        if not group or any(w.uncertain for w in group):
            continue
        boxes = [w.location["bbox"] for w in group]
        bbox = [min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes)]
        text = " ".join(w.text for w in group).strip()
        if text:
            lines.append(Cell(text, {**origin, "bbox": bbox}))
    return lines


def _update_section_unit(lines: list[Cell], current: Cell | None) -> Cell | None:
    """Track a section-wide unit declaration across pages, resetting on non-financial chapters."""
    for line in lines:
        text = line.text.strip()
        if len(text) <= 60 and _TOP_CHAPTER.match(text) and not _TOC_LINE.search(text):
            if not _FINANCIAL_CHAPTER.search(text):
                current = None
            continue
        if _SECTION_UNIT_DECLARATION.search(text) and unit_in_legend(text):
            current = line
    return current


def _is_multi_column_native(rows: list[list[Cell]]) -> bool:
    """Reject single-column boxes produced when PDF shading wraps only the current-year column."""
    return any(sum(1 for c in row if c.location.get("bbox")) >= 2 for row in rows)


@dataclass
class _NativeTail:
    table: Table
    page: Page
    bottom: float
    grid: list[tuple[float, float]]


def parse_pdf(data: bytes, *, external: bool = False, native_only: bool = False,
              passages: list[Cell] | None = None) -> list[Table]:
    import pdfplumber

    tables = []
    scan: Table | None = None
    anchors: list[float] | None = None
    native_tail: _NativeTail | None = None
    last_native_unit: tuple[int, int, Cell] | None = None  # (page_number, col_count, unit_cell)
    section_unit: Cell | None = None
    chapter = None
    blocks = []
    with pdfplumber.open(BytesIO(data)) as pdf:
        for page in pdf.pages:
            origin = {"kind": "pdf", "page": page.page_number}
            words = _words(page, origin)
            lines = _page_text_lines(words, origin)
            blocks.extend(lines)
            section_unit = _update_section_unit(lines, section_unit)
            page_chapter = chapter
            for line in lines:
                chapter = statement_scope_heading(line, chapter)
            inherited = [section_unit] if section_unit is not None and not section_unit.uncertain else []
            raw_native = page.find_tables() if page.chars else []
            native = []
            for tab in raw_native:
                rows = [
                    [Cell(value or "", {**origin, "bbox": list(box)}) if box else Cell("", {})
                     for value, box in zip(values, row.cells)]
                    for values, row in zip(tab.extract(), tab.rows)
                ]
                for row in rows:
                    if row and (box := row[0].location.get("bbox")):
                        row[0].indent = min(
                            (w.location["bbox"][0] - box[0] for w in words
                             if box[0] <= w.location["bbox"][0] < box[2]
                             and box[1] <= w.location["bbox"][1] < box[3]), default=0,
                        )
                if _is_multi_column_native(rows):
                    native.append((tab, rows))
            if native:
                scan, anchors = None, None
                previous_bottom = 0.0
                for tab, rows in native:
                    top = tab.bbox[1]
                    for line in lines:
                        if previous_bottom <= line.location["bbox"][1] < top:
                            page_chapter = statement_scope_heading(line, page_chapter)
                    above = page.filter(
                        lambda obj, edge=top, floor=previous_bottom:
                        obj.get("bottom", edge) <= edge and obj.get("top", floor) >= floor
                    )
                    text_above = above.extract_text() or ""
                    contexts, _ = layout(_words(above, origin))
                    context = [
                        c for r in contexts for c in r
                        if c.text and (html_unit_legend(c.text) or SCOPES.search(c.text)
                                       or is_note_boundary(c.text))
                    ]
                    title = next(
                        (matched for line in text_above.splitlines()
                         if (matched := _match_statement_title(line))),
                        "",
                    )
                    # Record the latest explicit unit cell above this table for same-width continuations.
                    col_count = max((len(r) for r in rows), default=0)
                    unit_cells = [c for c in context if unit_in_legend(c.text)]
                    if unit_cells:
                        last_native_unit = (page.page_number, col_count, unit_cells[-1])
                    elif (last_native_unit is not None
                          and last_native_unit[0] in {page.page_number, page.page_number - 1}
                          and last_native_unit[1] == col_count
                          and not title):
                        context.insert(0, last_native_unit[2])
                        last_native_unit = (page.page_number, col_count, last_native_unit[2])
                    elif title:
                        last_native_unit = None
                    if native_tail and not previous_bottom and not title:
                        rows = _join_correction_prefix(native_tail, page, top, text_above, rows)
                        if not rows:
                            native_tail = None
                            previous_bottom = tab.bbox[3]
                            continue
                    aligned = _continue_native(
                        native_tail, page, top, text_above, rows,
                    ) if not previous_bottom and not title else []
                    if aligned and native_tail:
                        table = native_tail.table
                        table.rows.extend(aligned)
                        grid = native_tail.grid
                    else:
                        section = title or next(
                            (c.text for c in reversed(context) if SCOPES.search(c.text)), "",
                        )
                        table = Table(section, rows, context[-6:], inherited_context=inherited,
                                      chapter_scope=page_chapter)
                        tables.append(table)
                        header = next((row for row in rows if period_headers(row)), [])
                        grid = [span for cell in header if (span := _x_span(cell))]
                        if len(grid) != len(header):
                            grid = []
                    previous_bottom = tab.bbox[3]
                    native_tail = _NativeTail(table, page, previous_bottom, grid)
            scan_raster = None
            if native_only and not words:
                scan, anchors, native_tail = None, None, None
                continue
            if not words:
                scan_raster = page.to_image(resolution=get_settings().scanned_render_dpi)
                words = read_image(
                    scan_raster.original, origin, scale=scan_raster.scale, external=external,
                )
            elif page.images and not native_only:
                for obj in page.images:
                    x0, top, x1, bottom = obj["x0"], obj["top"], obj["x1"], obj["bottom"]
                    bounds = (max(0, x0), max(0, top), min(page.width, x1), min(page.height, bottom))
                    if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
                        continue
                    image = page.crop(bounds, strict=False).to_image(resolution=get_settings().scanned_render_dpi)
                    words.extend(read_image(
                        image.original, origin, scale=image.scale, offset=bounds[:2], external=external,
                    ))
            if scan_raster is not None:
                blocks.extend(_page_text_lines(words, origin))
            if passages is not None:
                for paragraph in _page_passages(words, origin):
                    x, y = paragraph.location["bbox"][:2]
                    if any(tab.bbox[0] <= x < tab.bbox[2] and tab.bbox[1] <= y < tab.bbox[3]
                           for tab, _ in native):
                        paragraph.location["chunk_kind"] = "table"
                    passages.append(paragraph)
            if native and (native_only or not page.images):
                continue
            continuation = any(CONTINUED.search(c.text) for c in words[:12])
            rows, columns = layout(words, anchors if continuation else None)
            for row in rows:
                if row and row[0].location.get("bbox"):
                    row[0].indent = row[0].location["bbox"][0]
            if not columns:
                title = next((c.text for c in words if not c.uncertain and SCOPES.search(c.text)), "")
                context = [r[0] for r in rows if r]
                tables.extend(
                    printed_values(words, title, context) or chart_values(words, title, context)
                )
                scan, anchors = None, None
                continue
            if any(is_note_boundary(c.text) for r in rows[:10] for c in r):
                continuation = False
            if continuation and scan is not None and anchors and len(anchors) == len(columns):
                scan.rows.extend(rows)
            else:
                if scan_raster is not None:
                    boundary = _scan_header_boundary(rows, page.height)
                    heading = _scanned_statement(words, boundary)
                    if heading is None:
                        clean = read_heading_without_red(
                            scan_raster.original, origin, scale=scan_raster.scale,
                            bottom=page.height * 0.22,
                        )
                        heading = _scanned_statement(clean, boundary)
                    scan = Table(
                        heading.text if heading else "", rows, [heading] if heading else [],
                        infer_scope_from_context=False,
                    )
                else:
                    page_ctx = [
                        c for r in rows[:10] for c in r
                        if c.text and (html_unit_legend(c.text) or _STATEMENT_TITLE.search(c.text))
                    ]
                    title = next(
                        (matched for c in words if (matched := _match_statement_title(c.text))),
                        "",
                    ) or next(
                        (c.text for c in words[:12] if SCOPES.search(c.text)), "",
                    )
                    table_top = next(
                        (top for row in rows[:10] if period_headers(row) and (top := _row_top(row)) is not None),
                        None,
                    )
                    for line in lines:
                        if table_top is not None and table_top <= line.location["bbox"][1]:
                            break
                        page_chapter = statement_scope_heading(line, page_chapter)
                    scan = Table(title, rows, page_ctx[-5:], inherited_context=inherited,
                                 chapter_scope=page_chapter)
                tables.append(scan)
            anchors = columns
    apply_document_evidence(tables, blocks)
    return tables


def _page_passages(words: list[Cell], origin: dict) -> list[Cell]:
    paragraphs = []
    previous: list[Cell] = []
    headings: dict[int, Cell] = {}
    for line in line_groups(words):
        runs: list[list[Cell]] = []
        for word in line:
            box = word.location["bbox"]
            if not runs or box[0] - runs[-1][-1].location["bbox"][2] > 2.5 * (box[3] - box[1]):
                runs.append([])
            runs[-1].append(word)
        current = []
        for run in runs:
            text = " ".join(word.text for word in run).strip()
            boxes = [word.location["bbox"] for word in run]
            bounds = [boxes[0][0], min(b[1] for b in boxes),
                      max(b[2] for b in boxes), max(b[3] for b in boxes)]
            cell = Cell(text, {**origin, "bbox": bounds}, any(word.uncertain for word in run))
            current.append(cell)
            if cell.uncertain:
                continue
            nearby = [p for p in previous if not p.uncertain and _same_text_column(p, cell)]
            prior = nearby[0] if len(nearby) == 1 else None
            if prior and scope_of(prior.text) and not _MOVEMENT.search(prior.text) and len(prior.text) < 40:
                headings[id(cell)] = prior
            if prior and _CAUSE_LINE.match(text) and _MOVEMENT.search(prior.text):
                bx = prior.location["bbox"]
                combined = [min(bx[0], bounds[0]), bx[1], max(bx[2], bounds[2]), bounds[3]]
                location = {**origin, "bbox": combined}
                heading = headings.get(id(prior))
                if heading:
                    location["heading"] = {**heading.location, "text": heading.text}
                paragraphs.append(Cell(f"{prior.text}\n{text}", location))
            elif len(text) >= 12:
                location = dict(cell.location)
                heading = headings.get(id(cell))
                if heading:
                    location["heading"] = {**heading.location, "text": heading.text}
                paragraphs.append(Cell(text, location))
        headings = {id(cell): headings[id(cell)] for cell in current if id(cell) in headings}
        previous = current
    return paragraphs


def _same_text_column(previous: Cell, current: Cell) -> bool:
    x0, top, _, bottom = current.location["bbox"]
    px, ptop, _, pb = previous.location["bbox"]
    height = max(bottom - top, pb - ptop)
    return abs(px - x0) <= height and 0 <= top - pb <= height * 1.3


def _scan_header_boundary(rows: list[list[Cell]], page_height: float) -> float:
    header = next((found for row in rows if (found := period_headers(row))), {})
    return min((page_height * 0.22, *(c.location["bbox"][1] for c in header.values())))


def _scanned_statement(cells: list[Cell], boundary: float) -> Cell | None:
    matches = []
    for cell in cells:
        if cell.uncertain or cell.location["bbox"][3] > boundary:
            continue
        title = re.sub(r"\s*[（(](?:续|续表)[）)]$", "", cell.text.strip())
        compact = "".join(title.split())
        # OCR may join words at high DPI. Accept only complete known headings.
        english = re.fullmatch(
            r"(consolidated|parentcompany)(incomestatement|balancesheet|cashflowstatement)",
            compact, re.IGNORECASE,
        )
        if english:
            prefix = "Consolidated" if english[1].lower() == "consolidated" else "Parent company"
            statement = {"incomestatement": "income statement", "balancesheet": "balance sheet",
                         "cashflowstatement": "cash flow statement"}[english[2].lower()]
            matches.append(Cell(f"{prefix} {statement}", cell.location))
        elif (_STATEMENT_TITLE.fullmatch(title) or _STATEMENT_TITLE.fullmatch(compact)
                or compact in {"合并利润", "母公司利润"}):
            matches.append(cell)
    if len({scope_of(c.text) for c in matches}) == 1:
        return matches[0]
    return None


def _join_correction_prefix(
    previous: _NativeTail, page: Page, top: float, text_above: str, rows: list[list[Cell]],
) -> list[list[Cell]]:
    """Move only the continuation before the next period back under its original headers."""
    if (previous.page.page_number + 1 != page.page_number or top > page.height * 0.16
            or previous.bottom < previous.page.height * 0.86 or not rows or not rows[0]
            or not rows[0][0].text or any(c.text.strip() for c in rows[0][1:])):
        return rows
    tail = previous.table.rows[-1]
    label = "".join((tail[0].text + rows[0][0].text).split())
    if not re.fullmatch(
        r"(?:其中[：:])?归属于母公司(?:所有者|股东)的?净利润[（(]扣非[前后][）)]", label,
    ):
        return rows
    for row in reversed(previous.table.rows):
        if period_headers(row):
            return rows
        if {"更正前", "更正后"} <= {c.text.strip() for c in row}:
            break
    else:
        return rows
    prefix = previous.page.filter(lambda obj: obj.get("bottom", top) <= top)
    if not _same_page_header(prefix.extract_text() or "", text_above):
        return rows
    stop = next((i for i, row in enumerate(rows) if period_headers(row)), len(rows))
    for row in rows[:stop]:
        if len(row) != len(tail):
            return rows
        for cell, ref in zip(row, tail):
            span, base = _x_span(cell), _x_span(ref)
            if not span or not base or any(abs(a - b) > 6 for a, b in zip(span, base)):
                return rows
    tail[0].text = label
    tail[0].continuation = rows[0][0].location
    previous.table.rows.extend(rows[1:stop])
    return rows[stop:]


def _continue_native(
    previous: _NativeTail | None, page: Page, top: float, text_above: str, rows: list[list[Cell]],
) -> list[list[Cell]]:
    if (not previous or not previous.grid or previous.page.page_number + 1 != page.page_number
            or is_note_boundary(text_above)):
        return []
    if any(period_headers(row) for row in rows[:4]):
        return []
    marker = CONTINUED.search(text_above)
    if not marker:
        # 隐式续表必须是明确识别的报表。上一页近页尾、本页近页首，且表前仅有重复页眉。
        if not _STATEMENT_TITLE.fullmatch(previous.table.section):
            return []
        if previous.bottom < previous.page.height * 0.86 or top > page.height * 0.16:
            return []
        prefix = previous.page.filter(lambda obj: obj.get("bottom", top) <= top)
        if not _same_page_header(prefix.extract_text() or "", text_above):
            return []
    aligned = []
    for row in rows:
        # pdfplumber 可能在一个空列拆出额外的 None。按横向边界核对每一列。
        cells = [(c, span) for c in row if (span := _x_span(c))]
        if len(cells) != len(previous.grid):
            continue
        if not all(abs(left - ref_left) <= 6 and abs(right - ref_right) <= 6
                   for (_, (left, right)), (ref_left, ref_right) in zip(cells, previous.grid)):
            continue
        aligned.append([c for c, _ in cells])
    return aligned if any(number_of(c.text)[0] is not None
                          for row in aligned for c in row[1:]) else []


def _same_page_header(previous: str, current: str) -> bool:
    before = ["".join(line.split()) for line in previous.splitlines() if line.strip()]
    after = ["".join(line.split()) for line in current.splitlines() if line.strip()]
    if len(after) > len(before):
        return False
    for old_line, new_line in zip(before, after):
        if old_line == new_line:
            continue
        old_page = _PAGE_COUNTER.fullmatch(old_line)
        new_page = _PAGE_COUNTER.fullmatch(new_line)
        # 允许页眉中的页码递增，保持对新标题或额外说明的拒绝。
        if not (old_page and new_page and
                int(old_page[1]) + 1 == int(new_page[1]) <= int(new_page[2]) and
                old_page[2] == new_page[2]):
            return False
    return True


def _x_span(cell: Cell) -> tuple[float, float] | None:
    box = cell.location.get("bbox")
    return (box[0], box[2]) if box else None


def _words(page, origin: dict) -> list[Cell]:
    # Keep separated columns apart while merging adjacent words within a label.
    return [
        Cell(w["text"], {**origin, "bbox": [w["x0"], w["top"], w["x1"], w["bottom"]]})
        for w in page.extract_words(x_tolerance=8)
    ]
