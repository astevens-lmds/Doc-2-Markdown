"""Multi-page TIFF, JPG, and PNG conversion through the Tier 1 preprocessing + Docling path."""
from __future__ import annotations

from typing import Optional

from .. import models
from ..errors import CorruptDocument, InvalidOptions
from ..results import InspectReport, PageInfo, SourceInfo
from .assemble import PageSet, collapse_ranges
from .docling_engine import DoclingEngine
from .pdf_engines import consistent_bates
from .run import Execution, _doc_method, _emit, _sha256_file, fingerprint
from .store import TemporaryPageStore, checkpoint_key
from .triage import detect_mixed_orientations, triage_pil_image

IMAGE_EXTENSIONS = (".tif", ".tiff", ".jpg", ".jpeg", ".png")


def _load_frames(path):
    """Open a raster image (single or multi-page TIFF) and return a list of RGB PIL copies."""
    from PIL import Image, ImageOps, ImageSequence

    try:
        with Image.open(path) as img:
            frames = []
            for frame in ImageSequence.Iterator(img):
                # Apply EXIF orientation tag if present on JPG/TIFF before copying
                fixed = ImageOps.exif_transpose(frame)
                frames.append(fixed.convert("RGB"))
            if not frames:
                raise CorruptDocument(f"Image has no frames: {path}")
            return frames
    except CorruptDocument:
        raise
    except Exception as exc:
        raise CorruptDocument(f"Unable to open image (file may be corrupt): {path}. Error: {exc}") from exc


def inspect_image(path, source_info: SourceInfo) -> InspectReport:
    """Inspect a TIFF, JPG, or PNG file and classify every frame."""
    frames = _load_frames(path)
    pages = []
    dims = {}
    for idx, frame in enumerate(frames, 1):
        tr = triage_pil_image(frame)
        dims[idx] = (float(frame.width), float(frame.height))
        pages.append(PageInfo(number=idx, chars=0, images=1, kind=tr.kind, triage=tr.triage))
    warnings = []
    mixed = detect_mixed_orientations(dims)
    if mixed:
        warnings.append(f"Mixed page orientation detected on page(s) {collapse_ranges(mixed)}.")
    src = SourceInfo(
        path=source_info.path,
        name=source_info.name,
        format=source_info.format,
        size_bytes=source_info.size_bytes,
        sha256=source_info.sha256,
        page_count=len(pages),
    )
    return InspectReport(source=src, supported=True, pages=tuple(pages), warnings=tuple(warnings))


def convert_image_pages(path, source_name: str, options, execution: Optional[Execution] = None,
                        progress=None, cancel=None, source_sha256: str = "") -> PageSet:
    """Convert a TIFF (single or multi-page), JPG, or PNG through preprocessing + Docling."""
    execution = execution or Execution()
    path = str(path)
    digest = _sha256_file(path)
    if source_sha256 and source_sha256 != digest:
        raise InvalidOptions("The source digest does not match the document")

    def check_cancel():
        if cancel is not None and cancel.cancelled:
            from ..errors import Cancelled
            raise Cancelled("Conversion cancelled")

    frames = _load_frames(path)
    page_count = len(frames)
    if options.page_range:
        start, end = options.page_range
        if not 1 <= start <= end <= page_count:
            raise InvalidOptions("Page range is outside the document")
        selected = list(range(start, end + 1))
    else:
        selected = list(range(1, page_count + 1))

    _emit(progress, 0, len(selected), "Checking pages...", "classify")
    triaged = []
    dims = {}
    for idx in selected:
        check_cancel()
        frame = frames[idx - 1]
        tr = triage_pil_image(frame)
        dims[idx] = (float(frame.width), float(frame.height))
        triaged.append((idx, frame, tr))
    mixed = detect_mixed_orientations(dims)

    done = [0]

    def on_page(_num):
        done[0] += 1
        _emit(progress, done[0], len(selected), "Converting pages...", "extract")

    output = DoclingEngine().convert_pil_frames(
        triaged,
        tables=options.tables,
        ocr_engine=getattr(options, "ocr_engine", "auto"),
        mixed_orientations=mixed,
        check_cancel=check_cancel,
        page_done=on_page,
    )

    store = execution.page_store or TemporaryPageStore()
    temporary = execution.page_store is None
    key = checkpoint_key(digest, fingerprint(options))
    run = store.open(key)
    run.lock(wait=False)
    try:
        actual_rev = models.active_model_revision()
        actual_engine = (
            "pymupdf"
            if all(p.engine == "pymupdf" for p in output.pages if p.status != "blank")
            else "docling"
        )
        run.save_window(
            selected[0], selected[-1], output.pages, output.warnings,
            actual_engine, tier="tier1_fallback" if output.fallback_pages else "tier1",
            route="docling", model_revision=actual_rev if actual_engine == "docling" else "",
        )
        statuses = {n: "skipped" for n in range(1, page_count + 1)}
        triages = {}
        engines = {}
        fallbacks = {}
        bates = {}
        warnings = list(output.warnings)
        if output.fallback_reason == "models_missing" and output.fallback_pages:
            label = (f"page {output.fallback_pages[0]}" if len(output.fallback_pages) == 1
                     else f"pages {collapse_ranges(output.fallback_pages)}")
            warnings.insert(
                0,
                f"Docling models are not installed; {label} fell back to local OCR. "
                f"Run '{models.DOWNLOAD_COMMAND}' (or '{models.OFFLINE_INSTALL_HINT}' offline).",
            )
        for p in output.pages:
            statuses[p.number] = p.status
            triages[p.number] = p.triage
            engines[p.number] = p.engine
            if p.fallback:
                fallbacks[p.number] = True
            if p.bates:
                bates[p.number] = p.bates
            warnings.extend(p.warnings)
        bates = consistent_bates(bates, len(selected))
        metadata = {"title": "", "author": "", "creation_date": "", "page_count": len(selected)}
        return PageSet(
            run=run,
            page_count=page_count,
            windows=[(selected[0], selected[-1])],
            statuses=statuses,
            bates=bates,
            header_sizes=set(),
            method=_doc_method(engines, statuses),
            source_name=source_name,
            metadata=metadata if options.include_metadata else None,
            wrap_xml=options.wrap_xml,
            warnings=warnings,
            triages=triages,
            engines=engines,
            fallbacks=fallbacks,
        )
    except BaseException:
        if temporary:
            run.discard()
            store.remove()
        else:
            run.close()
        raise
