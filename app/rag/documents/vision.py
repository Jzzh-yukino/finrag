"""Local OCR and conservative table reconstruction from word positions."""
from __future__ import annotations

import os
import re
from functools import lru_cache
from io import BytesIO
from itertools import pairwise
from statistics import median
from urllib.parse import urlsplit

import httpx
import numpy as np

from app.rag.documents.tables import (
    YEAR,
    Cell,
    Table,
    chinese_year_to_ascii,
    currency_legend,
    normalize_fiscal_years,
    number_of,
    restatement_label,
)

_NOTE_COLUMN = re.compile(r"附[注註](?:\s*[一二三四五六七八九十0-9]+)?|notes?", re.IGNORECASE)
_NOTE_REFERENCE = re.compile(r"(?:[一二三四五六七八九十]+[、.])?\d{1,3}(?:[.、-]\d{1,3})*")


@lru_cache(maxsize=1)
def _engine():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def read_image(
    image, location: dict, *, scale: float = 1, offset=(0, 0), external: bool = False,
) -> list[Cell]:
    result, _ = _engine()(
        np.ascontiguousarray(np.asarray(image.convert("RGB"))[:, :, ::-1]), text_score=0.25,
    )
    words = []
    for quad, value, score in result or []:
        x, y = zip(*quad)
        words.append((value, (min(x), min(y), max(x), max(y)), score))
    if external and (not words or any(score < 0.9 for _, _, score in words)):
        remote = _remote_words(image)
        words = remote or words
    cells = []
    for value, (x0, y0, x1, y1), score in words:
        box = [x0 / scale + offset[0], y0 / scale + offset[1],
               x1 / scale + offset[0], y1 / scale + offset[1]]
        cells.append(Cell(value, {**location, "bbox": [round(float(v), 2) for v in box]},
                          uncertainty_kind="ocr_uncertain" if score < 0.9 else ""))
    return cells


def read_heading_without_red(image, location: dict, *, scale: float, bottom: float) -> list[Cell]:
    """Retry a statement title through a red-stamp filter, never through a remote service."""
    from PIL import Image

    cropped = image.crop((0, 0, image.width, min(image.height, round(bottom * scale))))
    rgb = np.array(cropped.convert("RGB"))
    red, green, blue = rgb.astype("int16").transpose(2, 0, 1)
    stamp = (red > green + 28) & (red > blue + 28)
    if not stamp.any():
        return []
    rgb[stamp] = 255
    return read_image(Image.fromarray(rgb), location, scale=scale)


def _remote_words(image) -> list:
    url = os.environ.get("FINRAG_VISION_URL")
    if not url:
        return []
    endpoint = urlsplit(url)
    loopback = endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
    if endpoint.username or endpoint.password or (
        endpoint.scheme != "https" and not (loopback and endpoint.scheme == "http")
    ):
        raise ValueError("外部视觉服务需要 HTTPS 地址")
    data = BytesIO()
    image.save(data, format="PNG")
    headers = {"Content-Type": "image/png"}
    token = os.environ.get("FINRAG_VISION_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = httpx.post(url, content=data.getvalue(), headers=headers,
                              timeout=15, follow_redirects=False, trust_env=False)
        response.raise_for_status()
        result = response.json()["words"]
        if not isinstance(result, list) or len(result) > 10000:
            raise ValueError
        words = []
        for word in result:
            x0, y0, x1, y1 = map(float, word["bbox"])
            score = float(word["confidence"])
            label = word["text"]
            if (0 <= x0 < x1 <= image.width and 0 <= y0 < y1 <= image.height
                    and 0 <= score <= 1 and isinstance(label, str) and len(label) <= 400):
                words.append((label, (x0, y0, x1, y1), score))
        return words
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise ValueError("外部视觉服务不可用或返回格式无效") from None


def line_groups(cells: list[Cell]) -> list[list[Cell]]:
    if not cells:
        return []
    ordered = sorted(cells, key=lambda c: center(c, 1))
    height = median(c.location["bbox"][3] - c.location["bbox"][1] for c in ordered)
    lines: list[list[Cell]] = []
    for cell in ordered:
        if not lines or abs(center(cell, 1) - center(lines[-1][0], 1)) > height * 0.55:
            lines.append([])
        lines[-1].append(cell)
    return [sorted(line, key=lambda c: c.location["bbox"][0]) for line in lines]


def center(cell: Cell, axis: int) -> float:
    bounds = cell.location["bbox"]
    return (bounds[axis] + bounds[axis + 2]) / 2


def layout(
    cells: list[Cell], anchors: list[float] | None = None,
) -> tuple[list[list[Cell]], list[float] | None]:
    rows = []
    notes = None
    for line in line_groups(cells):
        if not anchors:
            # PDF text extraction may split the currency from the scale into 2–3 words.
            for start in range(len(line)):
                for width in (3, 2):
                    group = line[start:start + width]
                    if len(group) == width and currency_legend(" ".join(c.text for c in group)):
                        line = [*line[:start], _join(group), *line[start + width:]]
                        break
        if not anchors and (legends := [c for c in line if currency_legend(c.text)]):
            rest = [c for c in line if c not in legends]
            if rest:
                rows.append([_join(rest)])
            rows.extend([c] for c in legends)
            continue
        years = [
            i for i, c in enumerate(line)
            if YEAR.fullmatch(normalize_fiscal_years(chinese_year_to_ascii(c.text))[0].strip("年度 "))
        ]
        if years and years == list(range(years[0], years[-1] + 1)) and (
            years[0] > 0 or len(years) >= 2
        ) and all(
            re.fullmatch(
                r"(?:同比|环比|環比|增减|增減|变动|變動|占比|佔比|增长|增長|比例|变化|變化|率|%|％|[（）()\s])+",
                c.text,
            )
            for c in line[years[-1] + 1:]
        ):
            leading = line[:years[0]]
            notes = next((c for c in leading if _NOTE_COLUMN.fullmatch(c.text.strip())), None)
            labels = [c for c in leading if c is not notes]
            anchor_origin = leading[0].location if leading else line[years[0]].location
            label = _join(labels) if labels else Cell("项目", anchor_origin)
            anchors = [center(c, 0) for c in line[years[0]:]]
            rows.append([label, *line[years[0]:]])
        elif anchors and len(line) == 1 and restatement_label(line[0].text):
            column = _column(line[0], anchors)
            if column is not None:
                qualifiers = [Cell("", {}) for _ in range(len(anchors) + 1)]
                qualifiers[column + 1] = line[0]
                rows.append(qualifiers)
        elif anchors and len(line) > 1:
            first = next(
                (i for i, c in enumerate(line) if i and _column(c, anchors) is not None), None,
            )
            if first is None:
                rows.append([_join(line)])
                continue
            assigned: dict[int, list[Cell]] = {}
            for c in line[first:]:
                col = _column(c, anchors)
                if col is not None:
                    assigned.setdefault(col, []).append(c)
            if assigned:
                labels = [c for c in line[:first] if not _in_note_column(c, notes)]
                if not labels:
                    continue
                slots = [_join(assigned[i]) if i in assigned else Cell("", {})
                         for i in range(len(anchors))]
                rows.append([_join(labels), *slots])
        else:
            rows.append([_join(line)])
    return rows, anchors


def _in_note_column(cell: Cell, note_header: Cell | None) -> bool:
    if note_header is None or not _NOTE_REFERENCE.fullmatch(cell.text.strip()):
        return False
    left, _, right, _ = note_header.location["bbox"]
    return left <= center(cell, 0) <= right


def _column(cell: Cell, anchors: list[float]) -> int | None:
    distance, selected = min((abs(center(cell, 0) - x), i) for i, x in enumerate(anchors))
    tolerance = min((b - a for a, b in pairwise(anchors)), default=360) * 0.3
    return selected if distance <= max(12, tolerance) else None


def _join(cells: list[Cell]) -> Cell:
    if len(cells) == 1:
        return cells[0]
    boxes = [c.location["bbox"] for c in cells]
    location = {**cells[0].location, "bbox": [
        min(b[0] for b in boxes), min(b[1] for b in boxes),
        max(b[2] for b in boxes), max(b[3] for b in boxes),
    ]}
    return Cell(" ".join(c.text for c in cells), location, any(c.uncertain for c in cells))


CONTINUED = re.compile(r"续表|接上页|\bcontinued\b", re.IGNORECASE)

_PRINTED_VALUE = re.compile(
    r"^((?:19|20)\d{2})(?:年(?:度)?)?\s*(.{1,48}?)\s*[:：=]\s*"
    r"([+-]?[\d,.]+)\s*(百万元|亿元|万元|千元|元|%|CNY)$", re.IGNORECASE,
)


def image_tables(data: bytes, location: dict, section: str, context: list[Cell], *,
                 external: bool) -> list[Table]:
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > 30_000_000:
                return []
            cells = read_image(image, location, external=external)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        return []
    rows, columns = layout(cells)
    if columns and sum(len(r) > 1 for r in rows) >= 2:
        return [Table(section, rows, list(context))]
    return printed_values(cells, section, context) or chart_values(cells, section, context)


def printed_values(cells: list[Cell], section: str, context: list[Cell]) -> list[Table]:
    """Use printed labels that explicitly bind a period, metric, value and unit."""
    tables = []
    for group in line_groups(cells):
        annotation = _join(group)
        match = _PRINTED_VALUE.fullmatch(annotation.text.strip())
        if not match:
            continue
        year, label, number, unit = match.groups()
        unit = "元" if unit.upper() == "CNY" else unit
        fields = [Cell(text, annotation.location, annotation.uncertain)
                  for text in ("项目", year, label.strip(), number + unit)]
        tables.append(Table(
            section, [fields[:2], fields[2:]], list(context),
        ))
    return tables


def chart_values(cells: list[Cell], section: str, context: list[Cell]) -> list[Table]:
    """Extract labels for a single identified series with an explicit year axis."""
    lines = line_groups(cells)
    text = [*context, *[_join(group) for group in lines]]
    metrics = [(m[1].strip(), c) for c in text
               if (m := re.fullmatch(r"(?:指标|系列|metric)\s*[:：]\s*(.{1,48})",
                                     c.text, flags=re.IGNORECASE))]
    if len({m for m, _ in metrics}) != 1:
        return []
    axes = [row for row in lines if len(row) >= 2
            and all(YEAR.fullmatch(c.text.strip("年度 ")) for c in row)]
    if len(axes) != 1:
        return []
    axis = axes[0]
    anchors = [center(c, 0) for c in axis]
    metric, caption = metrics[0]
    label = Cell(metric, caption.location, caption.uncertain)
    figures = [c for c in cells if center(c, 1) < center(axis[0], 1)
               and number_of(c.text)[0] is not None]
    values = []
    for index in range(len(axis)):
        assigned = [c for c in figures if _column(c, anchors) == index]
        values.append(assigned[0] if len(assigned) == 1 else Cell("", {}))
    if not any(c.text for c in values):
        return []
    return [Table(section, [[Cell("项目", caption.location), *axis], [label, *values]], text)]
