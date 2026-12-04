"""Read native PDF tables and recover scan layouts without flattening coordinates."""
from __future__ import annotations

import re
from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING

from app.rag.documents.tables import (
    SCOPES,
    Cell,
    Table,
    number_of,
    period_headers,
    scope_of,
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
    r"(?:合并|母公司)(?:资产负债表|利润表|损益表|现金流量表|所有者权益变动表)"
    r"|(?:consolidated|parent company) (?:income statement|balance sheet|cash flow statement)",
    re.IGNORECASE,
)
_PAGE_COUNTER = re.compile(r"([1-9]\d*)[/／]([1-9]\d*)")


@dataclass
class _NativeTail:
    table: Table
    page: Page
    bottom: float
    grid: list[tuple[float, float]]


def parse_pdf(data: bytes, *, external: bool = False,
              passages: list[Cell] | None = None) -> list[Table]:
    import pdfplumber

    tables = []
    scan: Table | None = None
    anchors: list[float] | None = None
    native_tail: _NativeTail | None = None
    with pdfplumber.open(BytesIO(data)) as pdf:
        for page in pdf.pages:
            origin = {"kind": "pdf", "page": page.page_number}
            words = _words(page, origin)
            native = page.find_tables() if page.chars else []
            if native:
                scan, anchors = None, None
                previous_bottom = 0.0
                for tab in native:
                    rows = [
                        [Cell(value or "", {**origin, "bbox": list(box)}) if box else Cell("", {})
                         for value, box in zip(values, row.cells)]
                        for values, row in zip(tab.extract(), tab.rows)
                    ]
                    top = tab.bbox[1]
                    above = page.filter(
                        lambda obj, edge=top, floor=previous_bottom:
                        obj.get("bottom", edge) <= edge and obj.get("top", floor) >= floor
                    )
                    text_above = above.extract_text() or ""
                    contexts, _ = layout(_words(above, origin))
                    context = [r[0] for r in contexts if r and (unit_in_legend(r[0].text)
                                                               or SCOPES.search(r[0].text))]
                    title = next(
                        (line for line in text_above.splitlines() if _STATEMENT_TITLE.fullmatch(line)),
                        "",
                    )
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
                        table = Table(section, rows, context[-5:])
                        tables.append(table)
                        header = next((row for row in rows if period_headers(row)), [])
                        grid = [span for cell in header if (span := _x_span(cell))]
                        if len(grid) != len(header):
                            grid = []
                    previous_bottom = tab.bbox[3]
                    native_tail = _NativeTail(table, page, previous_bottom, grid)
            scan_raster = None
            if not words:
                scan_raster = page.to_image(resolution=144)
                words = read_image(
                    scan_raster.original, origin, scale=scan_raster.scale, external=external,
                )
            elif page.images:
                for obj in page.images:
                    x0, top, x1, bottom = obj["x0"], obj["top"], obj["x1"], obj["bottom"]
                    bounds = (max(0, x0), max(0, top), min(page.width, x1), min(page.height, bottom))
                    if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
                        continue
                    image = page.crop(bounds, strict=False).to_image(resolution=144)
                    words.extend(read_image(
                        image.original, origin, scale=image.scale, offset=bounds[:2], external=external,
                    ))
            if passages is not None:
                for line in line_groups(words):
                    text = " ".join(c.text for c in line)
                    if len(text) >= 12 and not any(c.uncertain for c in line):
                        boxes = [c.location["bbox"] for c in line]
                        bounds = [min(b[0] for b in boxes), min(b[1] for b in boxes),
                                  max(b[2] for b in boxes), max(b[3] for b in boxes)]
                        passages.append(Cell(text, {**origin, "bbox": bounds}))
            if native and not page.images:
                continue
            continuation = any(CONTINUED.search(c.text) for c in words[:12])
            rows, columns = layout(words, anchors if continuation else None)
            if not columns:
                title = next((c.text for c in words if SCOPES.search(c.text)), "")
                context = [r[0] for r in rows if r]
                tables.extend(
                    printed_values(words, title, context) or chart_values(words, title, context)
                )
                scan, anchors = None, None
                continue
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
                    title = next((c.text for c in words if SCOPES.search(c.text)), "")
                    scan = Table(title, rows)
                tables.append(scan)
            anchors = columns
    return tables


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
        if (_STATEMENT_TITLE.fullmatch(title) or _STATEMENT_TITLE.fullmatch(compact)
                or compact in {"合并利润", "母公司利润"}):
            matches.append(cell)
    if len({scope_of(c.text) for c in matches}) == 1:
        return matches[0]
    return None


def _continue_native(
    previous: _NativeTail | None, page: Page, top: float, text_above: str, rows: list[list[Cell]],
) -> list[list[Cell]]:
    if not previous or not previous.grid or previous.page.page_number + 1 != page.page_number:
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
