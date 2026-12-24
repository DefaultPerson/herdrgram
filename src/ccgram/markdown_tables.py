"""Rewrite wide markdown tables into lists a phone can show.

Telegram has no tables. The markdown converter draws one as a monospaced block
padded to its widest cells, and a phone wraps a block of more than some forty
characters into a jumble of dashes and pipes. A table that fits stays a table;
a wider one becomes one list item, or one short block, per row.
"""

from __future__ import annotations

import re

# About what a monospaced line holds on a phone in Telegram's default font.
MAX_TABLE_WIDTH = 36
# Up to here a row reads well as a single list item.
_MAX_INLINE_ROW = 90
_COLUMN_GAP = 3

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_DELIMITER_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
_CELL_SPLIT_RE = re.compile(r"(?<!\\)\|")
_MARKUP_RE = re.compile(r"\*\*|__|`")
_EMPTY_CELLS = frozenset({"", "-", "–", "—"})


def _cells(line: str) -> list[str]:
    row = line.strip().removeprefix("|")
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip().replace("\\|", "|") for cell in _CELL_SPLIT_RE.split(row)]


def _width(rows: list[list[str]]) -> int:
    columns = max(len(row) for row in rows)
    widest = [
        max((len(_MARKUP_RE.sub("", row[i])) for row in rows if i < len(row)))
        for i in range(columns)
    ]
    return sum(widest) + _COLUMN_GAP * (columns - 1)


def _bold(text: str) -> str:
    return f"**{text.replace('**', '')}**"


def _row_parts(header: list[str], row: list[str]) -> tuple[str, list[str]]:
    """Return a row's title and its remaining cells, named by their columns."""
    title, start = row[0], 1
    if len(row) > 1 and title.rstrip(".").isdigit():
        title, start = f"{title.rstrip('.')}. {row[1]}", 2
    named = len(row) - start > 1
    details = [
        f"{header[i]}: {row[i]}" if named and i < len(header) and header[i] else row[i]
        for i in range(start, len(row))
        if row[i] not in _EMPTY_CELLS
    ]
    return title, details


def _as_list(header: list[str], rows: list[list[str]]) -> list[str]:
    parts = [_row_parts(header, row) for row in rows]
    # One detail reads as "name — value" at any length.
    if all(
        len(details) <= 1 or len(" · ".join(details)) <= _MAX_INLINE_ROW
        for _, details in parts
    ):
        return [
            f"- {_bold(title)}" + (f" — {' · '.join(details)}" if details else "")
            for title, details in parts
        ]
    lines: list[str] = []
    for title, details in parts:
        if lines:
            lines.append("")
        lines.append(_bold(title))
        lines.extend(f"- {detail}" for detail in details)
    return lines


def _table_end(lines: list[str], start: int) -> int:
    """Return the index after the table that starts at *start*, or *start*."""
    if (
        start + 1 >= len(lines)
        or "|" not in lines[start]
        or "|" not in lines[start + 1]
        or _DELIMITER_RE.match(lines[start + 1]) is None
    ):
        return start
    end = start + 2
    while end < len(lines) and "|" in lines[end]:
        end += 1
    return end


def _render_table(lines: list[str]) -> list[str]:
    header, rows = _cells(lines[0]), [_cells(line) for line in lines[2:]]
    if not rows or _width([header, *rows]) <= MAX_TABLE_WIDTH:
        return lines
    # Blank lines around it keep the list apart from the text it stood in.
    return ["", *_as_list(header, rows), ""]


def flatten_wide_tables(text: str) -> str:
    """Return *text* with every table too wide for a phone turned into a list."""
    if "|" not in text:
        return text
    lines = text.split("\n")
    result: list[str] = []
    fence = ""
    index = 0
    while index < len(lines):
        if marker := _FENCE_RE.match(lines[index]):
            if not fence:
                fence = marker.group(1)
            elif marker.group(1).startswith(fence):
                fence = ""
        end = index if fence else _table_end(lines, index)
        if end == index:
            result.append(lines[index])
            index += 1
        else:
            result.extend(_render_table(lines[index:end]))
            index = end
    return "\n".join(result)
