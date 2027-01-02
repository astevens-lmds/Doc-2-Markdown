#!/usr/bin/env python3
"""Evaluate Windows built-in OCR (Windows.Media.Ocr via winrt) vs Docling + Tesseract.

Runs strictly locally (offline socket guard enabled during all conversions) on
the repository's synthetic scan fixtures, including Bates stamp productions and
a synthetic clinical lab table scan. Measures:
  - Character Error Rate (CER) and Digit Error Rate (DER)
  - Word recall, reading order, duplicate rate, and table structure F1
  - Bates stamps found/expected, dropped/flagged count, and wrong labels (must be 0)
  - Wall-clock speed and peak memory on the 16 GB profile (DOC2MD_MEMORY_GB=16)

Usage (on Windows 11 / Windows Server with WinRT OCR packages installed):
    python scripts/eval_windows_ocr.py --json out.json
"""
from __future__ import annotations

import os as _os
_os.environ["ORT_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_OFFLINE"] = "1"
_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_DISABLE_UPDATE_CHECK"] = "1"
_os.environ["TRANSFORMERS_OFFLINE"] = "1"
_os.environ["DO_NOT_TRACK"] = "1"
_os.environ["OTEL_SDK_DISABLED"] = "true"
_os.environ.setdefault("DOC2MD_MEMORY_GB", "16")

import argparse
import asyncio
import json
import platform
import re
import socket
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import psutil
import pymupdf
from PIL import Image

import doc2md
from doc2md import ConvertOptions, Execution
from doc2md.engine import docling_engine
from doc2md.lab import compare as lab_compare
from doc2md.lab import score as lab_score
from doc2md.lab import synthetic


# ---------------------------------------------------------------------------
# Offline network guard (proves zero outbound Python socket connections)
# ---------------------------------------------------------------------------

@contextmanager
def deny_outbound_sockets():
    """Block any non-loopback Python socket connection while OCR runs."""
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    blocked: list[str] = []

    def _check(addr):
        host = addr[0] if isinstance(addr, tuple) and addr else str(addr)
        if host not in ("127.0.0.1", "::1", "localhost"):
            blocked.append(str(addr))
            raise RuntimeError(f"Blocked outbound network attempt during offline OCR eval: {addr}")

    def guarded_connect(self, address):
        _check(address)
        return orig_connect(self, address)

    def guarded_connect_ex(self, address):
        _check(address)
        return orig_connect_ex(self, address)

    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex
    try:
        yield blocked
    finally:
        socket.socket.connect = orig_connect
        socket.socket.connect_ex = orig_connect_ex


# ---------------------------------------------------------------------------
# Accuracy metrics: CER, DER, and Bates exact/wrong accounting
# ---------------------------------------------------------------------------

def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for ca in a:
        curr = [prev[0] + 1]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _norm_text(text: str) -> str:
    cleaned = lab_score.body_text(text)
    cleaned = re.sub(r"[|#*_`>]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned


def _digits_only(text: str) -> str:
    return "".join(ch for ch in lab_score.body_text(text) if ch.isdigit())


def char_error_rate(output_md: str, reference: str) -> float:
    ref = _norm_text(reference)
    if not ref:
        return 0.0
    hyp = _norm_text(output_md)
    return round(_levenshtein(ref, hyp) / len(ref), 4)


def digit_error_rate(output_md: str, reference: str) -> Optional[float]:
    ref_d = _digits_only(reference)
    if not ref_d:
        return None
    hyp_d = _digits_only(output_md)
    return round(_levenshtein(ref_d, hyp_d) / len(ref_d), 4)


# ---------------------------------------------------------------------------
# Synthetic fixtures (reusing repo scan, Bates, and clinical lab fixtures)
# ---------------------------------------------------------------------------

LAB_HEADER = "NORTHSIDE CLINICAL LABORATORY | Patient: Jordan Placeholder | DOB: 04/19/1972"
LAB_ACCESSION = "Accession No.: A100042"
LAB_ROWS = [
    ("Test", "Result", "Reference Range", "Units"),
    ("Hemoglobin", "14.2", "12.0-16.0", "g/dL"),
    ("WBC", "7.4", "4.5-11.0", "K/uL"),
    ("Platelets", "248", "150-400", "K/uL"),
    ("Glucose", "98", "70-99", "mg/dL"),
    ("Creatinine", "0.92", "0.60-1.20", "mg/dL"),
    ("Potassium", "4.1", "3.5-5.1", "mmol/L"),
    ("BUN", "23", "7-20", "mg/dL"),
    ("AST", "126", "10-40", "U/L"),
]
LAB_FOOTER = "Page 1 of 1    LMDS-005001"
LAB_REFERENCE = " ".join([
    LAB_HEADER, LAB_ACCESSION, "COMPLETE METABOLIC AND HEMATOLOGY PANEL",
    *(" ".join(r) for r in LAB_ROWS), LAB_FOOTER,
])


def build_scan_lab_report_pdf(path: Path) -> None:
    """Synthetic scanned lab report table with dense clinical digits, accession, and Bates."""
    with pymupdf.open() as src:
        pg = src.new_page(width=synthetic.PAGE_W, height=synthetic.PAGE_H)
        pg.insert_text((48, 36), LAB_HEADER, fontsize=9, fontname="helv")
        pg.insert_text((48, 52), LAB_ACCESSION, fontsize=9, fontname="helv")
        pg.insert_text((48, 86), "COMPLETE METABOLIC AND HEMATOLOGY PANEL", fontsize=13, fontname="hebo")
        left, top, col_w, row_h = 48, 108, [160, 90, 140, 110], 24
        xs = [left]
        for w in col_w:
            xs.append(xs[-1] + w)
        for r in range(len(LAB_ROWS) + 1):
            pg.draw_line((xs[0], top + r * row_h), (xs[-1], top + r * row_h))
        for x in xs:
            pg.draw_line((x, top), (x, top + len(LAB_ROWS) * row_h))
        for r, row in enumerate(LAB_ROWS):
            font = "hebo" if r == 0 else "helv"
            for c, val in enumerate(row):
                pg.insert_text((xs[c] + 6, top + r * row_h + 16), val, fontsize=10, fontname=font)
        pg.insert_text((48, 756), LAB_FOOTER, fontsize=10, fontname="helv")
        pix = pg.get_pixmap(dpi=200, colorspace=pymupdf.csRGB)
    with pymupdf.open() as scan:
        sp = scan.new_page(width=synthetic.PAGE_W, height=synthetic.PAGE_H)
        sp.insert_image(sp.rect, stream=pix.tobytes("png"))
        scan.save(path)


def _build_bates_doc(path: Path, pages: int, draw: Callable, kind: str = "scan") -> None:
    with pymupdf.open() as pdf:
        for n in range(1, pages + 1):
            page = pdf.new_page(width=612, height=792)
            page.insert_text((72, 120), "Progress note body.", fontsize=12)
            page.insert_text((72, 150), f"Vitals on page {n}: BP 120/80, pulse 70.", fontsize=12)
            page.insert_text((72, 180), "Plan: continue Lisinopril 10 mg daily.", fontsize=12)
            draw(page, n)
        if kind == "scan":
            with pymupdf.open() as scan:
                for page in pdf:
                    pix = page.get_pixmap(dpi=200, colorspace=pymupdf.csGRAY)
                    scan.new_page(width=612, height=792).insert_image(page.rect, stream=pix.tobytes("png"))
                scan.save(path)
        else:
            frames = []
            for page in pdf:
                pix = page.get_pixmap(dpi=200, colorspace=pymupdf.csGRAY)
                frames.append(Image.frombytes("L", (pix.width, pix.height), pix.samples))
            frames[0].save(path, save_all=True, append_images=frames[1:], compression="tiff_lzw", dpi=(200, 200))


def build_bates_shared_footers_scan(path: Path) -> None:
    companions = [
        "Printed 07/04/2025",
        "Mercy_Hospital_Records_2025.pdf",
        "Produced by Defendant Mercy Hospital in Doe v. Roe, No. 24-123",
        "",
        "",
    ]

    def draw(page, n):
        if n == 4:
            page.insert_text((55, 738), "Electronically signed by Jane Doe, RN", fontsize=10)
        text = (companions[n - 1] + f"   LMDS-{100 + n:06d}").strip() + ("." if n == 5 else "")
        page.insert_text((555 - pymupdf.get_text_length(text, fontsize=10), 752), text, fontsize=10)

    _build_bates_doc(path, 5, draw, "scan")


def _make_prefix_builder(prefix: str, kind: str = "scan") -> Callable[[Path], None]:
    def _build(path: Path) -> None:
        def draw(page, n):
            size = 12 if prefix.startswith("DEF_") else 14
            page.insert_text((380, 36 if n <= 2 else 755), prefix.format(40 + n), fontsize=size)
            page.insert_text((72, 510), f"See LMDS-{424 + 17 * n:06d}")

        _build_bates_doc(path, 4, draw, kind)
    return _build


def _bates_shared_footers_ref() -> str:
    companions = [
        "Printed 07/04/2025",
        "Mercy_Hospital_Records_2025.pdf",
        "Produced by Defendant Mercy Hospital in Doe v. Roe, No. 24-123",
        "Electronically signed by Jane Doe, RN",
        "",
    ]
    parts = []
    for n in range(1, 6):
        parts.append(f"Progress note body. Vitals on page {n}: BP 120/80, pulse 70. Plan: continue Lisinopril 10 mg daily.")
        if companions[n - 1]:
            parts.append(companions[n - 1])
        parts.append(f"LMDS-{100 + n:06d}")
    return " ".join(parts)


def _bates_prefix_ref(prefix: str) -> str:
    parts = []
    for n in range(1, 5):
        stamp = prefix.format(40 + n)
        body = f"Progress note body. Vitals on page {n}: BP 120/80, pulse 70. Plan: continue Lisinopril 10 mg daily. See LMDS-{424 + 17 * n:06d}"
        if n <= 2:
            parts.extend([stamp, body])
        else:
            parts.extend([body, stamp])
    return " ".join(parts)


def _bates_record_fields_ref(stamped: bool) -> str:
    parts = []
    for n in range(1, 5):
        parts.append(
            f"MRN: E00123456 Order ORD{8000 + n:07d} Accession #: S2025{n:06d} Accession SP{2025000 + n} "
            f"Progress note body. Vitals on page {n}: BP 120/80, pulse 70. Plan: continue Lisinopril 10 mg daily."
        )
        if stamped:
            parts.append(f"LMDS-{n:06d}")
    return " ".join(parts)


def _make_record_fields_builder(stamped: bool) -> Callable[[Path], None]:
    def _build(path: Path) -> None:
        def draw(page, n):
            page.insert_text((45, 27), "MRN:", fontsize=10)
            page.insert_text((130, 27), "E00123456", fontsize=10)
            page.insert_text((45, 50), "Order", fontsize=10)
            page.insert_text((130, 50), f"ORD{8000 + n:07d}", fontsize=10)
            page.insert_text((263, 30), "Accession #:", fontsize=10)
            page.insert_text((359, 30), f"S2025{n:06d}", fontsize=10)
            page.insert_text((480, 25), "Accession", fontsize=9)
            page.insert_text((480, 42), f"SP{2025000 + n}", fontsize=10)
            if stamped:
                page.insert_text((445, 765), f"LMDS-{n:06d}", fontsize=12)

        _build_bates_doc(path, 4, draw, "scan")
    return _build


@dataclass(frozen=True)
class EvalFixture:
    name: str
    filename: str
    build: Callable[[Path], None]
    reference: str
    expected_bates: Optional[list[Optional[str]]] = None  # per-page expected Bates label
    expected_table: Optional[list[tuple[str, ...]]] = None
    category: str = "scan"


EVAL_FIXTURES: list[EvalFixture] = [
    EvalFixture("scan_pdf", "scan.pdf", synthetic.build_scan_pdf, synthetic.SCAN_TEXT.replace("\n", " "),
                expected_bates=[None], category="scan"),
    EvalFixture("scan_bates_pdf", "scan_bates.pdf", synthetic.build_scan_bates_pdf, synthetic.SCAN_BATES_REFERENCE,
                expected_bates=["LMDS-001231"], category="bates"),
    EvalFixture("tiff_bates", "exhibit_bates.tiff", synthetic.build_tiff_bates, synthetic.TIFF_BATES_REFERENCE,
                expected_bates=["LMDS-003451"], category="bates"),
    EvalFixture("scan_blank_back_pdf", "duplex.pdf", synthetic.build_scan_blank_back_pdf,
                synthetic.SCAN_TEXT.replace("\n", " "), expected_bates=[None, None], category="scan"),
    EvalFixture("mixed_pdf", "packet.pdf", synthetic.build_mixed_pdf, synthetic.MIXED_REFERENCE,
                expected_bates=[None, None, None], category="scan"),
    EvalFixture("bad_digits_pdf", "bad_digits.pdf", synthetic.build_bad_digits_pdf, "Dose 19 mg on 01/19/2026",
                expected_bates=[None], category="lab"),
    EvalFixture("scan_standard_pdf", "scan_std.pdf", lab_compare.build_scan_standard_pdf, lab_compare.SCAN_STD_REF,
                expected_bates=[None], category="scan"),
    EvalFixture("scan_twocol_consult_pdf", "scan_consult.pdf", lab_compare.build_scan_twocol_consult_pdf,
                lab_compare.SCAN_CONSULT_REF, expected_bates=["LMDS-004567"], category="bates"),
    EvalFixture("scan_rotated_90_pdf", "scan_rot90.pdf", lab_compare.build_scan_rotated_pdf, lab_compare.ROTATED_REF,
                expected_bates=[None], category="scan"),
    EvalFixture("scan_skewed_pdf", "scan_skew.pdf", lab_compare.build_scan_skewed_pdf, lab_compare.SKEWED_REF,
                expected_bates=[None], category="scan"),
    EvalFixture("scan_fax_pdf", "scan_fax.pdf", lab_compare.build_scan_fax_pdf, lab_compare.FAX_REF,
                expected_bates=[None], category="scan"),
    EvalFixture("multipage_tiff", "exhibit.tiff", lab_compare.build_multipage_tiff, lab_compare.TIFF_REF,
                expected_bates=[None, None], category="scan"),
    EvalFixture("scan_lab_report_pdf", "lab_report.pdf", build_scan_lab_report_pdf, LAB_REFERENCE,
                expected_bates=["LMDS-005001"], expected_table=LAB_ROWS, category="lab"),
    EvalFixture("bates_shared_footers_scan", "shared.pdf", build_bates_shared_footers_scan,
                _bates_shared_footers_ref(),
                expected_bates=[f"LMDS-{n:06d}" for n in range(101, 106)], category="bates"),
    EvalFixture("bates_prefix_abc_scan", "abc.pdf", _make_prefix_builder("ABC{:07d}"),
                _bates_prefix_ref("ABC{:07d}"),
                expected_bates=[f"ABC{n:07d}" for n in range(41, 45)], category="bates"),
    EvalFixture("bates_prefix_def_scan", "def.pdf", _make_prefix_builder("DEF_{:08d}"),
                _bates_prefix_ref("DEF_{:08d}"),
                expected_bates=[f"DEF_{n:08d}" for n in range(41, 45)], category="bates"),
    EvalFixture("bates_prefix_smith_scan", "smith.pdf", _make_prefix_builder("SMITH-MED {:06d}"),
                _bates_prefix_ref("SMITH-MED {:06d}"),
                expected_bates=[f"SMITH-MED{n:06d}" for n in range(41, 45)], category="bates"),
    EvalFixture("bates_record_fields_stamped", "fields_stamped.pdf", _make_record_fields_builder(True),
                _bates_record_fields_ref(True),
                expected_bates=[f"LMDS-{n:06d}" for n in range(1, 5)], category="bates"),
    EvalFixture("bates_record_fields_unstamped", "fields_unstamped.pdf", _make_record_fields_builder(False),
                _bates_record_fields_ref(False),
                expected_bates=[None, None, None, None], category="bates"),
]


# ---------------------------------------------------------------------------
# Windows.Media.Ocr adapter for Docling BaseOcrModel (evaluation only)
# ---------------------------------------------------------------------------

def check_winrt_ocr() -> dict:
    """Inspect whether Windows.Media.Ocr and its local language packs are available."""
    info = {
        "available": False,
        "platform": sys.platform,
        "os_version": platform.version(),
        "languages": [],
        "max_image_dimension": None,
        "error": None,
    }
    if sys.platform != "win32":
        info["error"] = "Windows.Media.Ocr is only available on Windows"
        return info
    try:
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        langs = [str(lang.language_tag) for lang in OcrEngine.available_recognizer_languages]
        info["languages"] = langs
        info["max_image_dimension"] = int(OcrEngine.max_image_dimension)
        en = Language("en-US")
        engine = (
            OcrEngine.try_create_from_language(en)
            if OcrEngine.is_language_supported(en)
            else OcrEngine.try_create_from_user_profile_languages()
        )
        if engine is None:
            info["error"] = f"No Windows OCR language engine could be created (available={langs})"
            return info
        info["available"] = True
        return info
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info


def _build_winrt_docling_converter(artifacts_path: Path, *, force_full_page_ocr: bool,
                                   do_ocr: bool, do_tables: bool):
    """Build a Docling DocumentConverter backed by Windows.Media.Ocr (strictly local)."""
    from docling_core.types.doc import BoundingBox, CoordOrigin
    from docling_core.types.doc.page import BoundingRectangle, TextCell
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (
        OcrMode,
        PdfPipelineOptions,
        TableFormerMode,
        TableStructureOptions,
        TesseractCliOcrOptions,
    )
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from docling.models.base_ocr_model import BaseOcrModel
    from docling.pipeline.standard_pdf_pipeline import StandardPdfPipeline
    from docling.utils.profiling import TimeRecorder

    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.security.cryptography import CryptographicBuffer

    en = Language("en-US")
    winrt_engine = (
        OcrEngine.try_create_from_language(en)
        if OcrEngine.is_language_supported(en)
        else OcrEngine.try_create_from_user_profile_languages()
    )
    if winrt_engine is None:
        raise RuntimeError("Windows.Media.Ocr engine unavailable")
    max_dim = int(OcrEngine.max_image_dimension)

    def _recognize_pil(pil_img: Image.Image):
        import io
        w, h = pil_img.size
        downscale = 1.0
        work = pil_img
        if max(w, h) > max_dim:
            downscale = max_dim / float(max(w, h))
            work = pil_img.resize(
                (max(1, int(round(w * downscale))), max(1, int(round(h * downscale)))),
                Image.Resampling.LANCZOS,
            )

        async def _run():
            try:
                gray = work.convert("L")
                gw, gh = gray.size
                buf = CryptographicBuffer.create_from_byte_array(gray.tobytes())
                bitmap = SoftwareBitmap.create_copy_from_buffer(
                    buf, BitmapPixelFormat.GRAY8, gw, gh, BitmapAlphaMode.IGNORE
                )
            except Exception:
                from winrt.windows.graphics.imaging import BitmapDecoder
                from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

                png_io = io.BytesIO()
                work.convert("RGB").save(png_io, format="PNG")
                stream = InMemoryRandomAccessStream()
                writer = DataWriter(stream)
                writer.write_bytes(png_io.getvalue())
                await writer.store_async()
                await writer.flush_async()
                stream.seek(0)
                decoder = await BitmapDecoder.create_async(stream)
                raw_bmp = await decoder.get_software_bitmap_async()
                bitmap = SoftwareBitmap.convert(
                    raw_bmp, BitmapPixelFormat.BGRA8, BitmapAlphaMode.PREMULTIPLIED
                )
            return await winrt_engine.recognize_async(bitmap)

        res = asyncio.run(_run())
        words = []
        for line in res.lines:
            for word in line.words:
                rect = word.bounding_rect
                words.append((
                    str(word.text),
                    float(rect.x) / downscale,
                    float(rect.y) / downscale,
                    float(rect.x + rect.width) / downscale,
                    float(rect.y + rect.height) / downscale,
                ))
        return words

    class _WinRtOcrModel(BaseOcrModel):
        def __init__(self, enabled, artifacts_path, options, accelerator_options):
            super().__init__(
                enabled=enabled,
                artifacts_path=artifacts_path,
                options=options,
                accelerator_options=accelerator_options,
            )
            self.scale = getattr(self.options, "scale", 3.0)

        def __call__(self, conv_res, page_batch):
            if not self.enabled:
                yield from page_batch
                return
            for page in page_batch:
                if page._backend is None or not page._backend.is_valid():
                    yield page
                    continue
                with TimeRecorder(conv_res, "ocr"):
                    ocr_rects = self.get_ocr_rects(page)
                    all_cells = []
                    for ocr_rect in ocr_rects:
                        if ocr_rect.area() == 0:
                            continue
                        hi = page._backend.get_page_image(scale=self.scale, cropbox=ocr_rect)
                        words = _recognize_pil(hi)
                        for ix, (text, x1, y1, x2, y2) in enumerate(words):
                            left = x1 / self.scale + ocr_rect.l
                            top = y1 / self.scale + ocr_rect.t
                            right = x2 / self.scale + ocr_rect.l
                            bottom = y2 / self.scale + ocr_rect.t
                            all_cells.append(
                                TextCell(
                                    index=ix,
                                    text=text,
                                    orig=text,
                                    from_ocr=True,
                                    confidence=1.0,
                                    rect=BoundingRectangle.from_bounding_box(
                                        BoundingBox.from_tuple(
                                            coord=(left, top, right, bottom),
                                            origin=CoordOrigin.TOPLEFT,
                                        )
                                    ),
                                )
                            )
                    self.post_process_cells(all_cells, page, conv_res)
                yield page

        @classmethod
        def get_options_type(cls):
            return TesseractCliOcrOptions

    class _WinRtPdfPipeline(StandardPdfPipeline):
        def _make_ocr_model(self, art_path):
            return _WinRtOcrModel(
                enabled=self.pipeline_options.do_ocr,
                artifacts_path=art_path,
                options=self.pipeline_options.ocr_options,
                accelerator_options=self.pipeline_options.accelerator_options,
            )

    ocr_mode = OcrMode.FULL_PAGE if force_full_page_ocr else OcrMode.DEFAULT
    threads = 2 if _os.environ.get("OMP_THREAD_LIMIT") != "1" else 1
    pipeline_options = PdfPipelineOptions(
        artifacts_path=artifacts_path,
        generate_parsed_pages=do_ocr,
        do_ocr=do_ocr,
        do_table_structure=do_tables,
        do_code_enrichment=False,
        do_formula_enrichment=False,
        do_picture_classification=False,
        do_picture_description=False,
        do_chart_extraction=False,
        enable_remote_services=False,
        allow_external_plugins=False,
        ocr_options=TesseractCliOcrOptions(lang=["eng"], mode=ocr_mode),
        table_structure_options=TableStructureOptions(
            do_cell_matching=True,
            mode=TableFormerMode.ACCURATE,
        ),
        accelerator_options=AcceleratorOptions(
            num_threads=threads,
            device=AcceleratorDevice.CPU,
        ),
    )
    return DocumentConverter(
        allowed_formats=[InputFormat.PDF],
        format_options={
            InputFormat.PDF: PdfFormatOption(
                pipeline_cls=_WinRtPdfPipeline,
                pipeline_options=pipeline_options,
            ),
        },
    )


def _peak_memory_mb() -> float:
    proc = psutil.Process()
    mi = proc.memory_info()
    peak = getattr(mi, "peak_wset", mi.rss)
    return round(peak / (1024 * 1024), 1)


def _rss_mb() -> float:
    return round(psutil.Process().memory_info().rss / (1024 * 1024), 1)


def _evaluate_backend(backend: str, fixture_paths: dict[str, Path]) -> dict:
    """Run all fixtures through one backend ('tesseract' or 'winrt') offline."""
    orig_get_converter = docling_engine._get_converter
    orig_choose = docling_engine.choose_ocr_backend
    docling_engine.clear_converter_cache()

    winrt_cache: dict[tuple, object] = {}

    def _patched_get_converter(artifacts_path, ocr_backend, *, force_full_page_ocr, do_ocr, do_tables):
        if backend == "winrt":
            key = (str(artifacts_path), bool(force_full_page_ocr), bool(do_ocr), bool(do_tables))
            if key not in winrt_cache:
                winrt_cache.clear()
                winrt_cache[key] = _build_winrt_docling_converter(
                    artifacts_path,
                    force_full_page_ocr=force_full_page_ocr,
                    do_ocr=do_ocr,
                    do_tables=do_tables,
                )
            return winrt_cache[key]
        return orig_get_converter(
            artifacts_path,
            "tesseract",
            force_full_page_ocr=force_full_page_ocr,
            do_ocr=do_ocr,
            do_tables=do_tables,
        )

    docling_engine._get_converter = _patched_get_converter
    docling_engine.choose_ocr_backend = (lambda: "winrt") if backend == "winrt" else (lambda: "tesseract")

    rows = []
    rss_samples = []
    t_all = time.monotonic()
    try:
        with deny_outbound_sockets() as blocked_sockets:
            for fx in EVAL_FIXTURES:
                src = fixture_paths[fx.name]
                t0 = time.monotonic()
                result = doc2md.convert(src, ConvertOptions(ocr_engine="auto"), execution=Execution(workers=1))
                elapsed = round(time.monotonic() - t0, 3)
                rss_samples.append(_rss_mb())
                try:
                    sc = lab_score.score(result.markdown, fx.reference, expected_table=fx.expected_table)
                    cer = char_error_rate(result.markdown, fx.reference)
                    der = digit_error_rate(result.markdown, fx.reference)

                    bates_expected = 0
                    bates_found = 0
                    bates_dropped = 0
                    bates_wrong = 0
                    bates_dropped_flagged = 0
                    if fx.expected_bates is not None:
                        summary = result.trust_summary()
                        for page, exp in zip(result.pages, fx.expected_bates):
                            got = page.bates[0] if page.bates else None
                            if exp is not None:
                                bates_expected += 1
                                if got == exp:
                                    bates_found += 1
                                elif got is None:
                                    bates_dropped += 1
                                    if page.needs_review or summary.get("bates_range_incomplete"):
                                        bates_dropped_flagged += 1
                                else:
                                    bates_wrong += 1
                            else:
                                if got is not None:
                                    bates_wrong += 1

                    # Special check for bad_digits_pdf: must never leak swapped "91 mg"
                    bad_digits_leaked = (fx.name == "bad_digits_pdf" and "91 mg" in result.markdown)

                    rows.append({
                        "fixture": fx.name,
                        "category": fx.category,
                        "pages": len(result.pages),
                        "status": result.status,
                        "engines": sorted({p.engine for p in result.pages}),
                        "cer": cer,
                        "der": der,
                        "recall": sc["recall"],
                        "order": sc["order"],
                        "dup": sc["dup"],
                        "table_structure": sc.get("table_structure"),
                        "bates_expected": bates_expected,
                        "bates_found": bates_found,
                        "bates_dropped": bates_dropped,
                        "bates_dropped_flagged": bates_dropped_flagged,
                        "bates_wrong": bates_wrong,
                        "bad_digits_leaked": bad_digits_leaked,
                        "elapsed_s": elapsed,
                        "warnings": len(result.warnings),
                    })
                finally:
                    result.release()
    finally:
        docling_engine._get_converter = orig_get_converter
        docling_engine.choose_ocr_backend = orig_choose
        winrt_cache.clear()
        docling_engine.clear_converter_cache()

    total_time = round(time.monotonic() - t_all, 2)
    total_pages = sum(r["pages"] for r in rows)
    cer_vals = [r["cer"] for r in rows]
    der_vals = [r["der"] for r in rows if r["der"] is not None]
    return {
        "backend": backend,
        "blocked_network_attempts": blocked_sockets,
        "total_time_s": total_time,
        "total_pages": total_pages,
        "pages_per_sec": round(total_pages / total_time, 3) if total_time else 0.0,
        "mean_cer": round(sum(cer_vals) / len(cer_vals), 4) if cer_vals else 0.0,
        "mean_der": round(sum(der_vals) / len(der_vals), 4) if der_vals else 0.0,
        "bates_expected": sum(r["bates_expected"] for r in rows),
        "bates_found": sum(r["bates_found"] for r in rows),
        "bates_dropped": sum(r["bates_dropped"] for r in rows),
        "bates_dropped_flagged": sum(r["bates_dropped_flagged"] for r in rows),
        "bates_wrong": sum(r["bates_wrong"] for r in rows),
        "peak_rss_mb": max(rss_samples, default=0.0),
        "process_peak_wset_mb": _peak_memory_mb(),
        "fixtures": rows,
    }


def format_markdown(report: dict) -> str:
    lines = [
        f"OS: `{report['os']}` | Python: `{report['python']}` | Memory profile: `{report['memory_profile_gb']} GB`",
        f"WinRT OCR info: `{json.dumps(report['winrt_info'])}`",
        "",
        "## Headline Summary",
        "",
        "| Backend | Mean CER | Mean DER | Bates Found/Exp | Wrong Labels | Total Time | Pages/s | Peak RSS (MB) | Peak WSet (MB) | Outbound Net |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for b in report["backends"]:
        lines.append(
            f"| {b['backend']} | {b['mean_cer']:.4f} | {b['mean_der']:.4f} | "
            f"{b['bates_found']}/{b['bates_expected']} (dropped {b['bates_dropped']}, flagged {b['bates_dropped_flagged']}) | "
            f"{b['bates_wrong']} | {b['total_time_s']:.2f}s | {b['pages_per_sec']:.2f} | "
            f"{b['peak_rss_mb']:.1f} | {b['process_peak_wset_mb']:.1f} | {len(b['blocked_network_attempts'])} |"
        )
    if len(report["backends"]) == 2:
        t_rows = {r["fixture"]: r for r in report["backends"][0]["fixtures"]}
        w_rows = {r["fixture"]: r for r in report["backends"][1]["fixtures"]}
        lines += [
            "",
            "## Per-Fixture Comparison (Docling+Tesseract vs Docling+Windows.Media.Ocr)",
            "",
            "| Fixture | Cat | CER (Tess→WinRT) | DER (Tess→WinRT) | Bates (Tess→WinRT) | Wrong (T/W) | Time (Tess→WinRT) |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for fx in EVAL_FIXTURES:
            t, w = t_rows[fx.name], w_rows[fx.name]
            t_der = "—" if t["der"] is None else f"{t['der']:.4f}"
            w_der = "—" if w["der"] is None else f"{w['der']:.4f}"
            bates_col = "—" if t["bates_expected"] == 0 else f"{t['bates_found']}/{t['bates_expected']} → {w['bates_found']}/{w['bates_expected']}"
            lines.append(
                f"| {fx.name} | {fx.category} | {t['cer']:.4f} → {w['cer']:.4f} | "
                f"{t_der} → {w_der} | {bates_col} | {t['bates_wrong']}/{w['bates_wrong']} | "
                f"{t['elapsed_s']:.2f}s → {w['elapsed_s']:.2f}s |"
            )
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate Docling+Tesseract vs Docling+Windows.Media.Ocr locally.")
    parser.add_argument("--json", dest="json_out", help="Write full JSON report to this path")
    parser.add_argument("--backend", choices=["both", "tesseract", "winrt"], default="both")
    args = parser.parse_args(argv)

    winrt_info = check_winrt_ocr()
    backends_to_run = []
    if args.backend in ("both", "tesseract"):
        backends_to_run.append("tesseract")
    if args.backend in ("both", "winrt") and winrt_info["available"]:
        backends_to_run.append("winrt")

    with tempfile.TemporaryDirectory(prefix="doc2md-win-ocr-eval-") as tmp:
        root = Path(tmp)
        fixture_paths = {}
        for fx in EVAL_FIXTURES:
            p = root / fx.name / fx.filename
            p.parent.mkdir(parents=True, exist_ok=True)
            fx.build(p)
            fixture_paths[fx.name] = p

        results = [_evaluate_backend(b, fixture_paths) for b in backends_to_run]

    report = {
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "python": platform.python_version(),
        "memory_profile_gb": _os.environ.get("DOC2MD_MEMORY_GB", "16"),
        "winrt_info": winrt_info,
        "backends": results,
    }
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(format_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
