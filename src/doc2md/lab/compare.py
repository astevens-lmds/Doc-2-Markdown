"""Tier 1 (Docling + preprocessing) vs legacy (Tesseract + pdfplumber) quality comparison.

Runs purely on deterministic synthetic fixtures (tables, multi-column, standard
scans, rotated scans, skewed scans, low-contrast noisy faxes, mixed packets,
and multi-page TIFFs) — never client documents.
"""
from __future__ import annotations

import io
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import score as scoring
from . import synthetic

PAGE_W, PAGE_H = synthetic.PAGE_W, synthetic.PAGE_H


@dataclass(frozen=True)
class QualityCase:
    name: str
    filename: str
    build: Callable[[Path], None]
    reference: str
    expected_table: Optional[list[tuple[str, ...]]] = None


def _render_lines_image(lines: list[str], *, width=1200, height=1600, font_size=34,
                        bg=255, fg=15, skew_deg: float = 0.0, rotate_ccw: int = 0,
                        noise_ratio: float = 0.0):
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("L", (width, height), bg)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=font_size)
    y = 140
    for line in lines:
        draw.text((100, y), line, fill=fg, font=font)
        y += int(font_size * 1.9)
    if noise_ratio > 0:
        rng = np.random.default_rng(42)
        arr = np.asarray(img, dtype=np.uint8).copy()
        mask = rng.random(arr.shape) < noise_ratio
        arr[mask] = np.clip(bg - 95, 20, 220)
        img = Image.fromarray(arr, mode="L")
    if abs(skew_deg) > 0.1:
        img = img.rotate(skew_deg, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=bg)
    if rotate_ccw:
        img = img.rotate(rotate_ccw, expand=True, fillcolor=bg)
    return img.convert("RGB")


def _pdf_from_images(path: Path, images: list):
    import pymupdf

    with pymupdf.open() as doc:
        for img in images:
            w, h = img.size
            page = doc.new_page(width=max(300, w * 72 / 150), height=max(300, h * 72 / 150))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            page.insert_image(page.rect, stream=buf.getvalue())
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
MULTI_COL_REF = " ".join(MULTI_COL_LEFT + MULTI_COL_RIGHT)


def build_multi_col_pdf(path: Path):
    import pymupdf

    with pymupdf.open() as doc:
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


SCAN_STD_LINES = [
    "OUTPATIENT RADIOLOGY REPORT",
    "Patient: Jordan Placeholder",
    "Exam Date: January 15, 2026",
    "Findings: No acute fracture or dislocation.",
    "Impression: Normal lumbar spine series.",
]
SCAN_STD_REF = " ".join(SCAN_STD_LINES)


def build_scan_standard_pdf(path: Path):
    img = _render_lines_image(SCAN_STD_LINES)
    _pdf_from_images(path, [img])


ROTATED_LINES = [
    "MEDICAL RECORDS CERTIFICATION",
    "I certify that the attached records",
    "are true and correct copies kept in",
    "the regular course of clinic business.",
    "Custodian: Morgan Example, RHIA",
]
ROTATED_REF = " ".join(ROTATED_LINES)


def build_scan_rotated_pdf(path: Path):
    # Rotated 90 degrees counter-clockwise (sideways scan requiring 90° clockwise auto-rotation).
    img = _render_lines_image(ROTATED_LINES, rotate_ccw=90)
    _pdf_from_images(path, [img])


SKEWED_LINES = [
    "EMERGENCY DEPARTMENT PROGRESS NOTE",
    "Arrival Date: February 3, 2026",
    "Chief Complaint: Right ankle sprain.",
    "Assessment: Grade one ligament sprain.",
    "Plan: Rest, ice, compression, elevation.",
]
SKEWED_REF = " ".join(SKEWED_LINES)


def build_scan_skewed_pdf(path: Path):
    img = _render_lines_image(SKEWED_LINES, skew_deg=5.5)
    _pdf_from_images(path, [img])


FAX_LINES = [
    "FACSIMILE TRANSMITTAL COVER SHEET",
    "From: Northside Records Department",
    "Subject: Certified Billing Ledger",
    "Total Pages Including Cover: Four",
    "Please verify receipt within ten days.",
]
FAX_REF = " ".join(FAX_LINES)


def build_scan_fax_pdf(path: Path):
    # Low-contrast gray ink (185) on gray paper (240) with fax speckles.
    img = _render_lines_image(FAX_LINES, bg=240, fg=185, noise_ratio=0.004)
    _pdf_from_images(path, [img])


TIFF_P1 = ["MULTIPAGE TIFF EXHIBIT ONE", "Contract amendment dated March 2026."]
TIFF_P2 = ["MULTIPAGE TIFF EXHIBIT TWO", "Signed by authorized representative."]
TIFF_REF = " ".join(TIFF_P1 + TIFF_P2)


def build_multipage_tiff(path: Path):
    im1 = _render_lines_image(TIFF_P1, width=1000, height=700, font_size=30)
    im2 = _render_lines_image(TIFF_P2, width=1000, height=700, font_size=30)
    im1.save(path, format="TIFF", save_all=True, append_images=[im2])


SCAN_CONSULT_HEADER = "MERCY GENERAL HOSPITAL | Patient: Jordan Placeholder | DOB: 01/01/1970 | MRN: SYN-004120"
SCAN_CONSULT_TITLE = "NEUROLOGY CONSULTATION REPORT"
SCAN_CONSULT_LEFT = [
    "HISTORY OF PRESENT ILLNESS",
    "Patient Jordan Placeholder is a fifty-six year old individual presenting with chronic",
    "intermittent lumbar radiculopathy radiating into the left posterior thigh after lifting",
    "heavy archive boxes at the office last fall. Symptoms worsen with prolonged sitting",
    "and improve slightly with rest and gentle daily walking exercises at home.",
]
SCAN_CONSULT_RIGHT = [
    "IMPRESSION AND PLAN",
    "Clinical examination reveals mild paraspinal tenderness without focal motor weakness",
    "or sensory loss in either lower extremity. Recommend conservative outpatient physical",
    "therapy twice weekly for six weeks along with anti-inflammatory medication as needed",
    "and routine follow-up evaluation in thirty days to reassess functional recovery.",
]
SCAN_CONSULT_FOOTER = "Page 1 of 1    LMDS-004567"
SCAN_CONSULT_REF = " ".join([
    SCAN_CONSULT_HEADER, SCAN_CONSULT_TITLE, *SCAN_CONSULT_LEFT, *SCAN_CONSULT_RIGHT, SCAN_CONSULT_FOOTER,
])


def build_scan_twocol_consult_pdf(path: Path):
    """Build a synthetic scanned two-column neurology consult with centered title, header, and Bates footer."""
    import pymupdf

    with pymupdf.open() as src:
        pg = src.new_page(width=PAGE_W, height=PAGE_H)
        pg.insert_text((54, 40), SCAN_CONSULT_HEADER, fontsize=8, fontname="helv")
        pg.insert_text((170, 82), SCAN_CONSULT_TITLE, fontsize=15, fontname="hebo")
        pg.insert_text((54, 120), SCAN_CONSULT_LEFT[0], fontsize=10, fontname="hebo")
        pg.insert_textbox(
            pymupdf.Rect(54, 134, 286, 420),
            " ".join(SCAN_CONSULT_LEFT[1:]),
            fontsize=10, fontname="helv", align=pymupdf.TEXT_ALIGN_JUSTIFY,
        )
        pg.insert_text((324, 120), SCAN_CONSULT_RIGHT[0], fontsize=10, fontname="hebo")
        pg.insert_textbox(
            pymupdf.Rect(324, 134, 558, 420),
            " ".join(SCAN_CONSULT_RIGHT[1:]),
            fontsize=10, fontname="helv", align=pymupdf.TEXT_ALIGN_JUSTIFY,
        )
        pg.insert_text((54, 756), SCAN_CONSULT_FOOTER, fontsize=9, fontname="helv")
        pix = pg.get_pixmap(dpi=200, colorspace=pymupdf.csRGB)
    with pymupdf.open() as scan:
        sp = scan.new_page(width=PAGE_W, height=PAGE_H)
        sp.insert_image(sp.rect, stream=pix.tobytes("png"))
        scan.save(path)


QUALITY_CASES: list[QualityCase] = [
    QualityCase("table_pdf", "billing.pdf", synthetic.build_table_pdf,
                synthetic.TABLE_REFERENCE, expected_table=list(synthetic.TABLE_ROWS)),
    QualityCase("multi_col_pdf", "multicol.pdf", build_multi_col_pdf, MULTI_COL_REF),
    QualityCase("scan_standard_pdf", "scan_std.pdf", build_scan_standard_pdf, SCAN_STD_REF),
    QualityCase("scan_twocol_consult_pdf", "scan_consult.pdf", build_scan_twocol_consult_pdf, SCAN_CONSULT_REF),
    QualityCase("scan_rotated_90_pdf", "scan_rot90.pdf", build_scan_rotated_pdf, ROTATED_REF),
    QualityCase("scan_skewed_pdf", "scan_skew.pdf", build_scan_skewed_pdf, SKEWED_REF),
    QualityCase("scan_fax_pdf", "scan_fax.pdf", build_scan_fax_pdf, FAX_REF),
    QualityCase("mixed_pdf", "packet.pdf", synthetic.build_mixed_pdf, synthetic.MIXED_REFERENCE),
    QualityCase("multipage_tiff", "exhibit.tiff", build_multipage_tiff, TIFF_REF),
]


def compare_tiers(cases=None, *, models_dir: Optional[str] = None) -> list[dict]:
    """Run both legacy (Tesseract+pdfplumber) and Tier 1 (Docling) on synthetic quality cases."""
    import os
    import doc2md
    from ..engine import Execution
    from ..options import ConvertOptions

    cases = cases or QUALITY_CASES
    old_env = os.environ.get("DOC2MD_MODELS_DIR")
    if models_dir is not None:
        os.environ["DOC2MD_MODELS_DIR"] = str(models_dir)
    rows = []
    try:
        with tempfile.TemporaryDirectory(prefix="doc2md-compare-") as tmp:
            root = Path(tmp)
            for case in cases:
                src = root / case.name / case.filename
                src.parent.mkdir(parents=True, exist_ok=True)
                case.build(src)

                entry = {"case": case.name, "format": src.suffix.lstrip(".")}
                # "legacy" runs main's actual path: fast_path=True (pymupdf4llm) on all-digital
                # PDFs and per-page pymupdf + Tesseract on scanned/mixed PDFs and images.
                for label, opts in (
                    ("legacy", ConvertOptions(fast_path=True, ocr_engine="tesseract")),
                    ("docling", ConvertOptions(fast_path=True, ocr_engine="auto")),
                ):
                    t0 = time.monotonic()
                    result = doc2md.convert(src, opts, execution=Execution(workers=1))
                    elapsed = round(time.monotonic() - t0, 2)
                    sc = scoring.score(result.markdown, case.reference, expected_table=case.expected_table)
                    entry[label] = {
                        "method": result.method,
                        "status": result.status,
                        "recall": sc["recall"],
                        "order": sc["order"],
                        "dup": sc["dup"],
                        "table_rows": sc["table_rows"],
                        "table_structure": sc.get("table_structure"),
                        "elapsed_s": elapsed,
                        "warnings": len(result.warnings),
                    }
                    result.release()
                rows.append(entry)
    finally:
        if models_dir is not None:
            if old_env is None:
                os.environ.pop("DOC2MD_MODELS_DIR", None)
            else:
                os.environ["DOC2MD_MODELS_DIR"] = old_env
    return rows


def format_comparison(rows: list[dict]) -> str:
    """Format comparison rows as a Markdown table."""
    lines = [
        "| Fixture | Legacy recall | Docling recall | Legacy order | Docling order | Legacy dup | Docling dup | Table struct (old→new) | Time (old→new) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for r in rows:
        old, new = r["legacy"], r["docling"]
        ts_old = "—" if old["table_structure"] is None else f"{old['table_structure']:.2f}"
        ts_new = "—" if new["table_structure"] is None else f"{new['table_structure']:.2f}"
        ts = "—" if ts_old == "—" and ts_new == "—" else f"{ts_old} → {ts_new}"
        lines.append(
            f"| {r['case']} | {old['recall']:.3f} | {new['recall']:.3f} | "
            f"{old['order']:.3f} | {new['order']:.3f} | "
            f"{old['dup']:.3f} | {new['dup']:.3f} | {ts} | "
            f"{old['elapsed_s']:.2f}s → {new['elapsed_s']:.2f}s |"
        )
    return "\n".join(lines)
