"""Streaming assembly of checkpointed pages into Markdown, volumes and an index.

The single-file output is byte-identical to the v3.0 whole-document string::

    front matter + "\\n\\n---\\n\\n".join("[[PAGE_START: n]]\\n\\n" + page)
    then every run of 3+ newlines collapsed to 2, then the optional XML wrap

but it is produced window by window from the checkpoints, so the whole
document never has to sit in memory. :class:`NewlineCollapser` applies the
newline rule across chunk boundaries exactly as ``re.sub`` would on the
joined string.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterator, Optional

from .pdf_engines import apply_headers, bates_ranges, header_levels

_MULTI = re.compile(r"\n{3,}")
SEPARATOR = "\n\n---\n\n"


def collapse_ranges(numbers) -> str:
    """[1, 2, 3, 5] -> '1–3, 5'."""
    numbers, parts = sorted(numbers), []
    for n in numbers:
        if parts and n == parts[-1][1] + 1:
            parts[-1][1] = n
        else:
            parts.append([n, n])
    return ", ".join(f"{a}" if a == b else f"{a}–{b}" for a, b in parts)


class NewlineCollapser:
    """``re.sub(r'\\n{3,}', '\\n\\n', ''.join(chunks))``, one chunk at a time."""

    def __init__(self):
        self.pending = 0

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        body = chunk.rstrip("\n")
        trailing = len(chunk) - len(body)
        if not body:
            self.pending += trailing
            return ""
        head = "\n" * self.pending + body
        self.pending = trailing
        return _MULTI.sub("\n\n", head)

    def flush(self) -> str:
        count, self.pending = self.pending, 0
        return "\n\n" if count >= 3 else "\n" * count


@dataclass
class Volume:
    number: int
    first: int
    last: int
    count: int
    bates: Optional[tuple] = None   # (first label, last label)
    pages_with_bates: int = 0
    bates_range_incomplete: bool = False
    bates_ranges: list = field(default_factory=list)

    @property
    def pages_label(self):
        return f"{self.first}–{self.last}" if self.first != self.last else str(self.first)


@dataclass
class PageSet:
    """A finished page-window conversion: statuses in memory, text on disk."""

    run: object                       # store.RunFolder
    page_count: int                   # pages in the source document
    windows: list                     # [(first, last)], in order, covering the selection
    statuses: dict                    # number -> ok | blank | failed | skipped (every page)
    bates: dict                       # number -> Bates label (detected pages only)
    header_sizes: set                 # heading font sizes over the whole selection
    method: str
    source_name: str
    metadata: Optional[dict] = None   # title, author, creation_date (None: no front matter)
    wrap_xml: bool = False
    warnings: list = field(default_factory=list)
    triages: dict = field(default_factory=dict)     # number -> Phase 3b triage class
    engines: dict = field(default_factory=dict)     # number -> engine that produced the page
    fallbacks: dict = field(default_factory=dict)   # number -> bool (True when Docling fell back)
    audits: dict = field(default_factory=dict)
    _chars: Optional[int] = None

    # -- pages
    @property
    def selected(self):
        return [n for first, last in self.windows for n in range(first, last + 1)]

    def iter_pages(self, first: Optional[int] = None, last: Optional[int] = None):
        """``(number, final page text)`` in page order, one window in memory at a time."""
        from ..errors import ConversionFailed
        levels = header_levels(self.header_sizes)
        for start, stop in self.windows:
            if (last is not None and start > last) or (first is not None and stop < first):
                continue
            loaded = self.run.load_window(self.run.window_name(start, stop))
            if loaded is None:
                raise ConversionFailed("A page checkpoint is missing or damaged. Convert again.")
            for page in loaded[3]:
                if (first is None or page.number >= first) and (last is None or page.number <= last):
                    yield page.number, apply_headers(page.text, page.headers, levels)
            del loaded

    # -- Markdown
    def _front_matter(self, volume: Optional[Volume] = None, volumes: int = 0):
        if self.metadata is None:
            return ""
        meta = self.metadata
        lines = ["---"]
        if meta.get("title"):
            lines.append(f"title: {meta['title']}")
        if meta.get("author"):
            lines.append(f"author: {meta['author']}")
        if meta.get("creation_date"):
            lines.append(f"date: {meta['creation_date']}")
        lines.append(f"pages: {meta['page_count']}")
        if volume is not None:
            lines.append(f"volume: {volume.number} of {volumes}")
            lines.append(f"volume_pages: {volume.first}-{volume.last}")
        if self.method == "pymupdf4llm":
            lines.append("extraction_method: pymupdf4llm")
        lines.append(f"source: {self.source_name}")
        lines.append("---\n")
        return "\n".join(lines) + "\n"

    def iter_parts(self, volume: Optional[Volume] = None, volumes: int = 0) -> Iterator[tuple]:
        """``(page number or None, chunk)``: the output, chunk by chunk.

        A chunk tagged with a page number contains that page's
        ``[[PAGE_START]]`` marker (and the separator before it)."""
        collapse = NewlineCollapser()
        if self.wrap_xml:
            yield None, f'<document name="{self.source_name}">\n'
        front = collapse.feed(self._front_matter(volume, volumes))
        if front:
            yield None, front
        first = True
        span = (volume.first, volume.last) if volume else (None, None)
        for number, text in self.iter_pages(*span):
            chunk = collapse.feed(("" if first else SEPARATOR) + f"[[PAGE_START: {number}]]\n\n{text}")
            first = False
            yield number, chunk
        tail = collapse.flush()
        if self.wrap_xml:
            tail += "\n</document>"
        if tail:
            yield None, tail

    def iter_markdown(self, volume: Optional[Volume] = None, volumes: int = 0) -> Iterator[str]:
        for _, chunk in self.iter_parts(volume, volumes):
            if chunk:
                yield chunk

    def text(self) -> str:
        return "".join(self.iter_markdown())

    @property
    def chars(self) -> int:
        if self._chars is None:
            self._chars = sum(len(chunk) for chunk in self.iter_markdown())
        return self._chars

    def write(self, stream, volume: Optional[Volume] = None, volumes: int = 0) -> int:
        """Write UTF-8 Markdown to a binary stream; return characters written."""
        count = 0
        for chunk in self.iter_markdown(volume, volumes):
            stream.write(chunk.encode("utf-8"))
            count += len(chunk)
        if volume is None:
            self._chars = count
        return count

    def segments(self, pages_per_segment: int = 100):
        """``(first page, last page, text)`` slices whose concatenation is :meth:`text`,
        cut just before a ``[[PAGE_START]]`` marker every ``pages_per_segment`` pages."""
        buffer, seg_first, seg_last, count = [], None, None, 0
        for number, chunk in self.iter_parts():
            if number is not None and seg_first is not None and count >= pages_per_segment:
                cut = chunk.find("[[PAGE_START:")
                buffer.append(chunk[:cut])
                yield seg_first, seg_last, "".join(buffer)
                buffer, seg_first, count, chunk = [], None, 0, chunk[cut:]
            if number is not None:
                seg_first = number if seg_first is None else seg_first
                seg_last = number
                count += 1
            buffer.append(chunk)
        if buffer:
            yield seg_first or 0, seg_last or 0, "".join(buffer)

    def release(self):
        """Delete the page checkpoints (call after publishing). The text is gone afterwards."""
        self.run.discard()
        if getattr(self.run.store, "temporary", False):
            self.run.store.remove()

    def keep(self):
        """Close the checkpoint folder but keep it (a later run resumes from it)."""
        self.run.close()

    # -- volumes and accounting
    def volumes(self, split_pages: int) -> list:
        pages = self.selected
        result = []
        for index in range(0, len(pages), split_pages):
            chunk = pages[index:index + split_pages]
            labels = [self.bates[n] for n in chunk if n in self.bates]
            incomplete = bool(labels and (chunk[0] not in self.bates or chunk[-1] not in self.bates))
            result.append(Volume(number=len(result) + 1, first=chunk[0], last=chunk[-1], count=len(chunk),
                                 bates=(labels[0], labels[-1]) if labels else None,
                                 bates_ranges=bates_ranges(labels),
                                 pages_with_bates=len(labels), bates_range_incomplete=incomplete))
        return result

    def counts(self) -> dict:
        tally = {"ok": 0, "blank": 0, "failed": 0, "skipped": 0}
        for status in self.statuses.values():
            tally[status] += 1
        return tally

    def index_markdown(self, volumes: list, names: list, split_pages: int) -> str:
        counts = self.counts()
        failed = [n for n, s in self.statuses.items() if s == "failed"]
        skipped = [n for n, s in self.statuses.items() if s == "skipped"]
        lines = [f"# Index: {self.source_name}", "",
                 f"Pages: {self.page_count}. Volumes: {len(volumes)} of up to {split_pages} pages each.",
                 "Each volume keeps the original page numbers in its `[[PAGE_START: n]]` markers.", "",
                 "| Volume | File | Pages | Page count | Bates range (detected) | Coverage |",
                 "| --- | --- | --- | --- | --- | --- |"]
        for volume, name in zip(volumes, names):
            bates = f"{volume.bates[0]}–{volume.bates[1]}" if volume.bates else "—"
            if len(volume.bates_ranges) > 1:
                bates = ", ".join(f"{r['first_bates']}–{r['last_bates']} ({r['pages_with_bates']} pages)"
                                  for r in volume.bates_ranges)
            if volume.bates_range_incomplete:
                bates += " (incomplete)"
            coverage = f"detected on {volume.pages_with_bates} of {volume.count} pages"
            lines.append(f"| {volume.number} | {name} | {volume.pages_label} | {volume.count} | {bates} | {coverage} |")
        lines += ["", "## Page accounting", "",
                  f"ok {counts['ok']}, blank {counts['blank']}, failed {counts['failed']}, "
                  f"skipped {counts['skipped']} (total {sum(counts.values())})."]
        if failed:
            lines.append(f"Failed pages: {collapse_ranges(failed)}. Review the original.")
        if skipped:
            lines.append(f"Skipped pages (outside the requested range): {collapse_ranges(skipped)}.")
        lines.append("Bates ranges are detected from page footers and headers; check them against the original.")
        return "\n".join(lines) + "\n"


def volume_names(stem: str, count: int, suffix: str = ".md") -> list:
    width = max(2, len(str(count)))
    return [f"{stem}.vol{n:0{width}d}{suffix}" for n in range(1, count + 1)]
