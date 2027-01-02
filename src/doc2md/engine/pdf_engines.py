"""Page engines for PDFs. They run in the calling process or in page workers.

* ``pymupdf4llm`` (fast path): ``pymupdf4llm.to_markdown(pages=window)``, with
  heading levels deferred to assembly (see :func:`_capture_headers`).
* ``pymupdf`` (per-page path): the v3.0 per-page loop, page by page, with the
  window's own table pass and local OCR. It calls the same
  ``DocumentConverter._page_text`` as the whole-document loop.
"""
from __future__ import annotations

import contextlib
import re
import threading
from collections import Counter
from itertools import groupby

from .docling_engine import DoclingEngine
from .model import PageResult, WindowContext, WindowOutput, ocr_failed
from .triage import BLANK, DIGITAL_CLEAN, triage_pdf_page

_converter = None
_local_converter = threading.local()
_SENTINEL = 10_000             # a heading of size s is rendered as '#' * (_SENTINEL + s)
_SENTINEL_RUN = re.compile("#{%d,} " % _SENTINEL)
_capture = threading.local()
_install_lock = threading.Lock()
_rag_headers = {}              # path -> IdentifyHeaders (pre-layout pymupdf4llm only)


@contextlib.contextmanager
def use_converter(instance):
    """Temporarily bind a caller's DocumentConverter (preserves instance monkeypatches)."""
    prev = getattr(_local_converter, "instance", None)
    _local_converter.instance = instance
    try:
        yield
    finally:
        _local_converter.instance = prev


def converter():
    """One DocumentConverter per process (class attributes stay patchable)."""
    override = getattr(_local_converter, "instance", None)
    if override is not None:
        return override
    global _converter
    from ..readers import DocumentConverter
    if _converter is None or type(_converter) is not DocumentConverter:
        _converter = DocumentConverter()
    return _converter


# --- Bates numbers --------------------------------------------------------------------------

# The prefix's first part ends in a letter and every later part contains one, so the
# numeric suffix is always the whole digit run: MRN12345678 is MRN + 12345678, never
# MRN1 + 2345678, and ACCT-12345678 is never ACCT-1 + 2345678.
_BATES = re.compile(r"(?<![A-Za-z0-9])((?:[A-Z]|[A-Z][A-Z0-9]{0,10}[A-Z])(?:[_-][A-Z0-9]{0,11}[A-Z][A-Z0-9]{0,11}){0,2})"
                    r"[ _-]?(\d{5,10})(?![0-9])")
_NOT_BATES = {"MRN", "DOB", "PAGE", "PG", "ZIP", "FAX", "TEL", "PHONE", "ACCT", "ACCOUNT", "ID", "NPI", "DEA",
              "SSN", "CLAIM", "CASE", "INV", "INVOICE", "PO", "REF", "ICD", "CPT", "NDC", "RX", "LOT", "NO",
              "DATE", "TIME", "ORDER", "VISIT", "ENC", "FIN", "CSN", "HAR", "EXT", "ACCESSION", "SPECIMEN", "SPEC", "ACCN", "ACC", "SAMPLE"}
_RECORD_PREFIX = re.compile(
    r"\b(?:accession|specimen|sample|accn|mrn|dob|npi|acct|lab\s+ref|receipt|tracking|encounter|report|(?<!protective )order)"
    r"(?:\s+(?:no\.?|number|id))?[\s:#-]*$", re.I)
_RANGE_JOIN = re.compile(r"\s*(?:through|to|[-–—])\s*", re.I)
_CITATION = re.compile(
    r"\b(?:see(?: .+ at)?|source|record at|exhibit|ex\.|cited at|refer to|enclosures?)\s*[:#]?\s*$", re.I)
_STAMP_COMPANION = re.compile(
    r"page\s+\d+(?:\s+of\s+\d+)?|bates(?:\s+no\.?)?|(?:highly\s+)?confidential(?:ity)?"
    r"|attorneys?['’]?\s+eyes\s+only|subject\s+to\s+(?:a\s+)?protective\s+order|protective\s+order"
    r"|(?:produced|electronically\s+signed)\s+by\s+[\w.,'’& -]+|production"
    r"|(?:printed\s+(?:on\s+)?|print\s+date:\s*)?\d{1,2}/\d{1,2}/\d{2}(?:\d{2})?(?:\s+(?:at\s+)?\d{1,2}:\d{2}(?:\s+[ap]m)?)?"
    r"|[\w.-]+\.(?:pdf|tiff?|docx?)|[-–—|:#]", re.I)


# Restrict extra run-final companions to recognizable facility or caption text.
_FOOTER_TITLE = re.compile(
    r"[\w.'’& -]+(?:hospital|clinic|medical (?:center|records))"
    r"|[\w.'’& -]+ v\.? [\w.'’& -]+,? (?:case )?no\.? [\w-]+", re.I)


def stamp_matches(line):
    """Yield (label, start offset, needs corroboration) in source text order."""
    matches = list(_BATES.finditer(line))
    if any(_RANGE_JOIN.fullmatch(line[a.end():b.start()]) for a, b in zip(matches, matches[1:])):
        return
    # Two stamps can share a single OCR cell. Keep their separate offsets for
    # placement checks, but never treat one as the other's companion text.
    context = _BATES.sub(lambda m: " " * len(m[0]), line) if len(matches) > 1 else line
    for match in matches:
        before, after = context[:match.start()].strip(), context[match.end():].strip()
        if _RECORD_PREFIX.search(before) or _NOT_BATES.intersection(re.split("[_-]", match[1])):
            continue
        if _CITATION.search(before) or before.endswith(("(", "[", ",")) or after.startswith((")", "]", ",", ";")):
            continue
        period = after == "."
        if not period and _STAMP_COMPANION.sub("", after).strip():
            continue
        if _STAMP_COMPANION.sub("", before).strip() and not (
                not after and line[:match.start()].endswith("  ") and _FOOTER_TITLE.fullmatch(before)):
            continue
        yield match[0].replace(" ", ""), match.start(), period


def find_bates(text: str):
    """Strict fallback for text without coordinates. Never resolve competing labels by line order."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    labels = {label for line in lines[:4] + lines[-6:]
              for label, _, period in stamp_matches(line.replace("*", "").replace("`", "").replace("\\_", "_"))
              if not period}
    return labels.pop() if len(labels) == 1 else None


def _bates_parts(label):
    match = re.fullmatch(r"(.*?)[ _-]?(\d{5,10})", label)
    return (match[1], len(match[2]), int(match[2])) if match else None


def bates_ranges(labels):
    """Summarize validated labels in page order without spanning two productions."""
    ranges = {}
    for label in labels:
        parts = _bates_parts(label)
        if parts is None:
            continue
        prefix = parts[0]
        item = ranges.setdefault(prefix, dict(prefix=prefix, first_bates=label, pages_with_bates=0))
        item["last_bates"] = label
        item["pages_with_bates"] += 1
    return list(ranges.values())


def _suspect_tail(previous, tail):
    """A short tail can be a digit misread repeated at the same position."""
    if len(tail) > 2 or len(tail) >= len(previous):
        return False
    _, width, offset = previous[-1][2]
    # Compare with the preceding run without ever substituting predicted labels.
    changes = set()
    for n, value, _ in tail:
        expected = str(n + offset).zfill(width)
        changed = [i for i, (a, b) in enumerate(zip(expected, str(value).zfill(width))) if a != b]
        if len(changed) != 1:
            return False
        changes.add(changed[0])
    return len(changes) == 1


def consistent_bates(labels: dict, pages: int) -> dict:
    """Accept ordered, independently numbered excerpts and productions."""
    counts = Counter(labels.values())
    observations = []
    for n, label in sorted(labels.items()):
        parts = _bates_parts(label)
        if parts and counts[label] == 1:
            prefix, width, value = parts
            observations.append((n, value, (prefix, width, value - n)))
    # Ignore isolated noise in the middle before grouping. An offset appearing
    # on alternating pages is not a consecutive section.
    offsets = Counter(key for _, _, key in observations)
    supported = [item for item in observations if offsets[item[2]] >= 2 or item == observations[-1]]
    runs = [list(group) for _, group in groupby(supported, key=lambda item: item[2])]
    sections = [run for run in runs if len(run) >= 2 or run is runs[-1]]
    accepted = {}
    seen = set()
    for prefix, group in groupby(sections, key=lambda run: run[0][2][0]):
        # A new production can restart, but cannot switch back to an old prefix.
        if prefix in seen:
            continue
        seen.add(prefix)
        for run in _increasing_sections(list(group), runs[-1], pages):
            accepted.update((number, labels[number]) for number, _, _ in run)
    return accepted


def _increasing_sections(runs, final, pages):
    """Maximize covered pages. Break ties in favor of resuming the same offset."""
    scores = []
    parents = []
    for i, run in enumerate(runs):
        _, first, key = run[0]
        score = (len(run), 0) if len(run) > 1 or pages == 1 else (0, 0)
        parent = None
        for j in range(i):
            previous = runs[j]
            _, last, prior = previous[-1]
            if prior[1] != key[1] or last >= first:
                continue
            if run is final and _suspect_tail(previous, run):
                continue
            count, resumed = scores[j]
            candidate = (count + len(run), resumed + (prior == key))
            if candidate > score:
                score, parent = candidate, j
        scores.append(score)
        parents.append(parent)

    i = max(range(len(runs)), key=scores.__getitem__)
    chain = []
    while i is not None and scores[i][0]:
        chain.append(runs[i])
        i = parents[i]
    return reversed(chain)


# --- triage -------------------------------------------------------------------------------

def classify(path: str, pages: list, check_cancel=lambda: None, page_done=lambda n: None) -> dict:
    """Legacy triage helper: ``{number: text|scan|faint|blank}``."""
    from ..readers.pdf import _library_output_to_log
    reader = converter()
    kinds = {}
    with _library_output_to_log(), reader.fitz.open(path) as doc:
        for number in pages:
            check_cancel()
            kinds[number] = reader._page_kind(doc[number - 1])
            page_done(number)
    return kinds


def classify_triage(path: str, pages: list, check_cancel=lambda: None, page_done=lambda n: None) -> dict:
    """Phase 3b per-page triage: ``{number: (legacy_kind, triage_class, (w, h), reasons)}``."""
    from ..readers.pdf import _library_output_to_log
    reader = converter()
    out = {}
    with _library_output_to_log(), reader.fitz.open(path) as doc:
        for number in pages:
            check_cancel()
            page = doc[number - 1]
            tr = triage_pdf_page(page, reader.fitz)
            out[number] = (tr.kind, tr.triage, (float(page.rect.width), float(page.rect.height)), tr.reasons)
            page_done(number)
    return out


def preflight_ocr(path: str, pages: list, check_cancel=lambda: None) -> dict:
    """Blank-back preflight OCR of faint pages: ``{number: (text, error name or None)}``.

    Run in a page worker where one exists, so the rendered page goes to that
    conversion's private scratch folder rather than the system temp folder.
    """
    reader = converter()
    found = {}
    with reader.fitz.open(path) as probe:
        for number in pages:
            check_cancel()
            found[number] = reader._try_ocr(probe[number - 1])
    return found


# --- fast path ----------------------------------------------------------------------------

def _install_header_capture():
    """Make pymupdf4llm's Layout path leave heading levels open.

    pymupdf4llm ranks heading font sizes over *all parsed pages* (the six
    largest become ``#`` to ``######``). Called per window, that ranking would
    depend on the window. While capture is on (thread-local), each heading is
    rendered as a long run of ``#`` that encodes its font size; the run is
    removed and recorded as ``[offset, size]``, and the level is assigned at
    assembly from the whole document's sizes: the same rule, same result.
    """
    with _install_lock:
        from .._hardening import before_onnx_import
        before_onnx_import()
        from pymupdf4llm.helpers import document_layout as layout
        current = layout.update_header_tags
        if getattr(current, "_doc2md", False):
            return
        original = current

        def update_header_tags(pages, header_fontsizes):
            if not getattr(_capture, "on", False):
                return original(pages, header_fontsizes)
            counts = _capture.counts
            sizes = getattr(_capture, "sizes", None)
            if sizes is not None:
                sizes.update(int(s) for s in header_fontsizes)
            for page in pages:
                for box in page.boxes:
                    if box.boxclass in ("title", "section-header"):
                        box.header_level = _SENTINEL + int(box.max_fontsize)
                        counts[page.page_number] = counts.get(page.page_number, 0) + 1

        update_header_tags._doc2md = True
        layout.update_header_tags = update_header_tags


def _split_headers(text):
    """Remove heading sentinels: ``(text without them, [[offset, size], ...])``."""
    headers, pieces, last, removed = [], [], 0, 0
    for match in _SENTINEL_RUN.finditer(text):
        size = match.end() - match.start() - 1 - _SENTINEL
        pieces.append(text[last:match.start()])
        headers.append([match.start() - removed, size])
        removed += match.end() - match.start()
        last = match.end()
    pieces.append(text[last:])
    return "".join(pieces), headers


def apply_headers(text, headers, levels):
    """Insert ``'#' * level + ' '`` at each recorded heading offset."""
    if not headers:
        return text
    out, last = [], 0
    for offset, size in headers:
        out.append(text[last:offset])
        out.append("#" * levels(size) + " ")
        last = offset
    out.append(text[last:])
    return "".join(out)


def header_levels(sizes):
    """pymupdf4llm's rule: the six largest heading sizes are levels 1-6, smaller ones 6."""
    ranked = sorted(set(sizes), reverse=True)[:6]

    def level(size):
        if ranked and size >= ranked[-1]:
            return ranked.index(size) + 1
        return 6
    return level


def collect_header_sizes(path: str, pages: list, check_cancel=lambda: None) -> list[int]:
    """Collect pymupdf4llm heading font sizes from text-layer pages routed away from Tier 0.

    Keeps the document-wide heading-level ranking identical to main even when some
    digital pages (such as tables) route to Docling instead of Tier 0.
    """
    if not pages:
        return []
    from .._deps import get_pymupdf4llm
    from ..readers.pdf import _library_output_to_log
    check_cancel()
    library = get_pymupdf4llm()
    if library is None or not getattr(library, "_use_layout", False):
        return []
    options = dict(page_chunks=True, use_ocr=False, write_images=False, embed_images=False,
                   dpi=150, image_format="png")
    try:
        with _library_output_to_log():
            _install_header_capture()
            _capture.on, _capture.counts, _capture.sizes = True, {}, set()
            try:
                library.to_markdown(path, pages=[n - 1 for n in pages], **options)
            finally:
                sizes = sorted(getattr(_capture, "sizes", ()))
                _capture.on = False
                _capture.sizes = None
        return sizes
    except Exception:
        return []


class FastPathEngine:
    name = "pymupdf4llm"

    def run_window(self, ctx: WindowContext, pages: list, check_cancel, page_done) -> WindowOutput:
        from .._deps import get_pymupdf4llm
        from ..readers.pdf import _library_output_to_log
        check_cancel()
        library = get_pymupdf4llm()
        options = dict(page_chunks=True, use_ocr=False, write_images=False, embed_images=False,
                       dpi=150, image_format="png")
        layout = getattr(library, "_use_layout", False)
        try:
            with _library_output_to_log():
                if layout:
                    _install_header_capture()
                    _capture.on, _capture.counts = True, {}
                elif hasattr(library, "IdentifyHeaders"):
                    # Without Layout, pymupdf4llm ranks font sizes per call too.
                    if ctx.path not in _rag_headers:
                        _rag_headers.clear()
                        _rag_headers[ctx.path] = library.IdentifyHeaders(ctx.path)
                    options["hdr_info"] = _rag_headers[ctx.path]
                try:
                    chunks = library.to_markdown(ctx.path, pages=[n - 1 for n in pages], **options)
                finally:
                    _capture.on = False
        except Exception:
            return WindowOutput(pages=[], fast_path_ok=False)
        if not isinstance(chunks, list) or len(chunks) != len(pages) or not all(
                isinstance(chunk, dict) for chunk in chunks):
            return WindowOutput(pages=[], fast_path_ok=False)
        counts = getattr(_capture, "counts", {}) if layout else {}
        results = []
        for number, chunk in zip(pages, chunks):
            raw = chunk.get("text", "")
            if not isinstance(raw, str):
                raw = str(raw)
            text, headers = _split_headers(raw) if layout else (raw, [])
            page_number = (chunk.get("metadata") or {}).get("page_number", number)
            if layout and len(headers) != counts.get(page_number, 0):
                # Text that merely looks like a sentinel: never guess a level.
                return WindowOutput(pages=[], fast_path_ok=False)
            # The v3.0 validity rule looks at the rendered text, headings included.
            nonempty = bool(apply_headers(text, headers, lambda size: 1).strip())
            kind = ctx.kinds.get(number, "text")
            triage = ctx.triages.get(number, BLANK if kind == "blank" else DIGITAL_CLEAN)
            results.append(PageResult(number=number, status="blank" if kind == "blank" else "ok",
                                      engine=self.name, text=text, headers=headers, nonempty=nonempty,
                                      kind=kind, triage=triage, tier="tier0"))
            page_done(number)
        return WindowOutput(pages=results)


# --- per-page path ------------------------------------------------------------------------

def trusted_ocr(reader, page, number, warnings):
    """Never fall back to suspect PDF text or tables, even on an OCR failure."""
    text, error = reader._try_ocr(page)
    if error or not text.strip():
        warnings.append(f"Page {number}: local OCR failed ({error or 'empty result'}).")
        return f"[Page {number} extraction failed. Review the original.]\n", "failed"
    return text, "ok"


class PerPageEngine:
    name = "pymupdf"

    def _run_image_window(self, ctx: WindowContext, pages: list, check_cancel, page_done) -> WindowOutput:
        from PIL import Image
        from .docling_engine import _load_image_frame, _ocr_pil_tesseract
        from .preprocess import preprocess_image
        from .triage import SCAN_STANDARD

        results = []
        with Image.open(ctx.path) as img:
            for number in pages:
                check_cancel()
                kind = ctx.kinds.get(number, "scan")
                triage = ctx.triages.get(number, SCAN_STANDARD)
                if kind == "blank" or triage == BLANK:
                    results.append(PageResult(
                        number=number, status="blank", engine=self.name, text="",
                        kind="blank", triage=BLANK, tier="legacy",
                    ))
                    page_done(number)
                    continue
                frame = _load_image_frame(img, number)
                try:
                    prep = preprocess_image(
                        frame, triage=triage, mixed_orientation=(number in ctx.mixed_orientations),
                    )
                finally:
                    frame.close()
                warnings = list(prep.warnings)
                text, err = _ocr_pil_tesseract(prep.image)
                prep.image.close()
                if err:
                    warnings.append(f"Page {number}: local OCR failed ({err}).")
                    status = "failed"
                    text = f"[Page {number} extraction failed. Review the original.]\n"
                elif not text:
                    if kind == "faint":
                        status = "blank"
                    else:
                        status = "ok"
                        warnings.append(f"Page {number}: no OCR text. Check visible content.")
                else:
                    status = "ok"
                results.append(PageResult(
                    number=number, status=status, engine=self.name, text=text,
                    warnings=warnings, kind="blank" if status == "blank" else kind,
                    triage=BLANK if status == "blank" else triage, tier="legacy",
                    retry=ocr_failed(warnings),
                ))
                page_done(number)
        return WindowOutput(pages=results)

    def run_window(self, ctx: WindowContext, pages: list, check_cancel, page_done) -> WindowOutput:
        if ctx.source_kind == "image":
            return self._run_image_window(ctx, pages, check_cancel, page_done)
        from .._deps import HAS_PDFPLUMBER, HAS_TABULA
        from ..readers.pdf import _library_output_to_log
        reader = converter()
        window_warnings, tables = [], {}
        indices = [n - 1 for n in pages]
        check_cancel()
        with _library_output_to_log():
            if ctx.tables != "off":
                if ctx.tables == "tabula" and HAS_TABULA:
                    with reader.fitz.open(ctx.path) as probe:
                        total = len(probe)
                    tables = reader.extract_tables_tabula(ctx.path, total, None, None, window_warnings,
                                                          pages=indices)
                elif HAS_PDFPLUMBER:
                    tables = reader.extract_tables_pdfplumber(ctx.path, None, None, window_warnings,
                                                              pages=indices)
            results = []
            with reader.fitz.open(ctx.path) as doc:
                for number in pages:
                    check_cancel()
                    page = doc[number - 1]
                    kind = ctx.kinds.get(number, "text")
                    warnings, status, text = [], "ok", ""
                    if number in ctx.untrusted:
                        text, status = trusted_ocr(reader, page, number, warnings)
                    elif kind == "blank":
                        status = "blank"
                    else:
                        preflight = ctx.preflight.get(number)
                        text, status = reader._page_text(
                            page, number, kind, "", use_ocr=ctx.force_ocr, use_vision=False,
                            detect_headers=ctx.detect_headers, use_ai=False,
                            preflight=tuple(preflight) if preflight is not None else None,
                            warnings=warnings)
                    raw_ocr = text if status == "ok" and (ctx.force_ocr or kind in ("scan", "faint")) else None
                    if number not in ctx.untrusted:
                        text = reader._with_tables(text, tables.get(number - 1))
                    triage = ctx.triages.get(number, BLANK if status == "blank" else kind)
                    results.append(PageResult(number=number, status=status, engine=self.name, text=text,
                                              warnings=warnings, kind=kind, triage=triage, tier="legacy", raw_ocr=raw_ocr,
                                              retry=ocr_failed(warnings)))
                    page_done(number)
        return WindowOutput(pages=results, warnings=window_warnings)


ENGINES = {
    FastPathEngine.name: FastPathEngine,
    DoclingEngine.name: DoclingEngine,
    PerPageEngine.name: PerPageEngine,
}


def run_window(engine: str, ctx: WindowContext, pages: list, check_cancel, page_done) -> WindowOutput:
    from .trust import audit_window
    worker = ENGINES[engine]()
    # FastPathEngine produces an entire window at once. Its progress is
    # reported by the parent once the audit and checkpoint are complete.
    notify = (lambda n: None) if engine == FastPathEngine.name else page_done
    output = worker.run_window(ctx, pages, check_cancel, notify)
    audit_window(ctx, output, getattr(worker, "ocr_lines", {}), check_cancel)
    return output
