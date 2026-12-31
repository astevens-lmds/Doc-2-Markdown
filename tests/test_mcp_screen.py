"""Re-create the 18 review scenarios and exercise nearby negative controls."""
import pymupdf as fitz
import pytest

from doc2md.screen import screen

BLACK, WHITE = (0, 0, 0), (1, 1, 1)
FAILED = "POSSIBLE_FAILED_REDACTION"
REVIEW = {
    "white": "WHITE_ON_WHITE", "near-white": "WHITE_ON_WHITE", "tiny": "TINY_TEXT",
    "off-page": "OFF_PAGE", "cropped": "OFF_PAGE", "mode3": "INVISIBLE_TEXT",
    "opacity-zero": "INVISIBLE_TEXT", "rectangle": FAILED, "square": FAILED,
    "applied": None, "ordinary": None, "reverse": None, "stray": None, "footer": None,
    "image-cover": FAILED, "highlight": FAILED, "ocr": "ocr_text_layer", "caption": None,
}
EXTRA = {
    "small-image": "INVISIBLE_TEXT", "zero-on-scan": "INVISIBLE_TEXT",
    "large-scan": "ocr_text_layer", "ink": FAILED, "yellow": None, "faint-highlight": None,
    "light-cover": None, "white-on-light-image": "WHITE_ON_WHITE", "rotated-cover": FAILED,
    "transparent-cover": None, "outline": None, "caption-after-vector": None,
}


def raster(page, box, shade=0, alpha=False):
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100), alpha)
    if alpha:
        pix.clear_with()  # fully transparent
    else:
        pix.clear_with(shade)
    page.insert_image(box, pixmap=pix, keep_proportion=False)


def draw(page, case):
    box = fitz.Rect(15, 35, 180, 70)
    if case in ("ocr", "zero-on-scan"):
        raster(page, page.rect, 230)
    if case == "large-scan":
        raster(page, (10, 10, 280, 280), 230)
    if case == "reverse":
        page.draw_rect(box, fill=BLACK)
    if case == "caption-after-vector":
        page.draw_rect(page.rect, fill=WHITE)
    if case in ("small-image", "caption", "caption-after-vector", "white-on-light-image"):
        raster(page, box, 255 if case == "white-on-light-image" else 10)
    color = {"near-white": (.97,) * 3, "footer": (.8,) * 3}.get(case, BLACK)
    if case in ("white", "caption", "caption-after-vector", "reverse", "white-on-light-image"):
        color = WHITE
    page.insert_text((320 if case == "off-page" else 25, 58), "synthetic", color=color,
                     fontsize=1.5 if case == "tiny" else 14,
                     render_mode=3 if case in ("mode3", "ocr", "large-scan", "small-image") else 0,
                     fill_opacity=0 if case in ("opacity-zero", "zero-on-scan") else 1)
    if case == "cropped":
        page.set_cropbox(fitz.Rect(0, 100, 300, 300))
    if case in ("rectangle", "stray"):
        page.draw_rect(box if case == "rectangle" else (10, 150, 180, 200), fill=BLACK)
    if case in ("image-cover", "rotated-cover", "light-cover", "transparent-cover"):
        raster(page, box, 240 if case == "light-cover" else 0, case == "transparent-cover")
        if case == "rotated-cover":
            page.set_rotation(90)
    if case in ("highlight", "faint-highlight", "yellow"):
        annot = page.add_highlight_annot(page.search_for("synthetic"))
        annot.set_colors(stroke=(1, 1, 0) if case == "yellow" else BLACK)
        if case == "faint-highlight":
            annot.set_opacity(.3)
        annot.update()
    if case in ("square", "outline"):
        annot = page.add_rect_annot(box)
        annot.set_colors(stroke=BLACK, fill=BLACK if case == "square" else None)
        annot.update()
    if case == "ink":
        annot = page.add_ink_annot([[(18, 53), (150, 53)]])
        annot.set_colors(stroke=BLACK)
        annot.set_border(width=20)
        annot.update()
    if case == "applied":
        page.add_redact_annot(box)
        page.apply_redactions()


@pytest.mark.parametrize("case,expected", list(REVIEW.items()) + list(EXTRA.items()))
def test_screen_matrix(tmp_path, case, expected):
    path = tmp_path / "synthetic.pdf"
    with fitz.open() as doc:
        draw(doc.new_page(width=300, height=300), case)
        doc.save(path)
    with fitz.open(path) as doc:
        result = screen(doc, "synthetic")
        warnings = result["warnings"]
        info = result.get("info", [])
        assert [w["code"] for w in warnings] == ([] if expected in (None, "ocr_text_layer") else [expected])
        assert [i["code"] for i in info] == (["ocr_text_layer"] if expected == "ocr_text_layer" else [])
        assert all("text" not in item for item in warnings + info)
