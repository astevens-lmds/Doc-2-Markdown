"""Deterministic synthetic fixtures for the golden gate ("synthetic lab").

No client document is ever committed. Every fixture is generated from code,
with invented names and no personal metadata. Each fixture records:

* ``reference``: the words a perfect conversion contains, in reading order,
  used by the scorer for recall, order and duplicate-text rate;
* ``ocr``: page number -> the transcript a fake OCR engine returns, so golden
  outputs do not depend on the installed Tesseract version (``None`` makes the
  fake engine raise, simulating an OCR failure);
* ``options``: keyword options for the conversion.
"""
from __future__ import annotations

import datetime as _dt
import struct
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path
from typing import Callable

PAGE_W, PAGE_H = 612, 792  # US Letter


@dataclass(frozen=True)
class Fixture:
    name: str
    filename: str
    build: Callable[[Path], None]
    reference: str = ""
    ocr: dict = field(default_factory=dict)
    options: dict = field(default_factory=dict)


def _fitz():
    import pymupdf
    return pymupdf


def _lines(page, lines, *, x=72, y=90, size=11, gap=16):
    for line in lines:
        page.insert_text((x, y), line, fontsize=size, fontname="helv")
        y += gap
    return y


def _scan_image(text, width=PAGE_W, height=PAGE_H):
    """Render text into a PNG, the way a scanner would store a page."""
    fitz = _fitz()
    with fitz.open() as scratch:
        page = scratch.new_page(width=width, height=height)
        _lines(page, text.splitlines(), y=120, size=22, gap=30)
        return page.get_pixmap(dpi=100).tobytes()


TEXT_P1_TITLE = "Synthetic Medical Record"
TEXT_P1 = [
    "Patient: Jane Placeholder",
    "Date of service: 2026-01-15",
    "The patient reported mild discomfort after the procedure.",
    "Vital signs were stable and no medication changes were made.",
]
TEXT_P2_HEAD = "Treatment Plan"
TEXT_P2 = [
    "Continue physical therapy twice weekly for six weeks.",
    "Follow up with the clinic in thirty days.",
]
TEXT_REFERENCE = " ".join([TEXT_P1_TITLE, *TEXT_P1, TEXT_P2_HEAD, *TEXT_P2])


def build_text_pdf(path):
    fitz = _fitz()
    with fitz.open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((72, 72), TEXT_P1_TITLE, fontsize=20, fontname="hebo")
        _lines(page, TEXT_P1, y=110)
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((72, 72), TEXT_P2_HEAD, fontsize=15, fontname="hebo")
        _lines(page, TEXT_P2, y=104)
        doc.save(path)


TABLE_ROWS = [("Date", "Provider", "Charge"),
              ("2026-01-15", "Clinic A", "120.00"),
              ("2026-02-03", "Clinic B", "85.50")]
TABLE_REFERENCE = "Billing Summary " + " ".join(" ".join(r) for r in TABLE_ROWS) + \
    " Totals are shown before insurance adjustments."


def build_table_pdf(path):
    fitz = _fitz()
    with fitz.open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((72, 72), "Billing Summary", fontsize=16, fontname="hebo")
        left, top, col, row = 72, 100, 150, 24
        for r in range(len(TABLE_ROWS) + 1):
            page.draw_line((left, top + r * row), (left + 3 * col, top + r * row))
        for c in range(4):
            page.draw_line((left + c * col, top), (left + c * col, top + len(TABLE_ROWS) * row))
        for r, cells in enumerate(TABLE_ROWS):
            for c, value in enumerate(cells):
                page.insert_text((left + c * col + 6, top + r * row + 16), value, fontsize=10)
        page.insert_text((72, top + len(TABLE_ROWS) * row + 30),
                         "Totals are shown before insurance adjustments.", fontsize=11)
        doc.save(path)


MULTI_COL_LEFT = [
    "CLINICAL SUMMARY",
    "Patient Jordan Placeholder presented",
    "with acute lumbar discomfort after",
    "lifting a heavy file box at work.",
    "Physical examination revealed mild",
    "tenderness without neurologic deficit.",
]
MULTI_COL_RIGHT = [
    "DISCHARGE PLAN",
    "Continue ibuprofen four hundred mg",
    "every eight hours with food as needed.",
    "Attend outpatient physical therapy",
    "twice weekly for six consecutive weeks.",
    "Return immediately for worsening pain.",
]
MULTI_COL_REFERENCE = " ".join([*MULTI_COL_LEFT, *MULTI_COL_RIGHT])


def build_multi_col_pdf(path):
    fitz = _fitz()
    with fitz.open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        y = 90
        for line in MULTI_COL_LEFT:
            page.insert_text((54, y), line, fontsize=11, fontname="helv")
            y += 18
        y = 90
        for line in MULTI_COL_RIGHT:
            page.insert_text((330, y), line, fontsize=11, fontname="helv")
            y += 18
        doc.save(path)


SCAN_TEXT = "SCANNED RECORD\nExhibit page one"


def build_scan_pdf(path):
    fitz = _fitz()
    with fitz.open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_image(page.rect, stream=_scan_image(SCAN_TEXT))
        doc.save(path)


BATES_HEADER = "MERCY GENERAL HOSPITAL | Patient: Jordan Placeholder | DOB: 01/01/1970 | MRN: SYN-001042"
SCAN_BATES_BODY = [
    "PROGRESS NOTE",
    "Patient evaluated in outpatient clinic for lumbar strain.",
    "Vital signs stable. Continue home physical therapy exercises.",
]
SCAN_BATES_FOOTER = "Page 1 of 1    LMDS-001231"
SCAN_BATES_REFERENCE = " ".join([BATES_HEADER, *SCAN_BATES_BODY, SCAN_BATES_FOOTER])


def _render_bates_page_pixmap(header, body_lines, footer, *, dpi=180):
    fitz = _fitz()
    with fitz.open() as scratch:
        page = scratch.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((54, 42), header, fontsize=9, fontname="helv")
        _lines(page, body_lines, x=54, y=120, size=13, gap=24)
        page.insert_text((54, 756), footer, fontsize=10, fontname="helv")
        return page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB)


def build_scan_bates_pdf(path):
    fitz = _fitz()
    pix = _render_bates_page_pixmap(BATES_HEADER, SCAN_BATES_BODY, SCAN_BATES_FOOTER)
    with fitz.open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_image(page.rect, stream=pix.tobytes("png"))
        doc.save(path)


TABLE_BATES_FOOTER = "Page 1 of 1    LMDS-002341"
TABLE_BATES_REFERENCE = " ".join([BATES_HEADER, TABLE_REFERENCE, TABLE_BATES_FOOTER])


def build_table_bates_pdf(path):
    fitz = _fitz()
    with fitz.open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((54, 42), BATES_HEADER, fontsize=9, fontname="helv")
        page.insert_text((72, 92), "Billing Summary", fontsize=16, fontname="hebo")
        left, top, col, row = 72, 120, 150, 24
        for r in range(len(TABLE_ROWS) + 1):
            page.draw_line((left, top + r * row), (left + 3 * col, top + r * row))
        for c in range(4):
            page.draw_line((left + c * col, top), (left + c * col, top + len(TABLE_ROWS) * row))
        for r, cells in enumerate(TABLE_ROWS):
            for c, value in enumerate(cells):
                page.insert_text((left + c * col + 6, top + r * row + 16), value, fontsize=10)
        page.insert_text((72, top + len(TABLE_ROWS) * row + 30),
                         "Totals are shown before insurance adjustments.", fontsize=11)
        page.insert_text((54, 756), TABLE_BATES_FOOTER, fontsize=10, fontname="helv")
        doc.save(path)


TIFF_BATES_BODY = [
    "RADIOLOGY EXHIBIT",
    "Lumbar spine radiograph shows normal alignment without fracture.",
    "Reviewed by attending radiologist Morgan Example MD.",
]
TIFF_BATES_FOOTER = "Page 1 of 1    LMDS-003451"
TIFF_BATES_REFERENCE = " ".join([BATES_HEADER, *TIFF_BATES_BODY, TIFF_BATES_FOOTER])


def build_tiff_bates(path):
    from PIL import Image

    pix = _render_bates_page_pixmap(BATES_HEADER, TIFF_BATES_BODY, TIFF_BATES_FOOTER, dpi=200)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    img.save(path, format="TIFF", compression="tiff_deflate")


def build_partial_fax(path):
    """A scanned page 1 plus a text page 2: with page 1's OCR failing, a partial result.

    Not a golden fixture; tests that need a partial (not all-failed) result use it.
    """
    fitz = _fitz()
    with fitz.open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_image(page.rect, stream=_scan_image(SCAN_TEXT))
        _lines(doc.new_page(width=PAGE_W, height=PAGE_H), ["Fax cover sheet continues on this page."])
        doc.save(path)
    return Path(path)


MIXED_P1 = ["Cover letter for the enclosed records.", "Prepared by the records custodian."]
MIXED_SCAN = "SCANNED EXHIBIT\nHandwritten intake form"
MIXED_P3 = ["Certification of records follows the exhibit."]
MIXED_REFERENCE = " ".join([*MIXED_P1, MIXED_SCAN.replace("\n", " "), *MIXED_P3])


def build_mixed_pdf(path):
    fitz = _fitz()
    with fitz.open() as doc:
        _lines(doc.new_page(width=PAGE_W, height=PAGE_H), MIXED_P1)
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_image(page.rect, stream=_scan_image(MIXED_SCAN))
        _lines(doc.new_page(width=PAGE_W, height=PAGE_H), MIXED_P3)
        doc.save(path)


def build_blank_page_pdf(path):
    """Text, a truly blank separator page, text (PR #7 finding 2)."""
    fitz = _fitz()
    with fitz.open() as doc:
        for number in (1, 2, 3):
            page = doc.new_page(width=PAGE_W, height=PAGE_H)
            if number != 2:
                page.insert_text((72, 100), f"Ordinary body text on page {number}.", fontsize=11)
        doc.save(path)


def build_all_blank_pdf(path):
    fitz = _fitz()
    with fitz.open() as doc:
        doc.new_page(width=PAGE_W, height=PAGE_H)
        doc.new_page(width=PAGE_W, height=PAGE_H)
        doc.save(path)


def build_scan_blank_back_pdf(path):
    """A scanned page followed by a near-white scanned reverse side."""
    fitz = _fitz()
    with fitz.open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_image(page.rect, stream=_scan_image(SCAN_TEXT))
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.draw_rect(page.rect, fill=(.99, .99, .99), color=None)
        doc.save(path)


def build_encrypted_pdf(path):
    fitz = _fitz()
    with fitz.open() as doc:
        _lines(doc.new_page(), ["Sealed synthetic record"])
        doc.save(path, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="synthetic", owner_pw="test")


DOCX_REFERENCE = ("Discharge Summary Hospital Course The patient was admitted for observation. "
                  "Stable overnight Tolerating diet Review imaging Schedule follow up "
                  "Medication Dose Frequency Amoxicillin 500 mg 3 times daily "
                  "Ibuprofen 200 mg as needed left|right "
                  "Instructions Return if symptoms worsen.")


def build_docx(path):
    import docx
    doc = docx.Document()
    props = doc.core_properties
    props.title = "Discharge Summary"
    props.author = "Synthetic Author"
    props.created = _dt.datetime(2026, 1, 1, 9, 0, 0)
    props.modified = _dt.datetime(2026, 1, 1, 9, 0, 0)
    props.last_modified_by = "Synthetic Author"
    props.revision = 1
    doc.add_heading("Discharge Summary", level=0)
    doc.add_heading("Hospital Course", level=1)
    doc.add_paragraph("The patient was admitted for observation.")
    doc.add_paragraph("Stable overnight", style="List Bullet")
    doc.add_paragraph("Tolerating diet", style="List Bullet")
    doc.add_paragraph("Review imaging", style="List Number")
    doc.add_paragraph("Schedule follow up", style="List Number")
    rows = [("Medication", "Dose", "Frequency"),
            ("Amoxicillin", "500 mg", "3 times daily"),
            ("Ibuprofen", "200 mg", "as needed left|right")]
    table = doc.add_table(rows=len(rows), cols=3)
    for row, values in zip(table.rows, rows):
        for cell, value in zip(row.cells, values):
            cell.text = value
    doc.add_heading("Instructions", level=2)
    doc.add_paragraph("Return if symptoms worsen.")
    doc.save(path)


TXT_BODY = ("Telephone note\n\nCaller asked about the appointment on 2026-03-02.\n"
            "Résumé of advice: rest, fluids, and follow up.\n")


def build_txt(path):
    Path(path).write_text(TXT_BODY, encoding="utf-8")


def build_eml(path):
    msg = EmailMessage()
    msg["Subject"] = "Records request"
    msg["From"] = "Records Desk <records@example.invalid>"
    msg["To"] = "Counsel <counsel@example.invalid>"
    msg["Date"] = "Thu, 15 Jan 2026 10:00:00 +0000"
    msg.set_content("Please find the requested records attached.\nRegards,\nRecords Desk\n")
    Path(path).write_bytes(msg.as_bytes())


def build_msg(path):
    from extract_msg import OleWriter
    writer = OleWriter()
    writer.addEntry("__properties_version1.0", bytes(32))
    writer.addEntry("__substg1.0_0037001E", b"Deposition scheduling")
    writer.addEntry("__substg1.0_1000001E", b"The deposition is confirmed for the morning session.")
    writer.write(str(path))


def build_epub(path):
    from ebooklib import epub
    book = epub.EpubBook()
    book.set_identifier("synthetic-fixture")
    book.set_title("Synthetic Handbook")
    book.set_language("en")
    one = epub.EpubHtml(title="Intake", file_name="one.xhtml")
    one.content = ("<h1>Intake</h1><p>Every new matter starts with a conflict check.</p>"
                   "<ul><li>Collect documents</li><li>Confirm deadlines</li></ul>")
    two = epub.EpubHtml(title="Fees", file_name="two.xhtml")
    two.content = ("<h2>Fees</h2><table><tr><th>Task</th><th>Rate</th></tr>"
                   "<tr><td>Review</td><td>Standard</td></tr></table>")
    for chapter in (one, two):
        book.add_item(chapter)
    book.toc = [one, two]
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", one, two]
    epub.write_epub(str(path), book)


MOBI_HTML = (b"<html><body><h1>Field Guide</h1><p>Inspect the <b>scene</b> carefully.</p>"
             b"<ul><li>Photograph damage</li><li>Measure distances</li></ul></body></html>")


def build_mobi(path):
    """Palm database containing one uncompressed MOBI 6 HTML record."""
    body = MOBI_HTML
    database = bytearray(96)
    database[60:68] = b"BOOKMOBI"
    header = bytearray(248)
    struct.pack_into(">HIIII", database, 76, 2, 96, 0, 96 + len(header), 1)
    struct.pack_into(">HHIHHI", header, 0, 1, 0, len(body), 1, 4096, 0)
    struct.pack_into(">4sIIIII", header, 16, b"MOBI", 232, 2, 65001, 1, 6)
    header[40:80] = b"\xff" * 40
    struct.pack_into(">IIII", header, 80, 2, 0, 0, 9)
    struct.pack_into(">I", header, 108, 2)
    struct.pack_into(">I", header, 244, 0xffffffff)
    Path(path).write_bytes(database + header + body)


PLEADING_LINES = [
    "IN THE SYNTHETIC CIRCUIT COURT",
    "Plaintiff requests relief under the following facts.",
    "On 01/19/2026 the invoice totaled $1,234.56.",
    "28 tablets were provided at 10 mg each.",
]


def build_pleading_pdf(path, numbers=range(1, 29), x=30):
    with _fitz().open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        for n in numbers:
            page.insert_text((x, 48 + 25 * (n - 1)), str(n), fontsize=10)
        _lines(page, PLEADING_LINES, x=90, y=98, size=12, gap=25)
        doc.save(path)


def build_running_pdf(path, pages=4):
    with _fitz().open() as doc:
        for n in range(1, pages + 1):
            page = doc.new_page(width=PAGE_W, height=PAGE_H)
            page.insert_text((72, 36), "Synthetic clinic record", fontsize=10)
            page.insert_text((72, 156), "Keep this repeated body line.", fontsize=12)
            page.insert_text((72, 205), f"Encounter number {n}.", fontsize=12)
            page.insert_text((72, 740), "Confidential copy", fontsize=10)
            page.insert_text((72, 765), "LMDS-000123    ABC 0001234", fontsize=10)
        doc.save(path)


FIXTURES = [
    Fixture("pleading_pdf", "pleading.pdf", build_pleading_pdf, " ".join(PLEADING_LINES)),
    Fixture("text_pdf", "record.pdf", build_text_pdf, TEXT_REFERENCE),
    Fixture("text_pdf_legacy", "record.pdf", build_text_pdf, TEXT_REFERENCE,
            options={"use_pymupdf4llm": False}),
    Fixture("table_pdf", "billing.pdf", build_table_pdf, TABLE_REFERENCE),
    Fixture("table_pdf_legacy", "billing.pdf", build_table_pdf, TABLE_REFERENCE,
            options={"use_pymupdf4llm": False}),
    Fixture("multi_col_pdf", "multicol.pdf", build_multi_col_pdf, MULTI_COL_REFERENCE),
    Fixture("scan_pdf", "scan.pdf", build_scan_pdf, SCAN_TEXT.replace("\n", " "),
            ocr={1: SCAN_TEXT + "\n"}),
    Fixture("scan_bates_pdf", "scan_bates.pdf", build_scan_bates_pdf, SCAN_BATES_REFERENCE,
            ocr={1: "\n".join([BATES_HEADER, *SCAN_BATES_BODY, SCAN_BATES_FOOTER]) + "\n"}),
    Fixture("table_bates_pdf", "billing_bates.pdf", build_table_bates_pdf, TABLE_BATES_REFERENCE),
    Fixture("tiff_bates", "exhibit_bates.tiff", build_tiff_bates, TIFF_BATES_REFERENCE),
    Fixture("mixed_pdf", "packet.pdf", build_mixed_pdf, MIXED_REFERENCE,
            ocr={2: MIXED_SCAN + "\n"}),
    Fixture("blank_page_pdf", "separator.pdf", build_blank_page_pdf,
            "Ordinary body text on page 1. Ordinary body text on page 3."),
    Fixture("all_blank_pdf", "blank.pdf", build_all_blank_pdf, ""),
    Fixture("scan_blank_back_pdf", "duplex.pdf", build_scan_blank_back_pdf,
            SCAN_TEXT.replace("\n", " "), ocr={1: SCAN_TEXT + "\n", 2: " \n"}),
    Fixture("failed_ocr_pdf", "fax.pdf", build_scan_pdf, "", ocr={1: None}),
    Fixture("encrypted_pdf", "sealed.pdf", build_encrypted_pdf, ""),
    Fixture("tables_docx", "summary.docx", build_docx, DOCX_REFERENCE),
    Fixture("note_txt", "note.txt", build_txt, TXT_BODY),
    Fixture("note_eml", "request.eml", build_eml,
            "Records request Records Desk <records@example.invalid> Counsel <counsel@example.invalid> "
            "Thu, 15 Jan 2026 10:00:00 +0000 "
            "Please find the requested records attached. Regards, Records Desk"),
    Fixture("note_msg", "schedule.msg", build_msg,
            "Deposition scheduling The deposition is confirmed for the morning session."),
    Fixture("note_epub", "handbook.epub", build_epub,
            "Synthetic Handbook synthetic-fixture en "
            "Intake Every new matter starts with a conflict check. Collect documents "
            "Confirm deadlines Fees Task Rate Review Standard"),
    Fixture("note_mobi", "guide.mobi", build_mobi,
            "Field Guide Inspect the scene carefully. Photograph damage Measure distances"),
]

BY_NAME = {f.name: f for f in FIXTURES}


def build(fixture: Fixture, folder: Path) -> Path:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / fixture.filename
    fixture.build(path)
    return path


def build_all(folder: Path) -> dict:
    """Write every fixture into its own subfolder of ``folder`` (tests)."""
    return {f.name: build(f, Path(folder) / f.name) for f in FIXTURES}


def write_fixtures(folder: Path) -> dict:
    """Write every fixture into a new folder that this call creates.

    ``doc2md lab fixtures`` uses this. The folder must not exist yet (not even
    as a link) and its parent must. It is created 0700 relative to the held
    parent and then held by descriptor itself. Every fixture is built first in
    a private temporary folder; each file is then published exclusively
    (O_CREAT|O_EXCL|O_NOFOLLOW, 0600) into a 0700 subfolder created and held
    relative to that descriptor, so a link or folder planted meanwhile, or the
    destination swapped for a link, redirects nothing: the run stops instead.
    """
    import os
    import shutil
    import tempfile
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    directory = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow
    folder = Path(folder).expanduser()
    if folder.exists() or folder.is_symlink():
        raise ValueError(f"Choose a new folder; {folder} already exists.")
    if not folder.parent.is_dir():
        raise ValueError(f"Parent folder not found: {folder.parent}")
    parent_fd = os.open(folder.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.mkdir(folder.name, 0o700, dir_fd=parent_fd)
        out_fd = os.open(folder.name, directory, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    stage = Path(tempfile.mkdtemp(prefix="doc2md-fixtures-"))
    try:
        built = {}
        for fixture in FIXTURES:
            sub = stage / fixture.name
            os.mkdir(sub, 0o700)
            fixture.build(sub / fixture.filename)
            built[fixture.name] = sub / fixture.filename
        paths = {}
        for fixture in FIXTURES:
            os.mkdir(fixture.name, 0o700, dir_fd=out_fd)
            sub_fd = os.open(fixture.name, directory, dir_fd=out_fd)
            try:
                fd = os.open(fixture.filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600,
                             dir_fd=sub_fd)
                with os.fdopen(fd, "wb") as target, open(built[fixture.name], "rb") as source:
                    shutil.copyfileobj(source, target)
            finally:
                os.close(sub_fd)
            paths[fixture.name] = folder / fixture.name / fixture.filename
        return paths
    finally:
        os.close(out_fd)
        shutil.rmtree(stage, ignore_errors=True)


class FakeOcr:
    """Deterministic stand-in for Tesseract keyed by (file name, page number)."""

    def __init__(self, fixtures=FIXTURES):
        self.table = {}
        for fixture in fixtures:
            for number, text in fixture.ocr.items():
                self.table[(fixture.filename, number)] = text
        self.calls = []

    def __call__(self, page, dpi=300):
        key = (Path(page.parent.name).name, page.number + 1)
        self.calls.append(key)
        if key not in self.table:
            return ""
        text = self.table[key]
        if text is None:
            raise TimeoutError("synthetic OCR timeout")
        return text


def build_calibration_pdf(path, pages):
    """A full-page 180 dpi scan on each sheet, with a distinct Bates stamp."""
    with _fitz().open() as doc:
        for number in range(1, pages + 1):
            pix = _render_bates_page_pixmap(BATES_HEADER, SCAN_BATES_BODY, f"LMDS-{number:06d}")
            page = doc.new_page(width=PAGE_W, height=PAGE_H)
            page.insert_image(page.rect, stream=pix.tobytes("jpeg", jpg_quality=85))
        doc.save(path)


def build_bad_digits_pdf(path):
    """Visible 1234567890, but the embedded ToUnicode swaps 1 and 9."""
    with _fitz().open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((72, 120), "Dose 19 mg on 01/19/2026", fontsize=21)
        font = page.get_fonts()[0][0]
        cmap = doc.get_new_xref()
        doc.update_object(cmap, "<<>>")
        doc.update_stream(cmap, b"""
/CIDInit /ProcSet findresource begin 12 dict begin begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /Test def /CMapType 2 def
1 begincodespacerange <00> <FF> endcodespacerange
1 beginbfrange <20> <7E> <0020> endbfrange
2 beginbfchar <31> <0039> <39> <0031> endbfchar
endcmap CMapName currentdict /CMap defineresource pop end end""")
        doc.xref_set_key(font, "ToUnicode", f"{cmap} 0 R")
        doc.save(path)


def build_cid_digits_pdf(path, *, missing_map=False, bad_gid=False):
    """Embedded Type 0 font with an optional missing ToUnicode stream."""
    fitz = _fitz()
    with fitz.open() as doc:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        font = page.insert_font(fontname="synthetic", fontbuffer=fitz.Font("helv").buffer)
        page.insert_text((80, 150), "19 mg 12345", fontname="synthetic")
        if missing_map:
            doc.xref_set_key(font, "ToUnicode", "null")
        if bad_gid:
            descendant = int(doc.xref_get_key(font, "DescendantFonts")[1][1:].split()[0])
            doc.xref_set_key(descendant, "CIDToGIDMap", "/Invalid")
        doc.save(path)


def build_ranked_headings_pdf(path):
    """Combine a Docling 16 pt heading with a 15 pt Tier 0 heading."""
    import io
    table, text = io.BytesIO(), io.BytesIO()
    build_table_pdf(table)
    build_text_pdf(text)
    fitz = _fitz()
    with fitz.open(stream=table, filetype="pdf") as doc, fitz.open(stream=text, filetype="pdf") as notes:
        doc.insert_pdf(notes, from_page=1, to_page=1)
        doc.save(path)
