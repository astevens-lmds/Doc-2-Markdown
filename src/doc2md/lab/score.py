"""Reference-based and reference-free scoring for converted Markdown.

Modelled on kelk decisions 0006/0007 (re-implemented, no code copied):

* ``recall``: share of reference words present in the output (multiset).
* ``order``: share of matched words that appear in reference order
  (longest increasing subsequence over a greedy alignment).
* ``dup``: share of reference words the output emits more often than the
  reference does. Catches duplicated text and duplicated tables.
* ``structure``: counts of headings, list items, table rows and page markers.

Scores only ever leave the machine as numbers; no document text is returned.
"""
from __future__ import annotations

import bisect
import re
from collections import Counter, defaultdict, deque

_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.S)
_PAGE_MARKER = re.compile(r"\[\[PAGE_START: \d+\]\]")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_WORD = re.compile(r"[^\W_]+(?:[.'][^\W_]+)*")


def body_text(markdown: str) -> str:
    """Strip front matter, page markers and image links before scoring."""
    text = _FRONT_MATTER.sub("", markdown, count=1)
    text = _PAGE_MARKER.sub(" ", text)
    return _IMAGE.sub(" ", text)


def words(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text)]


def _lis_length(sequence) -> int:
    tails = []
    for value in sequence:
        index = bisect.bisect_left(tails, value)
        if index == len(tails):
            tails.append(value)
        else:
            tails[index] = value
    return len(tails)


_TABLE_SEP = re.compile(r"\|(?:\s*:?-{2,}:?\s*\|)+")


def extract_markdown_tables(markdown: str) -> list[list[list[str]]]:
    """Parse GitHub-style Markdown pipe tables into ``[[[cell, ...], ...], ...]``."""
    lines = body_text(markdown).splitlines()
    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            if _TABLE_SEP.fullmatch(stripped):
                continue
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            current.append(cells)
        else:
            if current:
                tables.append(current)
                current = []
    if current:
        tables.append(current)
    return tables


def table_structure_score(markdown: str, expected_rows=None) -> dict:
    """Measure Markdown table structure (count, columns, cells, and optional F1 vs expected rows)."""
    tables = extract_markdown_tables(markdown)
    total_cells = sum(sum(1 for cell in row if cell.strip()) for t in tables for row in t)
    max_cols = max((len(row) for t in tables for row in t), default=0)
    result = {
        "tables": len(tables),
        "table_cols": max_cols,
        "table_cells": total_cells,
    }
    if expected_rows:
        norm = lambda s: " ".join(words(str(s)))
        exp_grid = {(r, c, norm(val)) for r, row in enumerate(expected_rows) for c, val in enumerate(row) if norm(val)}
        best_f1 = 0.0
        for tbl in tables:
            got_grid = {(r, c, norm(val)) for r, row in enumerate(tbl) for c, val in enumerate(row) if norm(val)}
            if not got_grid or not exp_grid:
                continue
            tp = len(exp_grid & got_grid)
            prec = tp / len(got_grid)
            rec = tp / len(exp_grid)
            f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
            best_f1 = max(best_f1, f1)
        result["table_structure"] = round(best_f1, 4)
    return result


def structure(markdown: str) -> dict:
    lines = body_text(markdown).splitlines()
    table_lines = [l for l in lines if l.strip().startswith("|") and l.strip().endswith("|")]
    separators = [l for l in table_lines if _TABLE_SEP.fullmatch(l.strip())]
    return {
        "headings": sum(bool(re.match(r"#{1,6} \S", l)) for l in lines),
        "list_items": sum(bool(re.match(r"\s*(?:[-*+]|\d+[.)]) \S", l)) for l in lines),
        "table_rows": len(table_lines) - len(separators),
        "page_markers": len(_PAGE_MARKER.findall(markdown)),
        "replacement_chars": markdown.count("\ufffd"),
    }


def score(markdown: str, reference: str, *, expected_table=None) -> dict:
    """Score ``markdown`` against the plain-text ``reference`` (and optional ``expected_table``)."""
    ref = words(reference)
    out = words(body_text(markdown))
    ref_count, out_count = Counter(ref), Counter(out)
    total = len(ref)
    matched = sum(min(n, out_count[w]) for w, n in ref_count.items())
    extra = sum(max(0, out_count[w] - n) for w, n in ref_count.items())

    positions = defaultdict(deque)
    for index, word in enumerate(ref):
        positions[word].append(index)
    aligned = [positions[w].popleft() for w in out if positions.get(w)]
    in_order = _lis_length(aligned)
    tbl = table_structure_score(markdown, expected_table)
    out_dict = {
        "words_ref": total,
        "words_out": len(out),
        "recall": round(matched / total, 4) if total else 1.0,
        "order": round(in_order / len(aligned), 4) if aligned else (1.0 if not total else 0.0),
        "dup": round(extra / total, 4) if total else 0.0,
        **structure(markdown),
        "tables": tbl["tables"],
        "table_cells": tbl["table_cells"],
    }
    if "table_structure" in tbl:
        out_dict["table_structure"] = tbl["table_structure"]
    return out_dict
