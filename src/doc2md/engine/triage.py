"""Per-page triage for PDFs and scanned images.

Every page is assigned one of five deterministic classes:

* ``digital_clean``   born-digital prose (including clean multi-column layouts) with intact fonts (Tier 0: pymupdf4llm)
* ``digital_complex`` born-digital with tables (ruled or borderless) (Tier 1: Docling)
* ``scan_standard``   scanned raster page or digital page requiring OCR for suspect fonts (Tier 1: Docling)
* ``scan_hard``       faint, low-contrast, skewed, noisy fax, or handwriting-heavy scan (Tier 1 now; Tier 2 hook for 3c)
* ``blank``           truly empty or uniformly white page

Clean digital pages never render a pixmap during triage, keeping classification
sub-millisecond per page on large text PDFs.
"""
from __future__ import annotations

from dataclasses import dataclass

DIGITAL_CLEAN = "digital_clean"
DIGITAL_COMPLEX = "digital_complex"
SCAN_STANDARD = "scan_standard"
SCAN_HARD = "scan_hard"
BLANK = "blank"

TRIAGE_CLASSES = (DIGITAL_CLEAN, DIGITAL_COMPLEX, SCAN_STANDARD, SCAN_HARD, BLANK)
SCANNED_CLASSES = frozenset({SCAN_STANDARD, SCAN_HARD})
TIER1_CLASSES = frozenset({DIGITAL_COMPLEX, SCAN_STANDARD, SCAN_HARD})


@dataclass(frozen=True)
class PageTriage:
    kind: str                        # legacy coarse kind: text | scan | faint | blank
    triage: str                      # digital_clean | digital_complex | scan_standard | scan_hard | blank
    reasons: tuple[str, ...] = ()
    skew_deg: float = 0.0
    low_contrast: bool = False
    noisy: bool = False
    orientation: str = "portrait"    # portrait | landscape


def _page_orientation(width: float, height: float) -> str:
    return "landscape" if width > height * 1.05 else "portrait"


def detect_mixed_orientations(page_dims: dict[int, tuple[float, float]]) -> set[int]:
    """Return page numbers whose portrait/landscape orientation differs from the document majority."""
    if len(page_dims) < 2:
        return set()
    orientations = {n: _page_orientation(w, h) for n, (w, h) in page_dims.items()}
    portrait = sum(1 for o in orientations.values() if o == "portrait")
    landscape = len(orientations) - portrait
    if portrait == 0 or landscape == 0:
        return set()
    majority = "portrait" if portrait >= landscape else "landscape"
    return {n for n, o in orientations.items() if o != majority}


def _image_coverage(page) -> float:
    """Fraction of page area covered by embedded raster images (capped at 1.0)."""
    rect = page.rect
    page_area = rect.width * rect.height
    if page_area <= 0:
        return 0.0
    covered = 0.0
    try:
        infos = page.get_image_info(xrefs=False)
    except Exception:
        return 0.0
    for info in infos:
        bbox = info.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        x0 = max(rect.x0, float(bbox[0]))
        y0 = max(rect.y0, float(bbox[1]))
        x1 = min(rect.x1, float(bbox[2]))
        y1 = min(rect.y1, float(bbox[3]))
        if x1 > x0 and y1 > y0:
            covered += (x1 - x0) * (y1 - y0)
    return min(1.0, covered / page_area)


def _has_table_grid(page) -> bool:
    """Detect ruled tables from vector drawing primitives (fast, no rendering)."""
    try:
        drawings = page.get_drawings()
    except Exception:
        return False
    if not drawings:
        return False
    h_lines = []
    v_lines = []
    rects = []
    for d in drawings:
        for item in d.get("items", ()):
            op = item[0]
            if op == "l":
                p1, p2 = item[1], item[2]
                dx, dy = abs(p2.x - p1.x), abs(p2.y - p1.y)
                if dy <= 2.0 and dx >= 40.0:
                    h_lines.append((min(p1.x, p2.x), max(p1.x, p2.x), (p1.y + p2.y) * 0.5))
                elif dx <= 2.0 and dy >= 14.0:
                    v_lines.append(((p1.x + p2.x) * 0.5, min(p1.y, p2.y), max(p1.y, p2.y)))
            elif op == "re":
                r = item[1]
                if r.width >= 20.0 and r.height >= 10.0:
                    rects.append(r)
                    # A rectangle contributes two horizontal and two vertical borders
                    h_lines.append((r.x0, r.x1, r.y0))
                    h_lines.append((r.x0, r.x1, r.y1))
                    v_lines.append((r.x0, r.y0, r.y1))
                    v_lines.append((r.x1, r.y0, r.y1))
    # Deduplicate close coordinates (~3 pt tolerance)
    distinct_h = _distinct_coords([y for _, _, y in h_lines], tol=3.0)
    distinct_v = _distinct_coords([x for x, _, _ in v_lines], tol=3.0)
    if len(distinct_h) >= 3 and len(distinct_v) >= 3:
        return True
    if len(rects) >= 4:
        rx = _distinct_coords([r.x0 for r in rects], tol=5.0)
        ry = _distinct_coords([r.y0 for r in rects], tol=5.0)
        if len(rx) >= 2 and len(ry) >= 2:
            return True
    return False


def _distinct_coords(values: list[float], tol: float = 3.0) -> list[float]:
    if not values:
        return []
    out = []
    for v in sorted(values):
        if not out or v - out[-1] > tol:
            out.append(v)
    return out


def _analyze_words_layout(page, top_margin: float, bot_margin: float) -> tuple[bool, bool]:
    """Use fast C-level ``get_text('words')`` to detect 2-column gutters and borderless tables."""
    rect = page.rect
    w = rect.width
    try:
        words = page.get_text("words")
    except Exception:
        return False, False
    if len(words) < 8:
        return False, False

    # Merge adjacent words on the same visual y-row within normal word spacing (< 14 pt)
    body_words = [
        (float(x0), float(y0), float(x1), float(y1), txt)
        for x0, y0, x1, y1, txt, *_ in words
        if float(y1) > top_margin and float(y0) < bot_margin and txt.strip()
    ]
    if len(body_words) < 6:
        return False, False

    rows: list[list[list]] = []
    for x0, y0, x1, y1, txt in sorted(body_words, key=lambda item: (item[1], item[0])):
        if rows and abs(y0 - rows[-1][0][1]) <= 6.0:
            rows[-1].append([x0, y0, x1, y1, txt])
        else:
            rows.append([[x0, y0, x1, y1, txt]])

    merged_rows = []
    for row in rows:
        row.sort(key=lambda item: item[0])
        segs = [row[0]]
        for item in row[1:]:
            prev = segs[-1]
            if item[0] - prev[2] < 14.0:
                prev[2] = max(prev[2], item[2])
                prev[1] = min(prev[1], item[1])
                prev[3] = max(prev[3], item[3])
                prev[4] = prev[4] + " " + item[4]
            else:
                segs.append(item)
        merged_rows.append(segs)

    mid_x = rect.x0 + w * 0.5
    two_col_rows = 0
    left_chars = 0
    right_chars = 0
    wide_rows = 0
    for segs in merged_rows:
        if len(segs) == 2:
            lb, rb = segs
            if (rb[0] - lb[2] >= 20.0
                    and lb[2] < mid_x + w * 0.12
                    and rb[0] > mid_x - w * 0.12
                    and len(lb[4]) >= 8 and len(rb[4]) >= 8):
                two_col_rows += 1
                left_chars += len(lb[4])
                right_chars += len(rb[4])
        elif len(segs) >= 3:
            if all(segs[i + 1][0] - segs[i][2] >= 12.0 for i in range(len(segs) - 1)):
                wide_rows += 1

    multi_col = two_col_rows >= 3 and left_chars >= 40 and right_chars >= 40
    borderless_table = (not multi_col) and wide_rows >= 3
    return multi_col, borderless_table


def _analyze_blocks_fast(page, blocks) -> tuple[bool, bool, int]:
    """Fast layout check from ``get_text('blocks')``; only calls ``get_text('words')``
    when block geometry hints at multi-column or tabular layout."""
    rect = page.rect
    w, h = rect.width, rect.height
    if w <= 0 or h <= 0:
        return False, False, 0
    top_margin, bot_margin = rect.y0 + h * 0.08, rect.y1 - h * 0.08

    body_blocks = []
    body_chars = 0
    needs_word_check = False
    for b in blocks:
        if len(b) < 7 or b[6] != 0:
            continue
        x0, y0, x1, y1, txt = float(b[0]), float(b[1]), float(b[2]), float(b[3]), str(b[4]).strip()
        if not txt:
            continue
        if y1 > top_margin and y0 < bot_margin:
            body_chars += len(txt)
            body_blocks.append((x0, y0, x1, y1, txt))
            bw = x1 - x0
            bh = y1 - y0
            lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
            # Two fast signals that PyMuPDF merged side-by-side columns/cells into one block:
            # (a) multiple \n lines packed into a single visual row height (< 9.5 pt per line), or
            # (b) a wide multi-line block whose average line length is much narrower than the block.
            if len(lines) >= 2 and bh / len(lines) < 9.5:
                needs_word_check = True
            elif bw > w * 0.55 and len(lines) >= 6:
                avg_len = sum(len(ln) for ln in lines) / len(lines)
                if avg_len * 6.5 < bw * 0.65:
                    needs_word_check = True

    if not needs_word_check and len(body_blocks) >= 2:
        # Check whether any two body blocks sit side-by-side with overlapping y-ranges.
        for i, a in enumerate(body_blocks):
            for b in body_blocks[i + 1:]:
                if min(a[3], b[3]) - max(a[1], b[1]) >= 8.0:
                    if b[0] - a[2] >= 12.0 or a[0] - b[2] >= 12.0:
                        needs_word_check = True
                        break
            if needs_word_check:
                break

    if not needs_word_check:
        return False, False, body_chars

    multi_col, borderless = _analyze_words_layout(page, top_margin, bot_margin)
    return multi_col, borderless, body_chars


def _has_broken_fonts(text: str, page, fitz) -> bool:
    """Detect undecodable characters and suspect digit mappings without rendering."""
    import re
    import unicodedata
    if not text.isascii() and any(ch == "\ufffd" or unicodedata.category(ch) == "Co" for ch in text):
        return True
    fonts = page.get_fonts()
    # Base-14 and simple fonts with standard encodings have a usable built-in
    # map even without a ToUnicode stream. CID fallback can look like ASCII.
    suspect = []
    for xref, _, kind, name, _, encoding, *_ in fonts:
        if not xref:
            continue
        key, value = page.parent.xref_get_key(xref, "ToUnicode")
        composite = kind == "Type0" or "CID" in kind or encoding.startswith("Identity")
        if key == "null" and not composite and encoding in ("WinAnsiEncoding", "MacRomanEncoding",
                                                            "StandardEncoding"):
            continue
        suspect.append((xref, name.split("+")[-1], composite, key, value))
    if not suspect:
        return False
    flags = fitz.TEXTFLAGS_TEXT & ~fitz.TEXT_USE_CID_FOR_UNKNOWN_UNICODE
    if "\ufffd" in page.get_text(flags=flags):
        return True

    def font_id(name):
        # Font descriptors and traces use different separators and subset tags.
        return "".join(ch for ch in name.split("+")[-1] if ch.isalnum()).casefold()

    traces = page.get_texttrace()
    for xref, name, composite, key, value in suspect:
        glyphs = [(code, gid) for span in traces if font_id(span["font"]) == font_id(name)
                  for code, gid, *_ in span["chars"]]
        if not glyphs:
            continue
        digits = [(code, gid) for code, gid in glyphs if 48 <= code <= 57]
        if not digits and key == "null" and not composite:
            continue
        if any(gid <= 0 for _, gid in digits):
            return True
        if composite and digits:
            # An omitted CIDToGIDMap defaults to Identity. Explicit maps
            # must be valid pairs of bytes, or the Identity name.
            _, descendants = page.parent.xref_get_key(xref, "DescendantFonts")
            ref = re.match(r"\[\s*(\d+)\s+\d+\s+R", descendants)
            if not ref:
                return True
            map_type, mapping = page.parent.xref_get_key(int(ref[1]), "CIDToGIDMap")
            if map_type == "xref":
                raw = page.parent.xref_stream(int(mapping.split()[0]))
                if not raw or len(raw) % 2:
                    return True
            elif map_type != "null" and mapping != "/Identity":
                return True
        if key == "xref":
            stream = page.parent.xref_stream(int(value.split()[0])) or b""
            if b"beginbf" not in stream and b"usecmap" not in stream:
                return True
        elif composite or key != "null":
            return True
        # A syntactically valid CMap can still swap two digits. Cross-check
        # glyph IDs against the embedded font's independent Unicode cmap.
        try:
            data = page.parent.extract_font(xref)[3]
            font = fitz.Font(fontbuffer=data) if data else fitz.Font(name)
        except (RuntimeError, ValueError, TypeError):
            if key == "null":
                return True
            continue
        expected = {code: font.has_glyph(code) for code in range(48, 58)}
        digit_ids = set(expected.values()) - {0}
        for code, gid in glyphs:
            if code in expected and (expected[code] or key == "null") and gid != expected[code]:
                return True
            if gid in digit_ids and code not in expected:
                return True
    return False


def _analyze_grayscale(gray_np) -> tuple[bool, bool, bool, float, bool, bool]:
    """Analyze a grayscale numpy uint8 array for scanned-page difficulty.

    Returns ``(is_blank, is_faint, low_contrast, skew_deg, noisy, handwriting_heavy)``.
    """
    import numpy as np

    min_val = int(gray_np.min())
    max_val = int(gray_np.max())
    if min_val == 255:
        return True, False, False, 0.0, False, False
    if min_val >= 245:
        # Very faint marks (blank-back candidate in Phase 3a).
        return False, True, True, 0.0, False, False

    # Dynamic range & ink darkness (measured against actual ink pixels so sparse
    # crisp black-on-white scans with < 2% ink coverage are never misflagged).
    p50, p95 = np.percentile(gray_np, [50, 95])
    bg = max(float(p50), float(p95), 1.0)
    ink_mask = gray_np < (bg - 20.0)
    ink_ratio = float(ink_mask.mean())

    low_contrast = False
    if ink_ratio > 0.0002:
        dark_p10 = float(np.percentile(gray_np[ink_mask], 10))
        ink_contrast = float(bg - dark_p10)
        if dark_p10 > 155.0 or ink_contrast < 75.0:
            low_contrast = True
    elif (max_val - min_val) < 40:
        low_contrast = True

    # Salt-and-pepper / fax speckle noise: isolated dark pixels whose 4-neighbors are bright
    noisy = False
    if gray_np.shape[0] >= 32 and gray_np.shape[1] >= 32 and ink_ratio > 0.001:
        inner = ink_mask[1:-1, 1:-1]
        nbrs = (
            ink_mask[:-2, 1:-1].astype(np.uint8)
            + ink_mask[2:, 1:-1].astype(np.uint8)
            + ink_mask[1:-1, :-2].astype(np.uint8)
            + ink_mask[1:-1, 2:].astype(np.uint8)
        )
        isolated = int((inner & (nbrs == 0)).sum())
        total_ink = max(1, int(inner.sum()))
        if isolated >= 120 and (isolated / total_ink) > 0.08:
            noisy = True

    # Quick skew check (coarse projection variance sweep)
    skew_deg = 0.0
    if ink_ratio > 0.003:
        from .preprocess import detect_skew_angle
        skew_deg = detect_skew_angle(gray_np)

    # Handwriting-heavy heuristic: high variance in connected-component stroke heights
    # and irregular horizontal line periodicity compared to uniform typed print.
    handwriting_heavy = False
    if ink_ratio > 0.01 and not low_contrast and abs(skew_deg) < 2.0:
        try:
            import cv2
            binary = (gray_np < (bg - 25.0)).astype(np.uint8)
            num_labels, _, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
            if num_labels > 40:
                heights = stats[1:, cv2.CC_STAT_HEIGHT]
                widths = stats[1:, cv2.CC_STAT_WIDTH]
                areas = stats[1:, cv2.CC_STAT_AREA]
                # Filter out tiny noise specks and huge border frames
                valid = (heights >= 4) & (heights <= gray_np.shape[0] * 0.25) & (widths <= gray_np.shape[1] * 0.4)
                vh = heights[valid]
                vw = widths[valid]
                va = areas[valid]
                if len(vh) >= 30:
                    # Cursive handwriting tends to have long connected strokes (wide bounding boxes
                    # with low fill density) and high height coefficient of variation.
                    fill = va / np.maximum(1.0, vh * vw)
                    wide_sparse = ((vw > vh * 2.2) & (fill < 0.28)).mean()
                    cv_h = float(vh.std() / max(1.0, vh.mean()))
                    if wide_sparse > 0.22 and cv_h > 0.65:
                        handwriting_heavy = True
        except Exception:
            pass

    return False, False, low_contrast, skew_deg, noisy, handwriting_heavy


def triage_pil_image(image) -> PageTriage:
    """Classify a standalone raster image (TIFF frame, JPG, PNG)."""
    import numpy as np

    w, h = image.size
    orientation = _page_orientation(w, h)
    gray = image.convert("L")
    # Downsample large images for fast triage (~700px max edge)
    max_side = max(w, h)
    if max_side > 800:
        scale = 800.0 / max_side
        gray = gray.resize((max(1, int(w * scale)), max(1, int(h * scale))))
    arr = np.asarray(gray, dtype=np.uint8)
    return _triage_raster(arr, orientation)


def _has_raster_grid(gray) -> bool:
    """Estimate table work from the existing thumbnail, without changing OCR routing."""
    import cv2
    import numpy as np

    def rules(ink, fraction):
        # Allow a few pixels of skew, then keep long unbroken strokes only.
        bands = cv2.dilate(ink, np.ones((5, 1), np.uint8))
        kernel = np.ones((1, max(1, int(ink.shape[1] * fraction))), np.uint8)
        rows = cv2.morphologyEx(bands, cv2.MORPH_OPEN, kernel).any(axis=1)
        return np.count_nonzero(np.diff(rows.astype(np.int8), prepend=0) == 1)

    ink = (gray < 160).astype(np.uint8)
    return rules(ink, .45) >= 4 and rules(ink.T, .20) >= 3


def _triage_raster(arr, orientation: str) -> PageTriage:
    is_blank, is_faint, low_contrast, skew_deg, noisy, handwriting = _analyze_grayscale(arr)
    if is_blank:
        return PageTriage(kind="blank", triage=BLANK, orientation=orientation)
    reasons = []
    if is_faint:
        reasons.append("faint")
    if low_contrast and not is_faint:
        reasons.append("low_contrast")
    if abs(skew_deg) >= 2.0:
        reasons.append("skewed")
    if noisy:
        reasons.append("noisy_fax")
    if handwriting:
        reasons.append("handwriting_heavy")
    # A grid adds processing time, but does not imply poor scan quality.
    grid = ("table_grid",) if _has_raster_grid(arr) else ()
    if reasons:
        return PageTriage(
            kind="faint" if is_faint else "scan",
            triage=SCAN_HARD,
            reasons=tuple(reasons) + grid,
            skew_deg=skew_deg,
            low_contrast=low_contrast,
            noisy=noisy,
            orientation=orientation,
        )
    return PageTriage(kind="scan", triage=SCAN_STANDARD, orientation=orientation, reasons=grid)


def triage_pdf_page(page, fitz_mod=None) -> PageTriage:
    """Classify one PyMuPDF page into its legacy ``kind`` and Phase 3b ``triage`` class."""
    if fitz_mod is None:
        import pymupdf as fitz_mod
    rect = page.rect
    orientation = _page_orientation(rect.width, rect.height)
    blocks = page.get_text("blocks")
    text = "\n".join(str(b[4]).strip() for b in blocks if len(b) >= 7 and b[6] == 0 and str(b[4]).strip()).strip()
    images = page.get_images()

    if not text:
        if not page.get_bboxlog():
            return PageTriage(kind="blank", triage=BLANK, orientation=orientation)
        return _triage_raster_pdf_page(page, fitz_mod, orientation)

    try:
        broken = _has_broken_fonts(text, page, fitz_mod)
    except (RuntimeError, ValueError, TypeError, IndexError):
        # A damaged font object must not leave a page on the native-text path.
        broken = True
    if broken:
        return PageTriage(kind="scan", triage=SCAN_STANDARD, orientation=orientation,
                          reasons=("broken_font", "untrusted_digits"))

    # Check if this is actually a scanned page with a Bates stamp / header-footer only
    is_scanned = False
    if len(text) < 50 and images:
        is_scanned = True
    elif images and _image_coverage(page) >= 0.55:
        _, _, body_chars = _analyze_blocks_fast(page, blocks)
        if body_chars < 50:
            is_scanned = True

    if is_scanned:
        return _triage_raster_pdf_page(page, fitz_mod, orientation)

    # Born-digital page: fast structural checks without rendering a pixmap.
    # Clean multi-column pages stay on Tier 0 (pymupdf4llm) because main already
    # preserves their reading order; only tables and broken fonts escalate to Tier 1.
    reasons = []
    complex_reasons = []
    if _has_table_grid(page):
        reasons.append("table_grid")
        complex_reasons.append("table_grid")
    multi_col, borderless_table, _ = _analyze_blocks_fast(page, blocks)
    if multi_col:
        reasons.append("multi_column")
    if borderless_table:
        reasons.append("borderless_table")
        complex_reasons.append("borderless_table")

    if complex_reasons:
        return PageTriage(
            kind="text",
            triage=DIGITAL_COMPLEX,
            reasons=tuple(reasons),
            orientation=orientation,
        )
    return PageTriage(kind="text", triage=DIGITAL_CLEAN, reasons=tuple(reasons), orientation=orientation)


def _triage_raster_pdf_page(page, fitz_mod, orientation: str) -> PageTriage:
    import numpy as np

    pix = page.get_pixmap(dpi=72, colorspace=fitz_mod.csGRAY, alpha=False)
    if pix.is_unicolor and pix.pixel(0, 0) == (255,):
        return PageTriage(kind="blank", triage=BLANK, orientation=orientation)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    return _triage_raster(arr, orientation)
