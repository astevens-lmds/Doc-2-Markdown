"""Heuristic PDF review. No document snippets by default, no changes to source bytes."""
from .security import untrusted


def _rgb(color):
    if len(color) == 4:  # CMYK
        return tuple(1 - min(1, channel + color[3]) for channel in color[:3])
    return color


class _PageTone:
    """Render only on demand, at most once per page. Use final painted pixels
    to distinguish opaque covers from outlines, light or transparent overlays.
    """
    def __init__(self, page):
        self.page = page
        self.pix = None

    def fraction(self, box, *, dark):
        import pymupdf as fitz

        if self.pix is None:
            page = self.page
            scale = min(2, 1600 / max(page.rect.width, page.rect.height, 1))
            zoom = fitz.Matrix(scale, scale)
            self.transform = page.rotation_matrix * zoom
            self.pix = page.get_pixmap(matrix=zoom, colorspace=fitz.csGRAY)
        rect = (box * self.transform).irect & self.pix.irect
        if rect.is_empty:
            return 0
        samples = self.pix.samples_mv
        matches = 0
        for y in range(5):
            row = (rect.y0 + (2*y + 1) * rect.height // 10 - self.pix.y) * self.pix.stride
            for x in range(5):
                value = samples[row + rect.x0 + (2*x + 1) * rect.width // 10 - self.pix.x]
                matches += (value <= 64 if dark else value >= 240)
        return matches / 25


def screen(doc, source_id, include_text=False, limit=100, cancel=None):
    """Check live glyphs in paint order, including those outside the crop box."""
    import pymupdf as fitz

    warnings, info = [], []
    for page in doc:
        if cancel:
            cancel.raise_if_cancelled()
        visible = page.rect * page.derotation_matrix
        fills = [(d["seqno"], item[1], _rgb(d["fill"])) for d in page.get_drawings()
                 if d.get("fill") and d.get("fill_opacity", 0) >= .98
                 for item in d["items"] if item[0] == "re"]
        pictures = [(i, fitz.Rect(box)) for i, (kind, box) in enumerate(page.get_bboxlog())
                    if kind == "fill-image"]
        scans = [(index, rect) for index, rect in pictures
                 if (rect & visible).get_area() >= .5 * visible.get_area()]
        covers = []
        for annot in page.annots(types=(fitz.PDF_ANNOT_SQUARE, fitz.PDF_ANNOT_HIGHLIGHT, fitz.PDF_ANNOT_INK)):
            color = annot.colors.get("fill" if annot.type[0] == fitz.PDF_ANNOT_SQUARE else "stroke")
            if color and max(_rgb(color)) <= .25 and (annot.opacity < 0 or annot.opacity >= .98):
                covers.append(getattr(annot, "bounds", None) or annot.rect)
        tone = _PageTone(page)
        ocr = fitz.Rect()
        for span in page.get_texttrace():
            groups = {}
            seq = span["seqno"]
            for code, _, _, bbox in span["chars"]:
                if not 0 <= code <= 0x10ffff or 0xd800 <= code <= 0xdfff:
                    continue
                if chr(code).isspace():
                    if include_text:
                        for _, chars in groups.values():
                            if len(chars) < 160:
                                chars.append(" ")
                    continue
                box = fitz.Rect(bbox)
                reasons = []
                if not box.intersects(visible):
                    reasons.append("OFF_PAGE")
                if span["size"] < 3:
                    reasons.append("TINY_TEXT")
                center = (box.tl + box.br) / 2
                layer = span["type"] == 3 and any(i < seq and center in rect for i, rect in scans)
                if layer:
                    ocr.include_rect(box)
                elif span["type"] == 3 or span["opacity"] == 0:
                    reasons.append("INVISIBLE_TEXT")
                if (any(i > seq and center in rect for i, rect in pictures)
                        or any(center in rect for rect in covers)) and tone.fraction(box, dark=True) >= .88:
                    reasons.append("POSSIBLE_FAILED_REDACTION")
                background = -1
                white = True
                for index, rect, color in fills:
                    if center not in rect:
                        continue
                    if index > seq and max(color) <= .25:
                        reasons.append("POSSIBLE_FAILED_REDACTION")
                    if background < index < seq:
                        white, background = min(color) >= .95, index
                if not layer and min(_rgb(span["color"])) >= .95 and white:
                    # Compare against painted contrast, including photos and masks.
                    if not any(center in rect for _, rect in pictures) or tone.fraction(box, dark=False) >= .96:
                        reasons.append("WHITE_ON_WHITE")
                for reason in set(reasons):
                    rect, chars = groups.setdefault(reason, (fitz.Rect(), []))
                    rect.include_rect(box)
                    if include_text and len(chars) < 160:
                        chars.append(chr(code))
            for code, (rect, chars) in sorted(groups.items()):
                if len(warnings) >= limit:
                    return dict(warnings=warnings, info=info, truncated=True)
                warning = dict(code=code, page=page.number + 1, bbox=list(rect))
                if include_text:
                    warning["text"] = untrusted(source_id, "".join(chars))
                warnings.append(warning)
        # A routine scan must never consume the warning budget.
        if not ocr.is_empty and len(info) < limit:
            info.append(dict(code="ocr_text_layer", page=page.number + 1, bbox=list(ocr)))
    return dict(warnings=warnings, info=info, truncated=False)
