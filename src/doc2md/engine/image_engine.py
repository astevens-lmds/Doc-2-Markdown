"""Multi-page TIFF, JPG, and PNG conversion through the page-window engine.

Frames are never decoded all up front: :func:`image_frame_count` inspects IFD
headers without reading pixel data, :func:`classify_image_triage` and
:func:`inspect_image` seek one frame at a time, and :func:`convert_image_pages`
runs through the same page-window engine as PDFs (workers, Docling slot pool,
per-window checkpoints, and resume).
"""
from __future__ import annotations

from typing import Optional

from ..errors import CorruptDocument
from ..results import InspectReport, PageInfo, SourceInfo
from .assemble import PageSet, collapse_ranges
from .run import Execution, convert_image_pages_windowed
from .triage import detect_mixed_orientations, triage_pil_image

IMAGE_EXTENSIONS = (".tif", ".tiff", ".jpg", ".jpeg", ".png")


def image_frame_count(path) -> int:
    """Return the number of frames in an image without decoding all pixels into memory."""
    from PIL import Image

    try:
        with Image.open(path) as img:
            count = int(getattr(img, "n_frames", 1))
            if count < 1:
                raise CorruptDocument(f"Image has no frames: {path}")
            return count
    except CorruptDocument:
        raise
    except Exception as exc:
        raise CorruptDocument(f"Unable to open image (file may be corrupt): {path}. Error: {exc}") from exc


def classify_image_triage(path: str, pages: list[int], check_cancel=lambda: None,
                          page_done=lambda n: None) -> dict:
    """Lazily seek and triage ``pages`` (1-based) one frame at a time."""
    from PIL import Image, ImageOps

    out = {}
    try:
        with Image.open(path) as img:
            multi = int(getattr(img, "n_frames", 1)) > 1
            for num in pages:
                check_cancel()
                if multi:
                    img.seek(num - 1)
                fixed = ImageOps.exif_transpose(img)
                try:
                    w, h = fixed.size
                    tr = triage_pil_image(fixed)
                finally:
                    if fixed is not img:
                        fixed.close()
                out[num] = (tr.kind, tr.triage, (float(w), float(h)), tr.reasons)
                page_done(num)
    except CorruptDocument:
        raise
    except Exception as exc:
        # Propagate cancellations unchanged
        from ..errors import Cancelled
        if isinstance(exc, Cancelled):
            raise
        raise CorruptDocument(f"Unable to read image frame: {path}. Error: {exc}") from exc
    return out


def inspect_image(path, source_info: SourceInfo) -> InspectReport:
    """Inspect a TIFF, JPG, or PNG file one frame at a time without decoding all frames."""
    count = image_frame_count(path)
    triaged = classify_image_triage(str(path), list(range(1, count + 1)))
    pages = []
    dims = {}
    for idx in range(1, count + 1):
        kind, tc, wh, reasons = triaged[idx]
        dims[idx] = wh
        pages.append(PageInfo(number=idx, chars=0, images=1, kind=kind, triage=tc,
                              scan_table="table_grid" in reasons))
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
    """Convert a TIFF (single or multi-page), JPG, or PNG through the page-window engine."""
    return convert_image_pages_windowed(
        path, source_name, options, execution, progress, cancel, source_sha256,
    )
