"""Tier 1 Docling page engine (layout, TableFormer, Apple Vision / Tesseract OCR).

Models (Heron layout + TableFormer accurate) are loaded **once per worker
process** strictly from the doc2md-owned local artifacts directory. EasyOCR and
every auto-download / remote service path are disabled. If Docling or its
models are unavailable or fail on a page, that page falls back cleanly to the
local Tesseract/PyMuPDF path with a typed warning and a ``retry=True`` flag so
a subsequent resume after ``doc2md models download`` reconverts it.
"""
from __future__ import annotations

import gc
import io
import logging
import os
import platform
import shutil
import sys
import threading
from pathlib import Path
from typing import Optional

from .. import models
from .model import PageResult, WindowContext, WindowOutput, ocr_failed
from .preprocess import preprocess_image, preprocess_pdf_page
from .triage import BLANK, DIGITAL_COMPLEX, SCAN_STANDARD

logger = logging.getLogger(__name__)

_CONVERTER_CACHE: dict[tuple, object] = {}
_CACHE_LOCK = threading.Lock()
_MISSING_MODELS_REASON = "models_missing"


def _docling_available() -> bool:
    import importlib.util
    return importlib.util.find_spec("docling") is not None


def _is_apple_silicon() -> bool:
    return sys.platform == "darwin" and platform.machine() == "arm64"


def _ocrmac_available() -> bool:
    if sys.platform != "darwin":
        return False
    import importlib.util
    return importlib.util.find_spec("ocrmac") is not None


def choose_ocr_backend() -> str:
    """Select local OCR engine for Docling: Apple Vision (ocrmac) on Apple Silicon,
    falling back to Tesseract CLI elsewhere or if ocrmac is unavailable."""
    if _is_apple_silicon() and _ocrmac_available():
        return "ocrmac"
    if sys.platform == "darwin" and _ocrmac_available():
        return "ocrmac"
    if shutil.which("tesseract"):
        return "tesseract"
    return "none"


def _silence_library_noise() -> None:
    """Prevent tqdm/transformers/docling progress output from polluting stdout/stderr."""
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    os.environ["TQDM_DISABLE"] = "1"
    try:
        from transformers.utils import logging as tf_logging
        tf_logging.disable_progress_bar()
        tf_logging.set_verbosity_error()
    except Exception:
        pass
    for name in ("docling", "docling_core", "docling_ibm_models", "docling_parse", "RapidOCR"):
        logging.getLogger(name).setLevel(logging.ERROR)


def clear_converter_cache() -> None:
    """Release cached Docling converters (for long-lived MCP/web processes)."""
    with _CACHE_LOCK:
        if _CONVERTER_CACHE:
            _CONVERTER_CACHE.clear()
            gc.collect()


def _get_converter(artifacts_path: Path, ocr_backend: str, *, force_full_page_ocr: bool,
                   do_ocr: bool, do_tables: bool):
    """Return a cached Docling DocumentConverter (at most one loaded per process)."""
    key = (str(artifacts_path), ocr_backend, bool(force_full_page_ocr), bool(do_ocr), bool(do_tables))
    with _CACHE_LOCK:
        cached = _CONVERTER_CACHE.get(key)
        if cached is not None:
            return cached
        # Keep at most one converter instance per process so mixed digital+scan runs
        # never pin two full sets of Docling weights in RAM at the same time.
        if _CONVERTER_CACHE:
            _CONVERTER_CACHE.clear()
            gc.collect()

        models.force_offline_environment()
        _silence_library_noise()

        from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import (
            OcrMacOptions,
            OcrMode,
            PdfPipelineOptions,
            TableFormerMode,
            TableStructureOptions,
            TesseractCliOcrOptions,
        )
        from docling.document_converter import DocumentConverter, PdfFormatOption

        ocr_mode = OcrMode.FULL_PAGE if force_full_page_ocr else OcrMode.DEFAULT
        if do_ocr:
            if ocr_backend == "ocrmac":
                ocr_options = OcrMacOptions(mode=ocr_mode)
            elif ocr_backend == "tesseract":
                ocr_options = TesseractCliOcrOptions(lang=["eng"], mode=ocr_mode)
            else:
                raise RuntimeError("No local OCR backend available (install ocrmac on macOS or tesseract)")
        else:
            # Digital-only layout + table pass: OCR disabled, never instantiate EasyOCR.
            ocr_options = OcrMacOptions() if ocr_backend == "ocrmac" else TesseractCliOcrOptions(lang=["eng"])

        # Bound threads per worker process so parallel workers never oversubscribe CPU.
        threads = 2 if os.environ.get("OMP_THREAD_LIMIT") != "1" else 1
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
            ocr_options=ocr_options,
            table_structure_options=TableStructureOptions(
                do_cell_matching=True,
                mode=TableFormerMode.ACCURATE,
            ),
            accelerator_options=AcceleratorOptions(
                num_threads=threads,
                device=AcceleratorDevice.CPU,
            ),
        )
        converter = DocumentConverter(
            allowed_formats=[InputFormat.PDF],
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
            },
        )
        _CONVERTER_CACHE[key] = converter
        return converter


def _images_to_pdf_bytes(images: list) -> bytes:
    """Wrap preprocessed RGB PIL images into a lossless in-memory PDF (1 page per image)."""
    import pymupdf

    with pymupdf.open() as pdf:
        for img in images:
            w, h = img.size
            # Store at 72 pt = 1 px/pt scaled to letter-ish width so Docling's scale=3
            # doesn't blow up an already-upscaled 200-300 DPI scan, while keeping exact pixels.
            # Using 144 DPI nominal point size keeps page.size ~ US Letter (~600x800 pt).
            pt_w = max(72.0, w * 72.0 / 200.0)
            pt_h = max(72.0, h * 72.0 / 200.0)
            page = pdf.new_page(width=pt_w, height=pt_h)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            page.insert_image(page.rect, stream=buf.getvalue())
        return pdf.tobytes()


def _export_page_markdown(doc, page_no: int) -> str:
    """Export one 1-based page from a DoclingDocument as clean Markdown.

    Includes both ``BODY`` and ``FURNITURE`` content layers so page headers,
    page footers, and Bates labels are available for the document-wide review pass.
    """
    from docling_core.types.doc import ContentLayer

    md = doc.export_to_markdown(
        page_no=page_no,
        included_content_layers={ContentLayer.BODY, ContentLayer.FURNITURE},
    )
    return (md or "").strip()


def _fallback_tesseract_page(reader, doc, number: int, kind: str, triage: str, ctx: WindowContext,
                             tables: dict, reason: str, *, include_page_warning: bool) -> PageResult:
    """Run the legacy Tesseract/PyMuPDF path for a single fallen-back page."""
    from .pdf_engines import find_bates

    page = doc[number - 1]
    warnings: list[str] = []
    if include_page_warning:
        warnings.append(f"Page {number}: Docling failed ({reason}); fell back to local OCR.")
    if kind == "blank":
        return PageResult(
            number=number, status="blank", engine="pymupdf", text="", warnings=warnings,
            kind=kind, triage=triage, tier="tier1_fallback", fallback=True, retry=False,
        )
    preflight = ctx.preflight.get(number)
    if number in ctx.untrusted:
        from .pdf_engines import trusted_ocr
        text, status = trusted_ocr(reader, page, number, warnings)
    else:
        text, status = reader._page_text(
            page, number, kind, "",
            use_ocr=ctx.force_ocr, use_vision=False,
            detect_headers=ctx.detect_headers, use_ai=False,
            preflight=tuple(preflight) if preflight is not None else None,
            warnings=warnings,
        )
    raw_ocr = text if status == "ok" and (ctx.force_ocr or kind in ("scan", "faint")) else None
    if number not in ctx.untrusted:
        text = reader._with_tables(text, tables.get(number - 1))
    return PageResult(
        number=number, status=status, engine="pymupdf", text=text, raw_ocr=raw_ocr,
        warnings=warnings, kind=kind, triage=triage, tier="tier1_fallback",
        bates=find_bates(text), fallback=True, retry=True,
    )


def _fallback_window(ctx: WindowContext, pages: list[int], check_cancel, page_done,
                     reason: str, *, models_missing: bool) -> WindowOutput:
    """Fall back an entire window to legacy PyMuPDF/Tesseract with typed warnings and retry flags."""
    from .._deps import HAS_PDFPLUMBER, HAS_TABULA
    from ..readers.pdf import _library_output_to_log
    from .pdf_engines import converter

    reader = converter()
    window_warnings: list[str] = []
    tables = {}
    indices = [n - 1 for n in pages]
    check_cancel()
    with _library_output_to_log():
        if ctx.tables != "off":
            if ctx.tables == "tabula" and HAS_TABULA:
                with reader.fitz.open(ctx.path) as probe:
                    total = len(probe)
                tables = reader.extract_tables_tabula(
                    ctx.path, total, None, None, window_warnings, pages=indices)
            elif HAS_PDFPLUMBER:
                tables = reader.extract_tables_pdfplumber(
                    ctx.path, None, None, window_warnings, pages=indices)
        results = []
        fallback_pages = []
        with reader.fitz.open(ctx.path) as doc:
            for number in pages:
                check_cancel()
                kind = ctx.kinds.get(number, "scan")
                triage = ctx.triages.get(number, SCAN_STANDARD)
                if kind == "blank":
                    results.append(PageResult(
                        number=number, status="blank", engine="pymupdf", text="",
                        kind="blank", triage=BLANK, tier="tier1",
                    ))
                else:
                    fallback_pages.append(number)
                    results.append(_fallback_tesseract_page(
                        reader, doc, number, kind, triage, ctx, tables, reason,
                        include_page_warning=not models_missing,
                    ))
                page_done(number)
    return WindowOutput(
        pages=results,
        warnings=window_warnings,
        fallback_pages=fallback_pages,
        fallback_reason=_MISSING_MODELS_REASON if models_missing else reason,
    )


def _ocr_pil_tesseract(image) -> tuple[str, Optional[str]]:
    """Fallback Tesseract OCR directly on a preprocessed PIL image."""
    from .._deps import get_pytesseract
    from ..readers.pdf import _canonical_tempdir

    engine = get_pytesseract()
    if not engine or not shutil.which("tesseract"):
        return "", "TesseractNotFoundError"
    _canonical_tempdir()
    try:
        return (engine.image_to_string(image, timeout=60) or "").strip(), None
    except Exception as exc:
        return "", type(exc).__name__


def _load_image_frame(img, page_no: int):
    """Seek a single 1-based frame on an open PIL image and return an RGB copy."""
    from PIL import ImageOps

    if getattr(img, "n_frames", 1) > 1:
        img.seek(page_no - 1)
    fixed = ImageOps.exif_transpose(img)
    return fixed.convert("RGB")


def _fallback_image_window(ctx: WindowContext, pages: list[int], check_cancel, page_done,
                           reason: str, *, models_missing: bool) -> WindowOutput:
    """Lazily seek and OCR an image window with Tesseract when Docling is unavailable."""
    from PIL import Image
    from .pdf_engines import find_bates

    results: list[PageResult] = []
    fallback_pages: list[int] = []
    with Image.open(ctx.path) as img:
        for num in pages:
            check_cancel()
            kind = ctx.kinds.get(num, "scan")
            triage = ctx.triages.get(num, SCAN_STANDARD)
            if kind == "blank" or triage == BLANK:
                results.append(PageResult(
                    number=num, status="blank", engine="pymupdf", text="",
                    kind="blank", triage=BLANK, tier="tier1",
                ))
                page_done(num)
                continue
            fallback_pages.append(num)
            frame = _load_image_frame(img, num)
            try:
                prep = preprocess_image(
                    frame, triage=triage, mixed_orientation=(num in ctx.mixed_orientations),
                )
            finally:
                frame.close()
            p_warnings = list(prep.warnings)
            if not models_missing:
                p_warnings.append(f"Page {num}: Docling failed ({reason}); fell back to local OCR.")
            fb_text, fb_err = _ocr_pil_tesseract(prep.image)
            prep.image.close()
            if fb_err:
                p_warnings.append(f"Page {num}: local OCR failed ({fb_err}).")
                status = "failed"
                fb_text = f"[Page {num} extraction failed. Review the original.]\n"
            elif not fb_text:
                if kind == "faint":
                    status = "blank"
                else:
                    status = "ok"
                    p_warnings.append(f"Page {num}: no OCR text. Check visible content.")
            else:
                status = "ok"
            results.append(PageResult(
                number=num, status=status, engine="pymupdf", text=fb_text,
                warnings=p_warnings, kind="blank" if status == "blank" else kind,
                triage=BLANK if status == "blank" else triage,
                tier="tier1_fallback", bates=find_bates(fb_text),
                fallback=True, retry=True,
            ))
            page_done(num)
    return WindowOutput(
        pages=results,
        warnings=[],
        fallback_pages=fallback_pages,
        fallback_reason=_MISSING_MODELS_REASON if models_missing else reason,
    )


class DoclingEngine:
    """Tier 1 page engine using local Docling (layout + TableFormer + ocrmac/Tesseract)."""

    name = "docling"

    def __init__(self):
        self.ocr_lines = {}

    def _artifacts_path(self, ctx: WindowContext) -> Path:
        return models.models_dir(ctx.models_dir or None)

    def _run_digital_batch(self, converter, pdf_path: str, batch_pages: list[int],
                           ctx: WindowContext) -> dict[int, str]:
        """Run Docling directly on consecutive born-digital complex pages (native text + TableFormer)."""
        first, last = batch_pages[0], batch_pages[-1]
        result = converter.convert(pdf_path, page_range=(first, last))
        doc = result.document
        return {num: _export_page_markdown(doc, num) for num in batch_pages}

    def _run_scanned_batch(self, converter, prep_images: list, batch_pages: list[int]) -> dict[int, str]:
        """Run Docling on preprocessed scanned page images packed as a lossless in-memory PDF."""
        from docling.datamodel.base_models import DocumentStream
        from .trust import ocr_lines

        pdf_bytes = _images_to_pdf_bytes(prep_images)
        stream = DocumentStream(name="window.pdf", stream=io.BytesIO(pdf_bytes))
        result = converter.convert(stream)
        for page in result.pages:
            self.ocr_lines[batch_pages[page.page_no - 1]] = list(ocr_lines(page))
        doc = result.document
        return {
            num: _export_page_markdown(doc, idx)
            for idx, num in enumerate(batch_pages, 1)
        }

    def _run_image_window(self, ctx: WindowContext, pages: list[int], check_cancel, page_done) -> WindowOutput:
        """Lazily seek and convert one window of image frames (TIFF/JPG/PNG) in bounded batches."""
        from PIL import Image
        from ..readers.pdf import _library_output_to_log
        from .pdf_engines import find_bates

        check_cancel()
        artifacts = self._artifacts_path(ctx)
        if not _docling_available():
            return _fallback_image_window(ctx, pages, check_cancel, page_done, "DoclingNotInstalled", models_missing=True)
        if not models.models_ready(artifacts):
            return _fallback_image_window(ctx, pages, check_cancel, page_done, _MISSING_MODELS_REASON, models_missing=True)

        models.force_offline_environment()
        ocr_backend = choose_ocr_backend()
        do_tables = ctx.tables != "off"
        if ocr_backend == "none":
            return _fallback_image_window(ctx, pages, check_cancel, page_done, "NoLocalOcrBackend", models_missing=False)
        try:
            conv_scan = _get_converter(
                artifacts, ocr_backend, force_full_page_ocr=True, do_ocr=True, do_tables=do_tables,
            )
        except Exception as exc:
            return _fallback_image_window(ctx, pages, check_cancel, page_done, type(exc).__name__, models_missing=False)

        results_by_page: dict[int, PageResult] = {}
        fallback_pages: list[int] = []
        scan_pages: list[int] = []
        for num in pages:
            kind = ctx.kinds.get(num, "scan")
            triage = ctx.triages.get(num, SCAN_STANDARD)
            if kind == "blank" or triage == BLANK:
                results_by_page[num] = PageResult(
                    number=num, status="blank", engine=self.name, text="",
                    kind="blank", triage=BLANK, tier="tier1",
                )
            else:
                scan_pages.append(num)

        # Decode and preprocess at most 4 frames at a time so multi-hundred-page TIFFs
        # keep frame memory under ~50 MB per worker.
        if scan_pages:
            with Image.open(ctx.path) as img:
                for chunk_start in range(0, len(scan_pages), 4):
                    sub_pages = scan_pages[chunk_start:chunk_start + 4]
                    check_cancel()
                    prepped = []
                    for num in sub_pages:
                        check_cancel()
                        triage = ctx.triages.get(num, SCAN_STANDARD)
                        frame = _load_image_frame(img, num)
                        try:
                            prep = preprocess_image(
                                frame, triage=triage, mixed_orientation=(num in ctx.mixed_orientations),
                            )
                        finally:
                            frame.close()
                        prepped.append(prep)

                    texts = None
                    batch_err = None
                    try:
                        with _library_output_to_log():
                            texts = self._run_scanned_batch(
                                conv_scan, [p.image for p in prepped], sub_pages,
                            )
                    except Exception as exc:
                        batch_err = exc

                    try:
                        if texts is not None:
                            for num, prep in zip(sub_pages, prepped):
                                text = texts.get(num, "")
                                kind = ctx.kinds.get(num, "scan")
                                triage = ctx.triages.get(num, SCAN_STANDARD)
                                p_warnings = list(prep.warnings)
                                if not text.strip():
                                    if kind == "faint":
                                        results_by_page[num] = PageResult(
                                            number=num, status="blank", engine=self.name, text="",
                                            warnings=p_warnings, kind="blank", triage=BLANK, tier="tier1",
                                        )
                                    else:
                                        fb_text, _ = _ocr_pil_tesseract(prep.image)
                                        if fb_text:
                                            p_warnings.append(
                                                f"Page {num}: Docling OCR returned no text; fell back to local Tesseract."
                                            )
                                            fallback_pages.append(num)
                                            results_by_page[num] = PageResult(
                                                number=num, status="ok", engine="pymupdf", text=fb_text,
                                                warnings=p_warnings, kind=kind, triage=triage,
                                                tier="tier1_fallback", bates=find_bates(fb_text),
                                                fallback=True, retry=True,
                                            )
                                        else:
                                            p_warnings.append(f"Page {num}: no OCR text. Check visible content.")
                                            results_by_page[num] = PageResult(
                                                number=num, status="ok", engine=self.name, text="",
                                                warnings=p_warnings, kind=kind, triage=triage, tier="tier1",
                                            )
                                else:
                                    results_by_page[num] = PageResult(
                                        number=num, status="ok", engine=self.name, text=text,
                                        warnings=p_warnings, kind=kind, triage=triage, tier="tier1",
                                        bates=find_bates(text),
                                    )
                                page_done(num)
                        else:
                            for num, prep in zip(sub_pages, prepped):
                                check_cancel()
                                kind = ctx.kinds.get(num, "scan")
                                triage = ctx.triages.get(num, SCAN_STANDARD)
                                p_warnings = list(prep.warnings)
                                try:
                                    if len(sub_pages) > 1:
                                        with _library_output_to_log():
                                            single = self._run_scanned_batch(conv_scan, [prep.image], [num])
                                        text = single.get(num, "")
                                        if text.strip() or kind == "faint":
                                            is_blank = not text.strip() and kind == "faint"
                                            results_by_page[num] = PageResult(
                                                number=num,
                                                status="blank" if is_blank else "ok",
                                                engine=self.name, text=text, warnings=p_warnings,
                                                kind="blank" if is_blank else kind,
                                                triage=BLANK if is_blank else triage,
                                                tier="tier1", bates=find_bates(text),
                                            )
                                            page_done(num)
                                            continue
                                    raise batch_err or RuntimeError("Docling failed")
                                except Exception as exc:
                                    p_warnings.append(
                                        f"Page {num}: Docling failed ({type(exc).__name__}); fell back to local OCR."
                                    )
                                    fallback_pages.append(num)
                                    fb_text, fb_err = _ocr_pil_tesseract(prep.image)
                                    if fb_err:
                                        p_warnings.append(f"Page {num}: local OCR failed ({fb_err}).")
                                        status = "failed"
                                        fb_text = f"[Page {num} extraction failed. Review the original.]\n"
                                    elif not fb_text and kind == "faint":
                                        status = "blank"
                                    else:
                                        status = "ok"
                                        if not fb_text:
                                            p_warnings.append(f"Page {num}: no OCR text. Check visible content.")
                                    results_by_page[num] = PageResult(
                                        number=num, status=status, engine="pymupdf", text=fb_text,
                                        warnings=p_warnings, kind="blank" if status == "blank" else kind,
                                        triage=BLANK if status == "blank" else triage,
                                        tier="tier1_fallback", bates=find_bates(fb_text),
                                        fallback=True, retry=True,
                                    )
                                    page_done(num)
                    finally:
                        for prep in prepped:
                            try:
                                prep.image.close()
                            except Exception:
                                pass

        ordered = []
        for num in pages:
            res = results_by_page[num]
            if res.status == "blank" and num not in scan_pages:
                page_done(num)
            ordered.append(res)
        return WindowOutput(
            pages=ordered,
            warnings=[],
            fallback_pages=fallback_pages,
            fallback_reason="page_error" if fallback_pages else "",
        )

    def run_window(self, ctx: WindowContext, pages: list, check_cancel, page_done) -> WindowOutput:
        if ctx.source_kind == "image":
            return self._run_image_window(ctx, pages, check_cancel, page_done)
        from ..readers.pdf import _library_output_to_log
        from .pdf_engines import converter as pdf_reader, find_bates

        check_cancel()
        artifacts = self._artifacts_path(ctx)
        if not _docling_available():
            return _fallback_window(ctx, pages, check_cancel, page_done, "DoclingNotInstalled", models_missing=True)
        if not models.models_ready(artifacts):
            return _fallback_window(ctx, pages, check_cancel, page_done, _MISSING_MODELS_REASON, models_missing=True)

        models.force_offline_environment()
        ocr_backend = choose_ocr_backend()
        do_tables = ctx.tables != "off"

        # Split non-blank pages in this window into digital_complex (native PDF text)
        # vs scanned/forced-OCR (rendered + preprocessed images).
        results_by_page: dict[int, PageResult] = {}
        fallback_pages: list[int] = []
        window_warnings: list[str] = []

        digital_pages: list[int] = []
        scanned_pages: list[int] = []
        for num in pages:
            kind = ctx.kinds.get(num, "scan")
            triage = ctx.triages.get(num, SCAN_STANDARD)
            if kind == "blank" or triage == BLANK:
                results_by_page[num] = PageResult(
                    number=num, status="blank", engine=self.name, text="",
                    kind="blank", triage=BLANK, tier="tier1",
                )
            elif triage == DIGITAL_COMPLEX and not ctx.force_ocr:
                digital_pages.append(num)
            else:
                scanned_pages.append(num)

        reader = pdf_reader()

        # 1. Digital complex pages (contiguous runs in native PDF space -> zero OCR degradation)
        if digital_pages:
            try:
                conv_digital = _get_converter(
                    artifacts, ocr_backend, force_full_page_ocr=False, do_ocr=False, do_tables=do_tables,
                )
            except Exception as exc:
                return _fallback_window(ctx, pages, check_cancel, page_done, type(exc).__name__, models_missing=False)

            runs = _contiguous_runs(digital_pages)
            with reader.fitz.open(ctx.path) as doc:
                for run_pages in runs:
                    check_cancel()
                    texts = None
                    batch_err = None
                    try:
                        with _library_output_to_log():
                            texts = self._run_digital_batch(conv_digital, ctx.path, run_pages, ctx)
                    except Exception as exc:
                        batch_err = exc
                    if texts is not None:
                        for num in run_pages:
                            text = texts.get(num, "")
                            if not text.strip():
                                # Never drop text silently on a digital page: fall back for this page.
                                fallback_pages.append(num)
                                results_by_page[num] = _fallback_tesseract_page(
                                    reader, doc, num, ctx.kinds.get(num, "text"),
                                    ctx.triages.get(num, DIGITAL_COMPLEX), ctx, {}, "EmptyDoclingOutput",
                                    include_page_warning=True,
                                )
                            else:
                                results_by_page[num] = PageResult(
                                    number=num, status="ok", engine=self.name, text=text,
                                    kind=ctx.kinds.get(num, "text"),
                                    triage=ctx.triages.get(num, DIGITAL_COMPLEX),
                                    tier="tier1", bates=find_bates(text),
                                )
                            page_done(num)
                    else:
                        # Batch failed: retry individually, falling back to legacy per page if needed.
                        for num in run_pages:
                            check_cancel()
                            try:
                                if len(run_pages) > 1:
                                    with _library_output_to_log():
                                        single = self._run_digital_batch(conv_digital, ctx.path, [num], ctx)
                                    text = single.get(num, "")
                                    if text.strip():
                                        results_by_page[num] = PageResult(
                                            number=num, status="ok", engine=self.name, text=text,
                                            kind=ctx.kinds.get(num, "text"),
                                            triage=ctx.triages.get(num, DIGITAL_COMPLEX),
                                            tier="tier1", bates=find_bates(text),
                                        )
                                        page_done(num)
                                        continue
                                raise batch_err or RuntimeError("Docling failed")
                            except Exception as exc:
                                fallback_pages.append(num)
                                results_by_page[num] = _fallback_tesseract_page(
                                    reader, doc, num, ctx.kinds.get(num, "text"),
                                    ctx.triages.get(num, DIGITAL_COMPLEX), ctx, {}, type(exc).__name__,
                                    include_page_warning=True,
                                )
                                page_done(num)

        # 2. Scanned / hard / force_ocr pages (adaptive render + deterministic preprocess + Docling OCR)
        if scanned_pages:
            conv_scan = None
            conv_err = None
            if ocr_backend == "none":
                conv_err = RuntimeError("NoLocalOcrBackend")
            else:
                try:
                    conv_scan = _get_converter(
                        artifacts, ocr_backend, force_full_page_ocr=True, do_ocr=True, do_tables=do_tables,
                    )
                except Exception as exc:
                    conv_err = exc

            with reader.fitz.open(ctx.path) as doc:
                if conv_scan is None:
                    for num in scanned_pages:
                        check_cancel()
                        fallback_pages.append(num)
                        results_by_page[num] = _fallback_tesseract_page(
                            reader, doc, num, ctx.kinds.get(num, "scan"),
                            ctx.triages.get(num, SCAN_STANDARD), ctx, {}, type(conv_err).__name__,
                            include_page_warning=True,
                        )
                        page_done(num)
                else:
                    # Preprocess pages in this window (small batches to bound peak memory).
                    for chunk_start in range(0, len(scanned_pages), 8):
                        sub_pages = scanned_pages[chunk_start:chunk_start + 8]
                        check_cancel()
                        prepped = []
                        for num in sub_pages:
                            check_cancel()
                            triage = ctx.triages.get(num, SCAN_STANDARD)
                            mixed = num in ctx.mixed_orientations
                            prep = preprocess_pdf_page(
                                doc[num - 1], triage, fitz_mod=reader.fitz, mixed_orientation=mixed,
                            )
                            prepped.append(prep)

                        texts = None
                        batch_err = None
                        try:
                            with _library_output_to_log():
                                texts = self._run_scanned_batch(
                                    conv_scan, [p.image for p in prepped], sub_pages,
                                )
                        except Exception as exc:
                            batch_err = exc

                        if texts is not None:
                            for num, prep in zip(sub_pages, prepped):
                                text = texts.get(num, "")
                                kind = ctx.kinds.get(num, "scan")
                                triage = ctx.triages.get(num, SCAN_STANDARD)
                                p_warnings = list(prep.warnings)
                                if not text.strip():
                                    if kind == "faint":
                                        results_by_page[num] = PageResult(
                                            number=num, status="blank", engine=self.name, text="",
                                            warnings=p_warnings, kind="blank", triage=BLANK, tier="tier1",
                                        )
                                    else:
                                        # Try Tesseract on the preprocessed image before declaring empty.
                                        fb_text, fb_err = _ocr_pil_tesseract(prep.image)
                                        if fb_text:
                                            p_warnings.append(
                                                f"Page {num}: Docling OCR returned no text; fell back to local Tesseract."
                                            )
                                            fallback_pages.append(num)
                                            results_by_page[num] = PageResult(
                                                number=num, status="ok", engine="pymupdf", text=fb_text,
                                                warnings=p_warnings, kind=kind, triage=triage,
                                                tier="tier1_fallback", bates=find_bates(fb_text),
                                                fallback=True, retry=True,
                                            )
                                        else:
                                            p_warnings.append(f"Page {num}: no OCR text. Check visible content.")
                                            results_by_page[num] = PageResult(
                                                number=num, status="ok", engine=self.name, text="",
                                                warnings=p_warnings, kind=kind, triage=triage, tier="tier1",
                                            )
                                else:
                                    results_by_page[num] = PageResult(
                                        number=num, status="ok", engine=self.name, text=text,
                                        warnings=p_warnings, kind=kind, triage=triage, tier="tier1",
                                        bates=find_bates(text),
                                    )
                                page_done(num)
                        else:
                            # Batch failed: retry individually, falling back to Tesseract per page on error.
                            for num, prep in zip(sub_pages, prepped):
                                check_cancel()
                                kind = ctx.kinds.get(num, "scan")
                                triage = ctx.triages.get(num, SCAN_STANDARD)
                                try:
                                    if len(sub_pages) > 1:
                                        with _library_output_to_log():
                                            single = self._run_scanned_batch(conv_scan, [prep.image], [num])
                                        text = single.get(num, "")
                                        if text.strip() or kind == "faint":
                                            results_by_page[num] = PageResult(
                                                number=num,
                                                status="blank" if (not text.strip() and kind == "faint") else "ok",
                                                engine=self.name, text=text, warnings=list(prep.warnings),
                                                kind="blank" if (not text.strip() and kind == "faint") else kind,
                                                triage=BLANK if (not text.strip() and kind == "faint") else triage,
                                                tier="tier1", bates=find_bates(text),
                                            )
                                            page_done(num)
                                            continue
                                    raise batch_err or RuntimeError("Docling failed")
                                except Exception as exc:
                                    fallback_pages.append(num)
                                    results_by_page[num] = _fallback_tesseract_page(
                                        reader, doc, num, kind, triage, ctx, {}, type(exc).__name__,
                                        include_page_warning=True,
                                    )
                                    page_done(num)

        # Ensure pages are returned in exact requested order (blank pages also emit page_done).
        ordered = []
        for num in pages:
            res = results_by_page[num]
            if res.status == "blank" and num not in digital_pages and num not in scanned_pages:
                page_done(num)
            ordered.append(res)
        return WindowOutput(
            pages=ordered,
            warnings=window_warnings,
            fallback_pages=fallback_pages,
            fallback_reason="page_error" if fallback_pages else "",
        )

    def convert_pil_frames(self, frames: list[tuple[int, object, object]], *, tables: str = "auto",
                           ocr_engine: str = "auto", mixed_orientations: set[int] = frozenset(),
                           models_override: Optional[str] = None,
                           check_cancel=lambda: None, page_done=lambda n: None) -> WindowOutput:
        """Convert standalone image frames (TIFF, JPG, PNG) through the exact same Tier 1 path."""
        from ..readers.pdf import _library_output_to_log
        from .pdf_engines import find_bates

        artifacts = models.models_dir(models_override or None)
        use_docling = (
            ocr_engine != "tesseract"
            and _docling_available()
            and models.models_ready(artifacts)
        )
        models_missing = ocr_engine != "tesseract" and (not _docling_available() or not models.models_ready(artifacts))
        ocr_backend = choose_ocr_backend() if use_docling else "none"
        conv_scan = None
        init_err = None
        if use_docling and ocr_backend != "none":
            try:
                conv_scan = _get_converter(
                    artifacts, ocr_backend, force_full_page_ocr=True, do_ocr=True, do_tables=(tables != "off"),
                )
            except Exception as exc:
                init_err = exc
                conv_scan = None

        results: list[PageResult] = []
        fallback_pages: list[int] = []

        for num, raw_img, tr in frames:
            check_cancel()
            if tr.triage == BLANK:
                results.append(PageResult(
                    number=num, status="blank", engine=self.name if conv_scan else "pymupdf",
                    text="", kind="blank", triage=BLANK, tier="tier1",
                ))
                page_done(num)
                continue

            prep = preprocess_image(
                raw_img, triage=tr.triage, mixed_orientation=(num in mixed_orientations),
            )
            p_warnings = list(prep.warnings)

            if conv_scan is not None:
                try:
                    with _library_output_to_log():
                        texts = self._run_scanned_batch(conv_scan, [prep.image], [num])
                    text = texts.get(num, "")
                    if text.strip():
                        results.append(PageResult(
                            number=num, status="ok", engine=self.name, text=text,
                            warnings=p_warnings, kind=tr.kind, triage=tr.triage,
                            tier="tier1", bates=find_bates(text),
                        ))
                        page_done(num)
                        continue
                    # Empty output on non-faint image: try Tesseract fallback
                    fb_text, fb_err = _ocr_pil_tesseract(prep.image)
                    if fb_text:
                        p_warnings.append(f"Page {num}: Docling OCR returned no text; fell back to local Tesseract.")
                        fallback_pages.append(num)
                        results.append(PageResult(
                            number=num, status="ok", engine="pymupdf", text=fb_text,
                            warnings=p_warnings, kind=tr.kind, triage=tr.triage,
                            tier="tier1_fallback", bates=find_bates(fb_text),
                            fallback=True, retry=True,
                        ))
                    elif tr.kind == "faint":
                        results.append(PageResult(
                            number=num, status="blank", engine=self.name, text="",
                            warnings=p_warnings, kind="blank", triage=BLANK, tier="tier1",
                        ))
                    else:
                        p_warnings.append(f"Page {num}: no OCR text. Check visible content.")
                        results.append(PageResult(
                            number=num, status="ok", engine=self.name, text="",
                            warnings=p_warnings, kind=tr.kind, triage=tr.triage, tier="tier1",
                        ))
                    page_done(num)
                    continue
                except Exception as exc:
                    p_warnings.append(f"Page {num}: Docling failed ({type(exc).__name__}); fell back to local OCR.")
                    fallback_pages.append(num)
            elif init_err is not None:
                p_warnings.append(f"Page {num}: Docling failed ({type(init_err).__name__}); fell back to local OCR.")
                fallback_pages.append(num)
            elif models_missing:
                fallback_pages.append(num)

            # Tesseract fallback (or explicit ocr_engine="tesseract")
            fb_text, fb_err = _ocr_pil_tesseract(prep.image)
            if fb_err:
                p_warnings.append(f"Page {num}: local OCR failed ({fb_err}).")
                status = "failed"
                fb_text = f"[Page {num} extraction failed. Review the original.]\n"
            elif not fb_text:
                if tr.kind == "faint":
                    status = "blank"
                else:
                    status = "ok"
                    p_warnings.append(f"Page {num}: no OCR text. Check visible content.")
            else:
                status = "ok"

            is_fb = ocr_engine != "tesseract"
            results.append(PageResult(
                number=num, status=status, engine="pymupdf", text=fb_text,
                warnings=p_warnings, kind="blank" if status == "blank" else tr.kind,
                triage=BLANK if status == "blank" else tr.triage,
                tier="tier1_fallback" if is_fb else "legacy",
                bates=find_bates(fb_text),
                fallback=is_fb,
                retry=is_fb or ocr_failed(p_warnings),
            ))
            page_done(num)

        return WindowOutput(
            pages=results,
            warnings=[],
            fallback_pages=fallback_pages,
            fallback_reason=_MISSING_MODELS_REASON if models_missing else ("page_error" if fallback_pages else ""),
        )


def _contiguous_runs(numbers: list[int]) -> list[list[int]]:
    if not numbers:
        return []
    runs = [[numbers[0]]]
    for n in numbers[1:]:
        if n == runs[-1][-1] + 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    return runs
