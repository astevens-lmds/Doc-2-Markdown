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

import codecs
import hashlib
import re
from dataclasses import dataclass, field
from typing import Iterable, Iterator, Optional

from .pdf_engines import apply_headers, bates_ranges, header_levels

_MULTI = re.compile(r"\n{3,}")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SEPARATOR = "\n\n---\n\n"
_INTER_PAGE_SEP = b"---\n\n"
_XML_OPEN_PREFIX = b'<document name="'
_XML_CLOSE_SUFFIX = b"\n</document>"
PAGE_MAP_VERSION = 1


def format_missing_models_warning(pages: Iterable[int]) -> Optional[str]:
    """Build the aggregate missing-Docling-models fallback warning for ``pages``."""
    from .. import models

    nums = sorted({int(n) for n in pages})
    if not nums:
        return None
    label = f"page {nums[0]}" if len(nums) == 1 else f"pages {collapse_ranges(nums)}"
    return (
        f"Docling models are not installed; {label} fell back to local OCR. "
        f"Run '{models.DOWNLOAD_COMMAND}' (or '{models.OFFLINE_INSTALL_HINT}' offline)."
    )


def format_page_body(text: str, *, is_last: bool) -> str:
    """Format one page's body text as the exact substring placed between
    ``[[PAGE_START: n]]`` and the following ``---\\n\\n`` (or EOF / ``\\n</document>``).

    Matches ``NewlineCollapser`` over ``"[[PAGE_START: n]]\\n\\n" + text`` joined
    with ``SEPARATOR`` byte-for-byte, including blank pages and leading/trailing
    newlines.
    """
    raw = ("\n\n" + text) if is_last else ("\n\n" + text + "\n\n")
    return _MULTI.sub("\n\n", raw)


def page_marker_bytes(page_num: int) -> bytes:
    """Exact UTF-8 marker bytes written immediately before a page's body span."""
    return f"[[PAGE_START: {page_num}]]".encode("utf-8")


def write_assembled_markdown(
    stream,
    pages: Iterable[tuple[int, str]],
    *,
    front_matter: str = "",
    wrap_xml: bool = False,
    source_name: str = "",
) -> tuple[int, list[dict]]:
    """Write UTF-8 Markdown from an ordered ``(page_number, body_text)`` sequence
    and return ``(chars_written, page_map_entries)``.

    Each entry in ``page_map_entries`` is
    ``{"page": int, "start": int, "end": int, "sha256": str}`` giving the exact
    byte offsets and SHA-256 of that page's body span in the emitted stream,
    built directly from the per-page bodies handed to assembly (never by
    searching the output text).
    """
    char_count = 0
    byte_offset = 0
    page_map: list[dict] = []

    if wrap_xml:
        xml_open = f'<document name="{source_name}">\n'
        raw = xml_open.encode("utf-8")
        stream.write(raw)
        byte_offset += len(raw)
        char_count += len(xml_open)

    if front_matter:
        collapsed_front = _MULTI.sub("\n\n", front_matter)
        raw = collapsed_front.encode("utf-8")
        stream.write(raw)
        byte_offset += len(raw)
        char_count += len(collapsed_front)

    iterator = iter(pages)
    try:
        current = next(iterator)
    except StopIteration:
        current = None

    first = True
    while current is not None:
        number, text = current
        try:
            nxt = next(iterator)
        except StopIteration:
            nxt = None
        is_last = nxt is None

        if not first:
            sep = "---\n\n"
            sep_bytes = sep.encode("utf-8")
            stream.write(sep_bytes)
            byte_offset += len(sep_bytes)
            char_count += len(sep)
        first = False

        marker = f"[[PAGE_START: {number}]]"
        marker_bytes = marker.encode("utf-8")
        stream.write(marker_bytes)
        byte_offset += len(marker_bytes)
        char_count += len(marker)

        body = format_page_body(text, is_last=is_last)
        body_bytes = body.encode("utf-8")
        start = byte_offset
        stream.write(body_bytes)
        byte_offset += len(body_bytes)
        end = byte_offset
        char_count += len(body)

        page_map.append({
            "page": int(number),
            "start": start,
            "end": end,
            "sha256": hashlib.sha256(body_bytes).hexdigest(),
        })
        current = nxt

    if wrap_xml:
        xml_close = "\n</document>"
        raw = xml_close.encode("utf-8")
        stream.write(raw)
        byte_offset += len(raw)
        char_count += len(xml_close)

    return char_count, page_map


def build_page_map(digest: str, entries: list[dict], *, artifact: str = "output.md") -> dict:
    """Bind a list of page span entries to the output file's SHA-256 digest."""
    return {
        "version": PAGE_MAP_VERSION,
        "artifact": artifact,
        "sha256": digest,
        "pages": [
            {
                "page": int(entry["page"]),
                "start": int(entry["start"]),
                "end": int(entry["end"]),
                "sha256": str(entry["sha256"]),
            }
            for entry in entries
        ],
    }


def validate_page_map(
    page_map,
    *,
    expected_digest: Optional[str] = None,
    expected_pages: Optional[list[int]] = None,
    artifact: str = "output.md",
) -> Optional[list[dict]]:
    """Validate a serialized ``page_map`` structure and return its normalized entries, or None."""
    if not isinstance(page_map, dict):
        return None
    if page_map.get("version") != PAGE_MAP_VERSION or page_map.get("artifact") != artifact:
        return None
    file_sha = page_map.get("sha256")
    if not isinstance(file_sha, str) or not _SHA256_RE.match(file_sha):
        return None
    if expected_digest is not None and file_sha != expected_digest:
        return None
    raw_pages = page_map.get("pages")
    if not isinstance(raw_pages, list) or not raw_pages:
        return None
    entries: list[dict] = []
    prev_page = 0
    prev_end = -1
    for item in raw_pages:
        if not isinstance(item, dict):
            return None
        num, start, end, sha = item.get("page"), item.get("start"), item.get("end"), item.get("sha256")
        if (
            type(num) is not int or num <= prev_page
            or type(start) is not int or type(end) is not int
            or start < 0 or end < start
            or not isinstance(sha, str) or not _SHA256_RE.match(sha)
        ):
            return None
        marker_len = len(page_marker_bytes(num))
        if start < marker_len:
            return None
        if prev_end >= 0 and start - marker_len != prev_end + len(_INTER_PAGE_SEP):
            return None
        entries.append({"page": num, "start": start, "end": end, "sha256": sha})
        prev_page = num
        prev_end = end
    if expected_pages is not None and [e["page"] for e in entries] != list(expected_pages):
        return None
    return entries


def verify_page_map_stream(
    stream,
    page_map,
    *,
    expected_digest: str,
    expected_pages: Optional[list[int]] = None,
    extract_page: Optional[int] = None,
    extract_limit: int = 200_000,
    collect_stats: bool = False,
    chunk_size: int = 1 << 20,
) -> Optional[dict]:
    """Stream-verify ``stream`` against ``expected_digest`` and every span in ``page_map``.

    Verifies the full file SHA-256, every exact inter-page ``---\\n\\n`` separator,
    every ``[[PAGE_START: n]]`` marker immediately before ``start``, every page
    span's SHA-256, and the final boundary (EOF, or ``\\n</document>`` only when
    XML-wrapped). Returns ``{"size": int, "sha256": str, "entries": list[dict],
    "extracted": bytes | None, "extracted_truncated": bool}`` (plus
    ``"page_stats": {page: {"chars": int}}`` when ``collect_stats=True``) on
    success; otherwise returns ``None``.
    """
    entries = validate_page_map(
        page_map, expected_digest=expected_digest, expected_pages=expected_pages
    )
    if entries is None:
        return None

    # Precompute expected separator/marker/body spans for each page.
    checks = []
    for i, entry in enumerate(entries):
        marker = page_marker_bytes(entry["page"])
        m_start = entry["start"] - len(marker)
        sep_start = m_start - len(_INTER_PAGE_SEP) if i > 0 else m_start
        checks.append((
            entry["page"],
            sep_start,
            m_start,
            entry["start"],
            entry["end"],
            marker,
            entry["sha256"],
        ))
    last_end = checks[-1][4]

    full_hash = hashlib.sha256()
    idx = 0
    n_checks = len(checks)
    cur_sep = bytearray()
    cur_marker = bytearray()
    cur_body_hash = hashlib.sha256()
    extracted = bytearray()
    extracted_truncated = False
    page_stats = {} if collect_stats else None
    cur_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace") if collect_stats else None
    cur_pending = ""
    cur_chars = 0
    head_prefix = bytearray()
    trailing = bytearray()
    pos = 0

    def _consume_stats_text(text_piece: str, *, final: bool = False):
        nonlocal cur_pending, cur_chars
        buf = cur_pending + text_piece
        if not final:
            nl = buf.rfind("\n")
            if nl == -1:
                cur_pending = buf
                return
            complete = buf[: nl + 1]
            cur_pending = buf[nl + 1 :]
        else:
            complete = buf
            cur_pending = ""
        for line in complete.splitlines():
            cur_chars += len(line.strip())

    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        full_hash.update(chunk)
        chunk_end = pos + len(chunk)

        if len(head_prefix) < len(_XML_OPEN_PREFIX):
            need = len(_XML_OPEN_PREFIX) - len(head_prefix)
            head_prefix.extend(chunk[:need])

        while idx < n_checks:
            pnum, sep_start, m_start, b_start, b_end, expected_marker, expected_sha = checks[idx]
            if chunk_end <= sep_start:
                break
            if sep_start < m_start and pos < m_start and chunk_end > sep_start:
                s = max(sep_start, pos) - pos
                e = min(m_start, chunk_end) - pos
                cur_sep.extend(chunk[s:e])
            if pos < b_start and chunk_end > m_start:
                s = max(m_start, pos) - pos
                e = min(b_start, chunk_end) - pos
                cur_marker.extend(chunk[s:e])
            if pos < b_end and chunk_end > b_start:
                s = max(b_start, pos) - pos
                e = min(b_end, chunk_end) - pos
                span_piece = chunk[s:e]
                cur_body_hash.update(span_piece)
                if collect_stats:
                    _consume_stats_text(cur_decoder.decode(span_piece, final=False))
                if extract_page is not None and pnum == extract_page:
                    if not extracted:
                        extracted.extend(expected_marker)
                    remaining = extract_limit - len(extracted)
                    if remaining > 0:
                        extracted.extend(span_piece[:remaining])
                    if len(span_piece) > remaining:
                        extracted_truncated = True
            if chunk_end >= b_end:
                if sep_start < m_start and bytes(cur_sep) != _INTER_PAGE_SEP:
                    return None
                if bytes(cur_marker) != expected_marker:
                    return None
                if cur_body_hash.hexdigest() != expected_sha:
                    return None
                if collect_stats:
                    _consume_stats_text(cur_decoder.decode(b"", final=True), final=True)
                    page_stats[pnum] = {"chars": cur_chars}
                    cur_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                    cur_pending = ""
                    cur_chars = 0
                if extract_page is not None and pnum == extract_page and not extracted:
                    extracted.extend(expected_marker)
                idx += 1
                cur_sep = bytearray()
                cur_marker = bytearray()
                cur_body_hash = hashlib.sha256()
            else:
                break

        if chunk_end > last_end:
            s = max(last_end, pos) - pos
            trailing.extend(chunk[s:])
            if len(trailing) > len(_XML_CLOSE_SUFFIX):
                return None

        pos = chunk_end

    if idx != n_checks or full_hash.hexdigest() != expected_digest:
        return None
    is_xml = bytes(head_prefix) == _XML_OPEN_PREFIX
    if is_xml:
        if bytes(trailing) != _XML_CLOSE_SUFFIX:
            return None
    else:
        if trailing:
            return None
    out = {
        "size": pos,
        "sha256": expected_digest,
        "entries": entries,
        "extracted": bytes(extracted) if extract_page is not None else None,
        "extracted_truncated": extracted_truncated,
    }
    if collect_stats:
        out["page_stats"] = page_stats
    return out


def splice_page_stream(
    in_stream,
    out_stream,
    page_map,
    *,
    expected_digest: str,
    expected_pages: Optional[list[int]] = None,
    page_num: int,
    new_body_text: str,
    chunk_size: int = 1 << 20,
) -> Optional[dict]:
    """Stream-verify ``in_stream`` against ``page_map`` while splicing ``new_body_text``
    into ``page_num``'s exact byte span in ``out_stream``.

    Every byte outside ``page_num``'s body span (including its ``[[PAGE_START: n]]``
    marker line, inter-page ``---\\n\\n`` separators, and every other page) is copied
    verbatim. Returns ``{"sha256": new_file_sha, "page_map": new_page_map,
    "old_body": bytes, "new_body": bytes}`` on success, or ``None`` if verification
    fails.
    """
    entries = validate_page_map(
        page_map, expected_digest=expected_digest, expected_pages=expected_pages
    )
    if entries is None:
        return None

    target_idx = next((i for i, e in enumerate(entries) if e["page"] == page_num), None)
    if target_idx is None:
        return None
    target = entries[target_idx]
    t_start, t_end = target["start"], target["end"]
    is_last = target_idx == len(entries) - 1
    new_body_bytes = format_page_body(new_body_text, is_last=is_last).encode("utf-8")
    new_body_sha = hashlib.sha256(new_body_bytes).hexdigest()

    checks = []
    for i, entry in enumerate(entries):
        marker = page_marker_bytes(entry["page"])
        m_start = entry["start"] - len(marker)
        sep_start = m_start - len(_INTER_PAGE_SEP) if i > 0 else m_start
        checks.append((
            entry["page"],
            sep_start,
            m_start,
            entry["start"],
            entry["end"],
            marker,
            entry["sha256"],
        ))
    last_end = checks[-1][4]

    old_full_hash = hashlib.sha256()
    new_full_hash = hashlib.sha256()
    old_target_body = bytearray()
    idx = 0
    n_checks = len(checks)
    cur_sep = bytearray()
    cur_marker = bytearray()
    cur_body_hash = hashlib.sha256()
    head_prefix = bytearray()
    trailing = bytearray()
    spliced_written = False
    pos = 0

    def emit(data: bytes):
        if data:
            out_stream.write(data)
            new_full_hash.update(data)

    while True:
        chunk = in_stream.read(chunk_size)
        if not chunk:
            break
        old_full_hash.update(chunk)
        chunk_end = pos + len(chunk)

        if len(head_prefix) < len(_XML_OPEN_PREFIX):
            need = len(_XML_OPEN_PREFIX) - len(head_prefix)
            head_prefix.extend(chunk[:need])

        # 1. Verify separators, markers, and spans overlapping [pos, chunk_end).
        while idx < n_checks:
            pnum, sep_start, m_start, b_start, b_end, expected_marker, expected_sha = checks[idx]
            if chunk_end <= sep_start:
                break
            if sep_start < m_start and pos < m_start and chunk_end > sep_start:
                s = max(sep_start, pos) - pos
                e = min(m_start, chunk_end) - pos
                cur_sep.extend(chunk[s:e])
            if pos < b_start and chunk_end > m_start:
                s = max(m_start, pos) - pos
                e = min(b_start, chunk_end) - pos
                cur_marker.extend(chunk[s:e])
            if pos < b_end and chunk_end > b_start:
                s = max(b_start, pos) - pos
                e = min(b_end, chunk_end) - pos
                span_piece = chunk[s:e]
                cur_body_hash.update(span_piece)
                if pnum == page_num:
                    old_target_body.extend(span_piece)
            if chunk_end >= b_end:
                if sep_start < m_start and bytes(cur_sep) != _INTER_PAGE_SEP:
                    return None
                if bytes(cur_marker) != expected_marker:
                    return None
                if cur_body_hash.hexdigest() != expected_sha:
                    return None
                idx += 1
                cur_sep = bytearray()
                cur_marker = bytearray()
                cur_body_hash = hashlib.sha256()
            else:
                break

        if chunk_end > last_end:
            s = max(last_end, pos) - pos
            trailing.extend(chunk[s:])
            if len(trailing) > len(_XML_CLOSE_SUFFIX):
                return None

        # 2. Copy everything outside [t_start, t_end) verbatim; emit new_body_bytes once at t_start.
        if chunk_end <= t_start:
            emit(chunk)
        elif pos >= t_end:
            if not spliced_written:
                emit(new_body_bytes)
                spliced_written = True
            emit(chunk)
        else:
            if pos < t_start:
                emit(chunk[: t_start - pos])
            if not spliced_written:
                emit(new_body_bytes)
                spliced_written = True
            if chunk_end > t_end:
                emit(chunk[t_end - pos :])

        pos = chunk_end

    if not spliced_written:
        if t_start != pos or t_end != pos:
            return None
        emit(new_body_bytes)
        spliced_written = True

    if idx != n_checks or old_full_hash.hexdigest() != expected_digest:
        return None
    is_xml = bytes(head_prefix) == _XML_OPEN_PREFIX
    if is_xml:
        if bytes(trailing) != _XML_CLOSE_SUFFIX:
            return None
    else:
        if trailing:
            return None

    delta = len(new_body_bytes) - (t_end - t_start)
    new_entries: list[dict] = []
    for i, entry in enumerate(entries):
        if i < target_idx:
            new_entries.append(dict(entry))
        elif i == target_idx:
            new_entries.append({
                "page": page_num,
                "start": t_start,
                "end": t_start + len(new_body_bytes),
                "sha256": new_body_sha,
            })
        else:
            new_entries.append({
                "page": entry["page"],
                "start": entry["start"] + delta,
                "end": entry["end"] + delta,
                "sha256": entry["sha256"],
            })

    new_file_sha = new_full_hash.hexdigest()
    return {
        "sha256": new_file_sha,
        "page_map": build_page_map(new_file_sha, new_entries),
        "old_body": bytes(old_target_body),
        "new_body": new_body_bytes,
    }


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
    page_warnings: dict = field(default_factory=dict)    # number -> list[str]
    window_warnings: list = field(default_factory=list)  # deduplicated document/window warnings
    missing_model_pages: list = field(default_factory=list)  # sorted pages that fell back due to missing models
    triages: dict = field(default_factory=dict)     # number -> Phase 3b triage class
    engines: dict = field(default_factory=dict)     # number -> engine that produced the page
    fallbacks: dict = field(default_factory=dict)   # number -> bool (True when Docling fell back)
    audits: dict = field(default_factory=dict)
    removed_margins: dict = field(default_factory=dict)   # number -> sorted list of stripped margin keys
    stamp_candidates: dict = field(default_factory=dict)  # number -> list of raw (label, band, x, needs_support)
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

    def write_with_page_map(self, stream, volume: Optional[Volume] = None, volumes: int = 0) -> tuple[int, list[dict]]:
        """Write UTF-8 Markdown to a binary stream; return ``(chars, page_map_entries)``.

        Each entry records ``{"page", "start", "end", "sha256"}`` for one emitted
        page's body span, built directly from the per-page texts yielded by
        :meth:`iter_pages` (never by parsing the output text).
        """
        span = (volume.first, volume.last) if volume else (None, None)
        count, page_map = write_assembled_markdown(
            stream,
            self.iter_pages(*span),
            front_matter=self._front_matter(volume, volumes),
            wrap_xml=self.wrap_xml,
            source_name=self.source_name,
        )
        if volume is None:
            self._chars = count
        return count, page_map

    def write(self, stream, volume: Optional[Volume] = None, volumes: int = 0) -> int:
        """Write UTF-8 Markdown to a binary stream; return characters written."""
        count, _ = self.write_with_page_map(stream, volume, volumes)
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
