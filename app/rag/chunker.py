"""结构感知分块器（金融研报专用）。

设计决策（ADR-03）：为什么不用固定长度切：
研报是强结构文档——"风险提示"标题下的第一段永远是风险，
固定 512 字切会把标题和正文切断、把两条不同风险并进一块。
检索到"半句话"时，模型只能编下半句。

策略：
1. 先按 Markdown 标题（#/##/###）切段，每段带章节路径元数据
   （section_path = "三、财务分析 > 3.1 营收"）——检索命中后引用能定位到章节
2. 段落内超长（> chunk_max_chars）按句子滑动窗口再切，块间重叠
   chunk_overlap_chars，缓解"切断处丢上下文"
3. **表格单独成块，绝不进句子滑窗**：超长表格按行组切分，**每个子块重复
   表头**（标题行 + 分隔行）——表头是列语义，丢了表头的数字不可解读。
   表格 kind 标为 "table"（修复 flush 默认 text 的问题），并带 section_path。
4. 每块携带完整元数据：source / section_path / 块序号 / 字符区间，
   引用与回溯都靠它

块是纯数据（Chunk dataclass），不碰数据库——可单测、可复现。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from app.core.config import get_settings


@dataclass
class Chunk:
    text: str
    source: str                      # 文档标识（如 report id）
    section_path: str                # 章节路径，如 "三、财务分析 > 3.1 营收"
    chunk_index: int                 # 文档内序号
    kind: str = "text"               # text | table
    meta: dict = field(default_factory=dict)


def _split_sentences(text: str) -> list[str]:
    """按中英文句末标点切句，保留标点在句尾。不完美但够用——
    分块质量靠"不切断章节"保证，句级精度只影响重叠窗口。"""
    separators = "。！？!?；;" + chr(10)
    sentences: list[str] = []
    current: list[str] = []
    for ch in text:
        current.append(ch)
        if ch in separators:
            sentence = "".join(current).strip()
            if sentence:
                sentences.append(sentence)
            current = []
    tail = "".join(current).strip()
    if tail:
        sentences.append(tail)
    return sentences


def _split_long_paragraph(paragraph: str, max_chars: int, overlap: int) -> list[str]:
    """超长段落按句子滑动窗口切分，相邻块重叠 overlap 个字符。"""
    if len(paragraph) <= max_chars:
        return [paragraph]
    pieces = []
    current = ""
    overlap = min(max_chars - 1, max(0, overlap))
    for sentence in _split_sentences(paragraph):
        if current and len(current) + len(sentence) > max_chars:
            pieces.append(current)
            current = current[-overlap:] if overlap else ""
        current += sentence
        while len(current) > max_chars:
            pieces.append(current[:max_chars])
            current = current[max_chars - overlap:]
    if current:
        pieces.append(current)
    return pieces


def _is_separator_row(line: str) -> bool:
    """Markdown 表分隔行：| --- | :---: | ---: |（只要 |、-、:、空白）。"""
    body = set(line.strip().replace("|", "").replace(" ", ""))
    return bool(body) and body <= set("-:")


def _split_table(table_lines: list[str], max_chars: int) -> list[str]:
    """超长表格按行组切分；**每个子块重复表头**（标题行 + 分隔行）。

    为什么不能复用句子滑窗：表格一行就是一个记录，按句子切会把一行拆成
    两块、把表头丢在首块——"5.2 亿元"落在没有列名的块里，检索命中也没法
    解读（FR-3 的直接动因）。行组切分保证：每个子块都是可直接阅读的完整表。
    """
    if not table_lines:
        return []
    header = table_lines[:1]
    body_start = 1
    if len(table_lines) > 1 and _is_separator_row(table_lines[1]):
        header = table_lines[:2]
        body_start = 2
    header_text = "\n".join(header)
    if len(header_text) >= max_chars:
        # No complete row can fit with this header. Keep the original text in bounded slices.
        raw = "\n".join(table_lines)
        return [raw[i:i + max_chars] for i in range(0, len(raw), max_chars)]
    if len(table_lines) <= body_start and header_text.strip("|\n -:"):
        return [header_text]
    rows = table_lines[body_start:]

    pieces: list[str] = []
    current: list[str] = []
    budget = max_chars - len(header_text) - 1
    if not budget:
        return [header_text, *(part for row in rows for part in _split_long_paragraph(row, max_chars, 0))]
    for row in (line[i:i + budget] for line in rows for i in range(0, len(line), budget)):
        candidate = header_text + "\n" + "\n".join(current + [row])
        if current and len(candidate) > max_chars:
            pieces.append(header_text + "\n" + "\n".join(current))
            current = [row]
        else:
            current.append(row)
    if current:
        pieces.append(header_text + "\n" + "\n".join(current))
    return pieces


def chunk_document(
    text: str,
    source: str,
    max_chars: int | None = None,
    overlap: int | None = None,
) -> list[Chunk]:
    """把一篇研报（Markdown）切成带元数据的块。

    输入约定：# 一级标题 / ## 二级 / ### 三级；表格是连续 | 开头的行。
    """
    settings = get_settings()
    max_chars = settings.chunk_max_chars if max_chars is None else max_chars
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    overlap = overlap if overlap is not None else settings.chunk_overlap_chars

    lines = text.splitlines()
    chunks: list[Chunk] = []
    section_path = ""
    headings: list[tuple[int, str]] = []
    buffer: list[str] = []
    buffer_is_table = False
    index = 0

    def flush() -> None:
        nonlocal index, buffer, buffer_is_table
        body = "\n".join(buffer).strip()
        kind = "table" if buffer_is_table else "text"
        buffer = []
        buffer_is_table = False
        if not body:
            return
        if kind == "table":
            pieces = _split_table(body.splitlines(), max_chars)
        else:
            pieces = _split_long_paragraph(body, max_chars, overlap)
        for piece in pieces:
            chunks.append(
                Chunk(
                    text=piece,
                    source=source,
                    section_path=section_path,
                    chunk_index=index,
                    kind=kind,
                )
            )
            index += 1

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            flush()
            level = len(stripped) - len(stripped.lstrip("#"))
            title = stripped.lstrip("#").strip()
            # 章节路径只含章节层级：一级标题是文档标题，文档身份由
            # source 字段承载，再塞进路径会让每个引用都重复一遍文档名
            while headings and headings[-1][0] >= level:
                headings.pop()
            if level > 1:
                headings.append((level, title))
            section_path = " > ".join(name for _, name in headings if name)
            continue
        is_table = stripped.startswith("|")
        if is_table != buffer_is_table and buffer:
            flush()  # 正文/表格切换：先把上一块冲掉（kind 按上一块自己的类型）
        buffer_is_table = is_table
        buffer.append(line)
    flush()  # 文末是表格时也按 table flush（修复旧的默认 text 丢 kind）

    for c in chunks:
        c.meta["char_len"] = len(c.text)
    return chunks
