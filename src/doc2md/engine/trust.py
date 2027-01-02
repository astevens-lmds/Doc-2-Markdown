"""Audit a page in its worker. Only small counts and review findings survive the window."""
from __future__ import annotations

import html
import re
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from contextlib import nullcontext
from dataclasses import dataclass
from statistics import median_low


LOSS_THRESHOLD = 0.02
# Intact pages lose 0 characters on every fixture, so a small absolute floor is affordable:
# it catches a dropped short line (a dose, an allergy) that stays under the ratio.
MIN_LOST_CHARS = 15
MIN_LOST_CHARS_WITH_DIGIT = 8
# Allow modest OCR drift and different character widths on a shared footer.
_STAMP_X_TOLERANCE = .04
# Vision can garble trailing digits or read a stamp upside down. Never
# reverse or substitute characters to obtain a label from these cells.
_DAMAGED_STAMP = re.compile(r"[A-Z]{1,12}[-_]\d{4,10}[^\W\d_]{1,4}|\d{5,10}[-_][A-Z][A-Z0-9]{1,11}")
# Base-14 PDF fonts can map a bullet to a middle dot. Keep decimal middle dots.
_BULLET = re.compile(r"(?m)^[ \t]*(?:[•●○◦▪▫■□‣⁃∙]|·(?=\s))")
_NUMERIC_PAIR = re.compile(r"(?=(\d[$/.%]|[$/.%]\d))")
_PROTECTED_MARGIN = re.compile(
    r"\b(?:patient|date|d\.?\s*o\.?\s*[bs]|m\.?\s*r\.?\s*n|medical record)(?![a-z])"
    r"|confidential|protective[\s‐‑–—-]*order|attorneys?['’]?\s+eyes\s+only"
    r"|\d{4}|\d{1,2}\s*[/.-]\s*\d{1,2}"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[\s.,/-]+\d"
    r"|\d(?:st|nd|rd|th)?[\s.,/-]+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)",
    re.I,
)


@dataclass(frozen=True)
class Line:
    text: str
    left: float
    right: float
    y: float
    size: int = 0
    spans: tuple = ()


def _position(parts, offset):
    """Locate a label within the original PDF span or OCR cell, before layout."""
    for span in parts:
        if offset < len(span.text):
            # OCR returns a box for the entire cell, even with a shared legend.
            return span.left + (span.right - span.left) * offset / len(span.text), span.y
        offset -= len(span.text)
    raise ValueError("Offset outside source line")


def pdf_lines(page, *, display=False):
    import pymupdf

    box = page.rect if display else page.cropbox
    width, height = box.width, box.height
    matrix = page.rotation_matrix if display else None

    def bounds(item):
        return pymupdf.Rect(item["bbox"]) * matrix if display else item["bbox"]

    # Do not decode images for text geometry.
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block.get("lines", ()):
            spans = line["spans"]
            text = "".join(s["text"] for s in spans)
            if text.strip():
                x0, y0, x1, y1 = bounds(line)
                parts = []
                if len(spans) > 1:
                    for span in spans:
                        left, top, right, bottom = bounds(span)
                        parts.append(Line(span["text"], left / width, right / width, (top + bottom) / (2 * height)))
                yield Line(text.strip(), x0 / width, x1 / width, (y0 + y1) / (2 * height),
                           int(max(s["size"] for s in spans)), tuple(parts))


def ocr_lines(page):
    """Retain original recognition cells, before Docling layout / Markdown selection."""
    if page.size is None:
        return
    width, height = page.size.width, page.size.height
    for cell in page.cells:
        box = cell.to_bounding_box().to_top_left_origin(page_height=height)
        yield Line(cell.orig or cell.text, box.l / width, box.r / width, (box.t + box.b) / (2 * height))


def _band(y):
    return "top" if y <= .08 else "bottom" if y >= .92 else None


def _stamp_band(y):
    # Text is measured at its centre, a few points above the printed baseline.
    return "top" if y <= .12 else "bottom" if y >= .875 else None


def _margin_rows(lines):
    """Group nearby words, retaining context across column gaps and wrapped lines."""
    margin = sorted((line for line in lines if any(_stamp_band(s.y) for s in line.spans or (line,))),
                    key=lambda line: line.y)
    i = 0
    recent = []
    while i < len(margin):
        start = i
        while i < len(margin) and margin[i].y - margin[start].y <= .005:
            i += 1
        row = []
        for line in sorted(margin[start:i], key=lambda line: line.left):
            if not row or line.left - row[-1][-1].right > .025:
                row.append([])
            parts = row[-1]
            if parts:
                parts.append(Line(" ", parts[-1].right, line.left, line.y))
            parts.extend(line.spans or (line,))
        # Forms often have staggered baselines in adjacent columns. Look for
        # the nearest row above this field, even if another column intervenes.
        recent = [cell for cell in recent if margin[start].y - cell.y <= .035]
        cells = [Line("".join(s.text for s in parts).strip(), parts[0].left, parts[-1].right,
                      parts[0].y, spans=tuple(parts)) for parts in row]
        for j, cell in enumerate(cells):
            left = cells[j - 1] if j else None
            above = next((c for c in reversed(recent)
                          if abs(c.left - cell.left) <= .02 or abs(c.right - cell.right) <= .02), None)
            yield cell, left, above
        recent.extend(cells)


def _citation_cells(rows):
    """A column of references has another aligned column on the same rows."""
    from .pdf_engines import _BATES

    columns = defaultdict(list)
    descriptions = {}
    numbers = {}
    for cell, left, _ in rows:
        match = _BATES.fullmatch(cell.text)
        if left and match:
            columns[round(left.left, 2), round(cell.left, 2), match[1]].append(cell)
            descriptions[cell] = re.sub(r"\d+", "#", left.text)
            numbers[cell] = int(match[2])
    citations = set()
    continuing = set()
    for column in columns.values():
        if len(column) < 3:
            continue
        # Rows arrive top to bottom. Never measure the skipped page body as
        # part of the pitch. A detached edge cell may be a real stamp.
        gaps = [b.y - a.y for a, b in zip(column, column[1:]) if _stamp_band(a.y) == _stamp_band(b.y)]
        pitch = median_low(gaps)
        if _stamp_band(column[1].y) == "top" and column[1].y - column[0].y > 1.5 * pitch:
            column = column[1:]
        if _stamp_band(column[-2].y) == "bottom" and column[-1].y - column[-2].y > 1.5 * pitch:
            column = column[:-1]
        citations.update(column)
        # Recognize a continuing chronology only with matching descriptions
        # and sequential references. A footer legend breaks that pattern.
        if _stamp_band(column[0].y) != _stamp_band(column[-1].y):
            for a, b in zip(column, column[1:]):
                if (_stamp_band(a.y) == _stamp_band(b.y) and descriptions[a] == descriptions[b]
                        and numbers[b] == numbers[a] + 1):
                    continuing.update((a, b))
    return citations, continuing


def _flag_stamp(audit, reason):
    if audit is not None and "unconfirmed_bates" not in audit.setdefault("reason_codes", []):
        audit["reason_codes"].append("unconfirmed_bates")
        audit.setdefault("reasons", []).append(reason + " Check the original.")
        audit["needs_review"] = True


def _stamps(text, lines, audit=None, warnings=None, *, deferred=None):
    from .pdf_engines import _BATES, _CITATION, _RECORD_PREFIX, find_bates, stamp_matches

    if not lines:
        label = find_bates(text)
        return [(label, None, None, False)] if label else []
    found = []
    rows = list(_margin_rows(lines))
    citations, continuing = _citation_cells(rows)
    if citations and warnings is not None:
        warnings.append("Bates references in table columns were excluded from stamp detection.")
    top = min(line.y for line in lines)
    bottom = max(line.y for line in lines)

    def outermost(y):
        return y <= top + .005 if _stamp_band(y) == "top" else y >= bottom - .005

    def report(label, reason):
        # A standalone page has no document context for filtering record IDs.
        if deferred is None:
            _flag_stamp(audit, reason)
        else:
            deferred[label.replace(" ", "")] = reason

    for cell, left, above in rows:
        if cell in citations:
            if cell not in continuing and outermost(cell.y):
                _flag_stamp(audit, "Possible Bates stamp on the outermost line was excluded as a table reference.")
            continue
        source = "".join(s.text for s in cell.spans)
        # A title across the page is not a field label. Only the adjacent
        # cell or a label directly above the value can qualify it.
        adjacent = left if left and cell.left - left.right <= .17 else None
        context = [c.text for c in (adjacent, above) if c]
        field = any(t.lower() not in {"exhibit", "report"}
                    and (_RECORD_PREFIX.fullmatch(t) or _CITATION.search(t)) for t in context)
        # Wrapped enclosure ranges, unlike patient demographics, contain
        # only references and separators.
        if above and len(_BATES.findall(above.text)) >= 2:
            field = field or not _BATES.sub("", above.text).strip(" ,;–—-")
        weak = any(t.lower() in {"report", "exhibit"} for t in context)
        if _DAMAGED_STAMP.fullmatch(cell.text):
            _flag_stamp(audit, "Possible Bates stamp has unreadable digits.")
        # Closely spaced OCR cells can be joined into a single field.
        inline = _BATES.search(cell.text)
        if inline:
            before = cell.text[:inline.start()].strip()
            if _RECORD_PREFIX.fullmatch(before) or _CITATION.fullmatch(before):
                report(inline[0], "Possible Bates stamp appears to be a record field or citation.")
        for label, offset, period in stamp_matches(source):
            x, y = _position(cell.spans, offset)
            band = _stamp_band(y)
            if not band:
                continue
            if field:
                report(label, "Possible Bates stamp appears to be a record field or citation.")
                continue
            inner = not _band(y)
            if inner and (cell.text.replace(" ", "") != label or not outermost(y)):
                report(label, "Possible inset Bates stamp is not isolated on the outermost line.")
                continue
            found.append((label, band, x, period or inner or weak))
    return found


def validated_bates(audits, pages):
    """Resolve ambiguous stamps across windows, including resumed pages."""
    from .pdf_engines import _bates_parts, consistent_bates

    candidates = {n: audit.pop("_stamps") for n, audit in audits.items() if "_stamps" in audit}
    occurrences = Counter(label for stamps in candidates.values() for label in {s[0] for s in stamps})

    def placement(n, label, band):
        prefix, width, value = _bates_parts(label)
        return prefix, width, value - n, band

    placements = defaultdict(list)
    for n, stamps in candidates.items():
        for label, band, x, _ in stamps:
            if band and occurrences[label] == 1:
                placements[placement(n, label, band)].append(x)
    for positions in placements.values():
        positions.sort()

    labels = {}
    for n, stamps in candidates.items():
        scores = {}
        stamps = [stamp for stamp in stamps if occurrences[stamp[0]] == 1]
        for label, band, x, needs_support in stamps:
            if not needs_support and len(stamps) == 1:
                labels[n] = label
                continue
            # Compare against other pages in the same column, margin and numbering sequence.
            key = placement(n, label, band)
            positions = placements[key]
            left, right = x - _STAMP_X_TOLERANCE, x + _STAMP_X_TOLERANCE
            same_page = sum(1 for other, side, pos, _ in stamps
                            if side == band and left <= pos <= right and placement(n, other, side) == key)
            support = bisect_right(positions, right) - bisect_left(positions, left) - same_page
            if support > 0:
                scores[label] = max(scores.get(label, 0), support)
        if scores:
            best = max(scores.values())
            winners = [label for label, score in scores.items() if score == best]
            if len(winners) == 1:
                labels[n] = winners[0]
    validated = consistent_bates(labels, pages)
    # Record fields and inset text only need review when they could account
    # for a missing stamp. Count each value once per page, across windows.
    suppressed = {n: audit.pop("_suppressed") for n, audit in audits.items() if "_suppressed" in audit}
    for n, values in suppressed.items():
        occurrences.update(values.keys() - {s[0] for s in candidates.get(n, ())})
    # A duplicate within a numbered series is evidence of a missing label.
    # A constant identifier on its own is not.
    numbers = {_bates_parts(label) for stamps in candidates.values() for label, *_ in stamps}

    def needs_review(label):
        if occurrences[label] == 1:
            return True
        prefix, width, value = _bates_parts(label)
        return any((prefix, width, value + step) in numbers for step in (-1, 1))

    for n in (candidates.keys() | suppressed.keys()) - validated.keys():
        for value, reason in suppressed.get(n, {}).items():
            if occurrences[value] == 1:
                _flag_stamp(audits[n], reason)
                break
        else:
            if any(needs_review(label) for label, *_ in candidates.get(n, ())):
                _flag_stamp(audits[n], "Possible Bates stamp could not be confirmed.")
    return validated


def normalize(text):
    """Ignore formatting while retaining decimal points, dates, signs and units."""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?m)^[ \t]*\|(?:[ \t]*:?-{3,}:?[ \t]*\|)+[ \t]*$", "", text)
    text = re.sub(r"<!--[^>]*-->|<br\s*/?>|(?m:^\s*#{1,6}\s+)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"[\s*_`|\\\u00ad]", "", text)


def audit_window(ctx, output, ocr, check_cancel):
    import pymupdf

    digital = {p.number for p in output.pages if ctx.source_kind == "pdf"
               and ctx.kinds.get(p.number) == "text" and not ctx.force_ocr
               and p.number not in ocr}
    with (pymupdf.open(ctx.path) if digital else nullcontext()) as pdf:
        for p in output.pages:
            check_cancel()
            if p.number in digital:
                page = pdf[p.number - 1]
                lines = list(pdf_lines(page))
                source = page.get_text()
            else:
                lines = ocr.get(p.number, [])
                # Tesseract emits its plain text directly, with no layout pass.
                source = "\n".join(line.text for line in lines)
                if p.engine == "pymupdf" and p.status == "ok":
                    source = p.raw_ocr if p.raw_ocr is not None else p.text
                    p.raw_ocr = None
                    lines = []
            audit_page(p, source, lines, ctx)
            if p.status == "ok":
                # Even after a layout fallback, prefer available recognition
                # geometry. It must never drive edits to the fallback text.
                stamp_lines = ocr.get(p.number) or lines
                if p.number in digital and page.rotation:
                    # Only stamps use display coordinates. Layout edits use the original PDF axes.
                    stamp_lines = list(pdf_lines(page, display=True))
                deferred = {}
                stamps = _stamps(p.text, stamp_lines, p.audit, output.warnings, deferred=deferred)
                if deferred:
                    p.audit["_suppressed"] = deferred
                if stamps:
                    p.audit["_stamps"] = stamps


def audit_page(p, source, lines, ctx):
    # Reading order can change across columns or table rows. Count multiplicity
    # rather than charging a whole moved block as missing.
    source = _BULLET.sub("", source)
    markdown = html.unescape(p.text)
    expected = Counter(normalize(source))
    missing = expected - Counter(normalize(markdown))
    digits = sum(count for char, count in missing.items() if char.isdigit())
    p.audit = dict(source_chars=expected.total(), lost_chars=missing.total(), lost_digits=digits,
                   reasons=[], reason_codes=[], pleading_numbers_removed=0, running_lines_removed=0)
    if digits == 1:
        # Compare actual neighbors before whitespace normalization joins lines.
        pairs = Counter(_NUMERIC_PAIR.findall(source)) - Counter(_NUMERIC_PAIR.findall(markdown))
        if any(missing[c] for pair in pairs for c in pair if c.isdigit()):
            p.audit["_numeric_loss"] = True
    if p.status == "failed":
        p.audit["reasons"].append("OCR or extraction failed")
    if p.fallback:
        p.audit["reasons"].append("Used fallback OCR")
    if not ctx.keep_pleading_numbers:
        remove_pleading(p, lines)
    if ctx.strip_repeated_headers_footers:
        p.audit["_bands"] = margin_candidates(p, lines, ctx.bates_prefix)
    if p.engine == "docling":
        if ctx.kinds.get(p.number) == "text" and not ctx.force_ocr:
            if ctx.detect_headers:
                p.audit["_headings"] = heading_sizes(p, lines)
        else:
            cells = noisy_cells(p.text)
            if cells:
                p.audit["reason_codes"].append("ocr_numeric_cells")
                p.audit["reasons"].append("Unexpected OCR characters in numeric table cells: " + ", ".join(cells))
    if p.number in ctx.untrusted:
        p.audit["reason_codes"].extend(["broken_font", "untrusted_digits"])
        p.audit["reasons"].append("Unreliable PDF digit mapping. Check the OCR numbers against the original.")
    if p.engine == "docling" and p.text and not source.strip():
        p.audit["reasons"].append("Source text unavailable for comparison")


def finish_audit(audit):
    ratio = audit["lost_chars"] / max(1, audit["source_chars"])
    audit["lost_ratio"] = ratio
    lost = audit["lost_chars"]
    if ratio >= LOSS_THRESHOLD:
        audit["reasons"].append(f"About {ratio:.0%} of this page's text did not make it into the Markdown")
    elif lost >= MIN_LOST_CHARS or (audit["lost_digits"] >= 1 and lost >= MIN_LOST_CHARS_WITH_DIGIT):
        # A short dropped line (a dose, an allergy) on a dense page stays under the ratio.
        audit["reasons"].append(f"{lost} characters of this page's text did not make it into the Markdown")
    numeric_loss = audit.pop("_numeric_loss", False)
    if audit["lost_digits"] >= 2 or numeric_loss:
        audit["reasons"].append("Digits missing from the Markdown. Check numbers against the original.")
    removed = audit["running_lines_removed"]
    if removed:
        audit["reasons"].append(f"{removed} repeated margin line{'s' if removed != 1 else ''} removed")
    audit["needs_review"] = bool(audit["reasons"])
    return audit


def _plain(text):
    return " ".join(re.sub(r"^#{1,6}\s+", "", text.strip()).replace("**", "").replace("\\_", "_").split())


def labels(text, prefix=""):
    """Broad matches for protecting margin lines only, never for reporting stamps."""
    from .pdf_engines import _BATES, _NOT_BATES

    custom = re.compile(r"(?<![A-Za-z0-9])" + re.escape(prefix) + r"[ _-]?\d+(?!\d)") if prefix else None
    found = {}
    for line in text.splitlines():
        line = _plain(line).replace("`", "")
        matches = {m.start(): m.group() for m in _BATES.finditer(line)
                   if not _NOT_BATES.intersection(re.split("[_-]", m.group(1)))
                   and not re.search(r"\b(?:MRN|DOB|NPI|ACCT)[:# ]+\s*$", line[:m.start()])}
        if custom:
            matches.update({m.start(): m.group() for m in custom.finditer(line)})
        for pos in sorted(matches):
            found[matches[pos]] = None
    return list(found)


def _pleading(lines):
    column = sorted((line for line in lines if line.left < .085 and line.right <= .105),
                    key=lambda line: line.y)
    if len(column) < 6 or column[0].y > .2 or column[-1].y < .8:
        return set()
    if any(line.text.strip() != str(n) for n, line in enumerate(column, 1)):
        return set()
    if all(max(coords) - min(coords) > .008 for coords in
           ([line.left for line in column], [line.right for line in column])):
        return set()
    step = (column[-1].y - column[0].y) / (len(column) - 1)
    if any(abs(b.y - a.y - step) > step * .2 for a, b in zip(column, column[1:])):
        return set()
    # Require a clear gutter, and reject possible row indices / ambiguous
    # copies of the same number elsewhere on the sheet.
    body = [line for line in lines if line.left >= .085]
    numbers = {line.text for line in column}
    gutter = max(c.right for c in column) + .035
    if not body or any(line.left < gutter or line.text in numbers for line in body):
        return set()
    return numbers


def _replace(page, edits):
    """Edit disjoint ranges, keeping deferred Tier 0 heading offsets correct."""
    pieces, last = [], 0
    for start, end, replacement in sorted(edits):
        pieces.extend((page.text[last:start], replacement))
        last = end
    pieces.append(page.text[last:])
    page.text = "".join(pieces)
    page.headers = [[offset + sum(len(s) - (b - a) for a, b, s in edits if b <= offset), size]
                    for offset, size in page.headers if not any(a <= offset < b for a, b, _ in edits)]


def _ranges(text):
    offset = 0
    for row in text.splitlines(keepends=True):
        yield offset, offset + len(row), row
        offset += len(row)


def remove_pleading(page, lines):
    numbers = _pleading(lines)
    if not numbers or page.triage == "digital_complex" or any(
            row.lstrip().startswith("|") for row in page.text.splitlines()):
        return
    matches = [(a, b, row.strip()) for a, b, row in _ranges(page.text) if row.strip() in numbers]
    if len(matches) != len(numbers) or {v for _, _, v in matches} != numbers:
        return
    _replace(page, [(a, b, "") for a, b, _ in matches])
    page.audit["pleading_numbers_removed"] = len(matches)
    page.audit["source_chars"] -= sum(map(len, numbers))


def margin_candidates(page, lines, prefix):
    """Unique whole lines only, with source geometry. Never match by substring."""
    source_counts = Counter(_plain(line.text) for line in lines)
    emitted = Counter(_plain(row) for row in page.text.splitlines())
    result = {}
    for line in lines:
        band = _band(line.y)
        key = _plain(line.text)
        if (band and key and source_counts[key] == emitted[key] == 1 and not key.startswith("|")
                and not _PROTECTED_MARGIN.search(key) and not labels(key, prefix)):
            result[key] = band
    return result


def repeated_lines(candidates):
    """Keep the first copy in each run, even when a run crosses checkpoints."""
    remove = {}
    for n, lines in candidates.items():
        for key, band in lines.items():
            if all(candidates.get(i, {}).get(key) == band for i in (n + 1, n + 2)):
                for i in (n + 1, n + 2):
                    remove.setdefault(i, set()).add(key)
    return remove


def noisy_cells(text):
    found = []
    for row_number, row in enumerate(text.splitlines(), 1):
        if not row.strip().startswith("|") or row.count("|") < 2:
            continue
        for column, value in enumerate(row.strip().strip("|").split("|"), 1):
            value = value.strip()
            if not re.match(r"^[<>=~+()$€£−–\s-]*\d", value):
                continue
            if any(not ch.isascii() and not ch.isspace() and ch not in "€£¥°±×÷µμ²³≤≥–—−‰"
                   for ch in value):
                found.append(f"line {row_number}, column {column} ({value})")
    return found


def heading_sizes(page, lines):
    sizes = {}
    for line in lines:
        if line.size:
            sizes.setdefault(_plain(line.text), set()).add(line.size)
    result = {}
    for row in page.text.splitlines():
        key = _plain(row)
        if row.startswith("## ") and len(sizes.get(key, ())) == 1:
            result[key] = next(iter(sizes[key]))
    return result


def finalize(run, windows, audits, sizes, check_cancel):
    """Finish edits before PageSet assembly. Keep raw windows reusable on resume."""
    from .pdf_engines import header_levels
    from ..errors import ConversionFailed

    remove = repeated_lines({n: a.pop("_bands", {}) for n, a in audits.items()})
    headings = {n: a.pop("_headings", {}) for n, a in audits.items()}
    sizes.update(size for mapping in headings.values() for size in mapping.values())
    levels = header_levels(sizes)
    # A single observed size gives no evidence of a hierarchy. Preserve ##.
    changed = set(remove)
    if len(sizes) > 1:
        changed.update(n for n, mapping in headings.items() if mapping)
    for start, stop in windows:
        if changed.isdisjoint(range(start, stop + 1)):
            continue
        check_cancel()
        name = run.window_name(start, stop)
        loaded = run.load_window(name)
        if loaded is None:
            raise ConversionFailed("Page checkpoint unavailable during review")
        for p in loaded[3]:
            n = p.number
            edits = []
            for a, b, row in _ranges(p.text):
                key = _plain(row)
                if key in remove.get(n, ()):
                    edits.append((a, b, ""))
                    audits[n]["running_lines_removed"] += 1
                    audits[n]["source_chars"] -= len(normalize(_BULLET.sub("", key)))
                elif len(sizes) > 1 and row.startswith("## ") and key in headings[n]:
                    edits.append((a, a + 2, "#" * levels(headings[n][key])))
            if edits:
                _replace(p, edits)
        run.save_final(name, loaded)
    for audit in audits.values():
        if audit:
            finish_audit(audit)
    return remove


def _text_contains_bates(text: str, label: str) -> bool:
    """True when ``text`` contains ``label`` as a standalone Bates token."""
    from .pdf_engines import _bates_parts

    cleaned = text.replace("*", "").replace("`", "").replace("\\_", "_")
    parts = _bates_parts(label)
    if parts is None:
        return label in cleaned
    prefix, width, value = parts
    digits = str(value).zfill(width)
    sep = label[len(prefix):len(label) - len(digits)]
    if sep:
        pattern = re.escape(prefix) + r"[\s" + re.escape(sep) + r"]?" + re.escape(digits)
    else:
        pattern = re.escape(prefix) + r"\s?" + re.escape(digits)
    return bool(re.search(r"(?<![A-Za-z0-9])" + pattern + r"(?![A-Za-z0-9])", cleaned))


def strip_rerun_margins(body_text: str, page_report, target_keys, *, bates_prefix: str = ""):
    """Apply previously detected repeated header/footer strip targets to a single re-run page.

    Never strips protected lines (dates, patient IDs, confidentiality/protective order
    notices), table rows, or Bates stamps (including ``bates_prefix``). Never empties a
    non-empty page. Returns ``(updated_body_text, updated_page_report, removed_count)``.
    """
    from dataclasses import replace

    safe_targets = {
        key for key in target_keys
        if isinstance(key, str) and key and not key.startswith("|")
        and not _PROTECTED_MARGIN.search(key) and not labels(key, bates_prefix)
    }
    if not safe_targets or not body_text:
        return body_text, page_report, 0

    raw_lines = body_text.splitlines(keepends=True)
    emitted = Counter(_plain(row) for row in raw_lines)
    nonempty_idx = [i for i, row in enumerate(raw_lines) if row.strip()]
    margin_idx = set(nonempty_idx[:4] + nonempty_idx[-4:])

    kept = []
    removed_count = 0
    removed_norm_chars = 0
    for i, row in enumerate(raw_lines):
        key = _plain(row)
        if i in margin_idx and key in safe_targets and emitted[key] == 1:
            removed_count += 1
            removed_norm_chars += len(normalize(_BULLET.sub("", key)))
        else:
            kept.append(row)

    if not removed_count:
        return body_text, page_report, 0

    cleaned = re.sub(r"\n{3,}", "\n\n", "".join(kept)).strip()
    if not cleaned:
        # Never turn a non-empty page empty by stripping its only text.
        return body_text, page_report, 0

    new_source_chars = max(0, page_report.source_chars - removed_norm_chars)
    new_lost_ratio = page_report.lost_chars / max(1, new_source_chars)
    new_removed = page_report.running_lines_removed + removed_count
    reasons = [
        r for r in page_report.reasons
        if not re.fullmatch(r"\d+ repeated margin lines? removed", r)
    ]
    if new_lost_ratio >= LOSS_THRESHOLD:
        reasons = [
            r for r in reasons
            if not re.fullmatch(r"About \d+% of this page's text did not make it into the Markdown", r)
            and not re.fullmatch(r"\d+ characters of this page's text did not make it into the Markdown", r)
        ]
        reasons.append(f"About {new_lost_ratio:.0%} of this page's text did not make it into the Markdown")
    reasons.append(f"{new_removed} repeated margin line{'s' if new_removed != 1 else ''} removed")
    updated_report = replace(
        page_report,
        source_chars=new_source_chars,
        lost_ratio=new_lost_ratio,
        running_lines_removed=new_removed,
        reasons=list(dict.fromkeys(reasons)),
        needs_review=True,
    )
    return cleaned, updated_report, removed_count


def reconcile_rerun_bates(
    page_report,
    body_text: str,
    *,
    prev_bates,
    other_bates: dict,
    total_selected: int,
    stamp_candidates=(),
    prev_status: str = "ok",
):
    """Reconcile Bates labels and flags for one re-run page against the stored document series.

    A wrong Bates label is worse than a missing one, and a missing label must leave
    a visible per-page flag. Never alters any other page's label or flags.
    """
    from dataclasses import replace
    from .pdf_engines import _bates_parts, consistent_bates

    page_num = page_report.number
    prev_label = prev_bates[0] if prev_bates else None
    candidates = list(stamp_candidates or ())
    seen_in_cands = {c[0] for c in candidates}
    for lbl in (page_report.bates or ()):
        if lbl not in seen_in_cands:
            candidates.append((lbl, None, None, False))
            seen_in_cands.add(lbl)
    candidate_labels = list(dict.fromkeys(c[0] for c in candidates))

    reasons = list(page_report.reasons)
    reason_codes = list(page_report.reason_codes)

    def _clear_unconfirmed():
        nonlocal reasons, reason_codes
        reason_codes = [c for c in reason_codes if c != "unconfirmed_bates"]
        reasons = [
            r for r in reasons
            if not r.startswith("Possible Bates stamp")
            and not r.startswith("Possible inset Bates stamp")
            and not r.startswith("Previous Bates label ")
            and not r.startswith("No Bates label detected on this re-run page")
        ]

    def _set_unconfirmed(message):
        nonlocal reasons
        if "unconfirmed_bates" not in reason_codes:
            reason_codes.append("unconfirmed_bates")
        reasons = [
            r for r in reasons
            if r != "Possible Bates stamp could not be confirmed. Check the original."
        ]
        if message not in reasons:
            reasons.append(message)

    if prev_label is not None:
        if prev_label in candidate_labels or (not candidate_labels and _text_contains_bates(body_text, prev_label)):
            final_bates = [prev_label]
            _clear_unconfirmed()
        else:
            final_bates = []
            if candidate_labels:
                _set_unconfirmed(
                    f"Previous Bates label {prev_label} did not match after re-run; label dropped. Check the original."
                )
            else:
                _set_unconfirmed(
                    f"Previous Bates label {prev_label} was not found after re-run. Check the original."
                )
    elif total_selected <= 1:
        final_bates = list(page_report.bates or ())
    else:
        other_values = set(other_bates.values())
        other_series = {
            (parts[0], parts[1], parts[2] - n)
            for n, lbl in other_bates.items()
            for parts in (_bates_parts(lbl),)
            if parts is not None
        }
        passing = []
        for cand in candidate_labels:
            if cand in other_values:
                continue
            parts = _bates_parts(cand)
            if parts is None:
                continue
            cand_entries = [c for c in candidates if c[0] == cand]
            if cand_entries and all(c[3] for c in cand_entries):
                if (parts[0], parts[1], parts[2] - page_num) not in other_series:
                    continue
            trial = dict(other_bates)
            trial[page_num] = cand
            validated = consistent_bates(trial, total_selected)
            if validated.get(page_num) == cand and all(validated.get(k) == v for k, v in other_bates.items()):
                passing.append(cand)
        if len(passing) == 1:
            final_bates = [passing[0]]
            _clear_unconfirmed()
        else:
            final_bates = []
            if candidate_labels:
                _set_unconfirmed("Possible Bates stamp could not be confirmed. Check the original.")
            elif other_bates and prev_status == "failed" and page_report.status != "blank":
                _set_unconfirmed("No Bates label detected on this re-run page. Check the original.")

    reasons = list(dict.fromkeys(reasons))
    reason_codes = list(dict.fromkeys(reason_codes))
    return replace(
        page_report,
        bates=final_bates,
        reasons=reasons,
        reason_codes=reason_codes,
        needs_review=bool(reasons),
    )
