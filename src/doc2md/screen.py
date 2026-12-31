"""Heuristic PDF review. No document snippets by default, no changes to source bytes."""
from .security import untrusted


def _rgb(color):
    if len(color) == 4:  # CMYK
        return tuple(1 - min(1, channel + color[3]) for channel in color[:3])
    return color


def screen(doc, source_id, include_text=False, limit=100, cancel=None):
    """Check live glyphs in paint order, including those outside the crop box."""
    import pymupdf as fitz

    warnings = []
    for page in doc:
        if cancel:
            cancel.raise_if_cancelled()
        visible = page.rect * page.derotation_matrix
        fills = [(d["seqno"], item[1], _rgb(d["fill"])) for d in page.get_drawings()
                 if d.get("fill") and d.get("fill_opacity", 0) >= .98
                 for item in d["items"] if item[0] == "re"]
        pictures = [(i, fitz.Rect(box)) for i, (kind, box) in enumerate(page.get_bboxlog())
                    if kind == "fill-image"]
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
                if span["type"] == 3 or span["opacity"] == 0:
                    reasons.append("INVISIBLE_TEXT")
                center = (box.tl + box.br) / 2
                background = -1
                white = True
                for index, rect, color in fills:
                    if center not in rect:
                        continue
                    if index > seq and max(color) <= .25:
                        reasons.append("POSSIBLE_FAILED_REDACTION")
                    if background < index < seq:
                        white, background = min(color) >= .95, index
                if (min(_rgb(span["color"])) >= .95 and white
                        and not any(background < i < seq and center in rect for i, rect in pictures)):
                    reasons.append("WHITE_ON_WHITE")
                for reason in set(reasons):
                    rect, chars = groups.setdefault(reason, (fitz.Rect(), []))
                    rect.include_rect(box)
                    if include_text and len(chars) < 160:
                        chars.append(chr(code))
            for code, (rect, chars) in sorted(groups.items()):
                if len(warnings) >= limit:
                    return dict(warnings=warnings, truncated=True)
                warning = dict(code=code, page=page.number + 1, bbox=list(rect))
                if include_text:
                    warning["text"] = untrusted(source_id, "".join(chars))
                warnings.append(warning)
    return dict(warnings=warnings, truncated=False)
