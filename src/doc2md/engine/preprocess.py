"""Deterministic, local-only image preprocessing for scanned pages and image inputs.

Clean digital pages skip this module entirely. Scanned pages (``scan_standard``,
``scan_hard``) and standalone raster images (TIFF, JPG, PNG) go through:

1. Adaptive rendering at 200–300 DPI (raising DPI or upscaling small pages so
   the short side is at least ~1600 px before OCR).
2. Auto-rotation (0° / 90° / 180° / 270°) via Tesseract OSD with deterministic
   projection-profile / Apple Vision fallback.
3. Fine deskewing (0.5°–15°) via projection-profile variance maximization with
   white border fill.
4. Fax and contrast cleanup (adaptive CLAHE contrast normalization and guarded
   speckle removal) only when low contrast or fax noise is detected.
"""
from __future__ import annotations

import math
import shutil
import sys
from dataclasses import dataclass, field
from typing import Optional

from .triage import SCAN_HARD

MIN_SHORT_SIDE_PX = 1600
MAX_LONG_SIDE_PX = 4096
STANDARD_DPI = 200
HARD_DPI = 300
MAX_RENDER_DPI = 400


@dataclass
class PreprocessResult:
    image: object                        # PIL.Image.Image (RGB)
    dpi: int = STANDARD_DPI
    rotation_deg: int = 0                # clockwise degrees applied (0, 90, 180, 270)
    skew_deg: float = 0.0                # deskew angle applied (degrees)
    upscaled: bool = False
    enhanced: bool = False
    mixed_orientation: bool = False
    warnings: list[str] = field(default_factory=list)


def choose_render_dpi(width_pt: float, height_pt: float, triage: str = "scan_standard") -> int:
    """Adaptive 200–300 DPI selection with small-page upscaling to >= 1600 px short side."""
    base = HARD_DPI if triage == SCAN_HARD else STANDARD_DPI
    short_in = min(width_pt, height_pt) / 72.0
    if short_in <= 0:
        return base
    needed = math.ceil(MIN_SHORT_SIDE_PX / short_in)
    if needed > base:
        return min(MAX_RENDER_DPI, needed)
    return base


def upscale_if_small(image, min_short_side: int = MIN_SHORT_SIDE_PX,
                     max_long_side: int = MAX_LONG_SIDE_PX):
    """Upscale small raster pages so the short side is at least ``min_short_side`` px."""
    from PIL import Image

    w, h = image.size
    short_side, long_side = min(w, h), max(w, h)
    if short_side <= 0 or short_side >= min_short_side:
        return image, False
    scale = min(min_short_side / short_side, max_long_side / max(1, long_side))
    if scale <= 1.02:
        return image, False
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    return image.resize((new_w, new_h), Image.Resampling.LANCZOS), True


def _osd_rotation(image) -> Optional[int]:
    """Detect clockwise rotation (0/90/180/270) via Tesseract OSD when installed."""
    if not shutil.which("tesseract"):
        return None
    from .._deps import get_pytesseract
    from ..readers.pdf import _canonical_tempdir

    pytesseract = get_pytesseract()
    if pytesseract is None:
        return None
    _canonical_tempdir()
    try:
        # OSD works best on a reasonably sized grayscale copy.
        probe = image.convert("L")
        if max(probe.size) > 2200:
            scale = 2200.0 / max(probe.size)
            probe = probe.resize((max(1, int(probe.width * scale)), max(1, int(probe.height * scale))))
        osd = pytesseract.image_to_osd(probe, output_type=pytesseract.Output.DICT, timeout=15)
        rotate = int(osd.get("rotate", 0)) % 360
        conf = float(osd.get("orientation_conf", 0.0))
        if rotate in (0, 90, 180, 270) and conf >= 2.0:
            return rotate
    except Exception:
        return None
    return None


def _vision_orientation_score(image) -> tuple[float, int]:
    """Score upright readability via Apple Vision on macOS (local only)."""
    if sys.platform != "darwin":
        return 0.0, 0
    try:
        from ocrmac import ocrmac
    except ImportError:
        return 0.0, 0
    try:
        probe = image.convert("RGB")
        if max(probe.size) > 1200:
            scale = 1200.0 / max(probe.size)
            probe = probe.resize((max(1, int(probe.width * scale)), max(1, int(probe.height * scale))))
        boxes = ocrmac.OCR(probe, recognition_level="fast").recognize()
        if not boxes:
            return 0.0, 0
        chars = sum(len(text.strip()) for text, _, _ in boxes)
        mean_conf = sum(float(conf) for _, conf, _ in boxes) / len(boxes)
        return mean_conf * min(chars, 200), chars
    except Exception:
        return 0.0, 0


def _projection_is_vertical(gray_np) -> bool:
    """True when text lines run vertically (90° or 270° rotated) based on projection variance."""
    import numpy as np

    h, w = gray_np.shape
    if h < 40 or w < 40:
        return False
    bg = float(np.percentile(gray_np, 75))
    ink = (gray_np < bg - 25.0).astype(np.float32)
    if float(ink.mean()) < 0.002:
        return False
    row_proj = ink.mean(axis=1)
    col_proj = ink.mean(axis=0)
    h_var = float(np.var(row_proj))
    v_var = float(np.var(col_proj))
    return v_var > h_var * 2.0 and v_var > 1e-5


def detect_orientation(image) -> int:
    """Detect clockwise degrees (0, 90, 180, 270) needed to make ``image`` upright."""
    import numpy as np

    osd = _osd_rotation(image)
    if osd is not None:
        return osd

    gray = image.convert("L")
    if max(gray.size) > 800:
        scale = 800.0 / max(gray.size)
        gray = gray.resize((max(1, int(gray.width * scale)), max(1, int(gray.height * scale))))
    arr = np.asarray(gray, dtype=np.uint8)

    if _projection_is_vertical(arr):
        # Projection variance alone can fire on vertical rules in an upright sparse
        # form. Compare 0°, 90°, and 270° with local OCR (Apple Vision on macOS) and
        # rotate ONLY when a rotated candidate decisively beats upright (0°).
        if sys.platform == "darwin":
            from PIL import Image
            s0, c0 = _vision_orientation_score(image)
            s90, c90 = _vision_orientation_score(image.transpose(Image.Transpose.ROTATE_270))
            s270, c270 = _vision_orientation_score(image.transpose(Image.Transpose.ROTATE_90))
            best_deg, best_s, best_c, alt_s = (
                (90, s90, c90, s270) if s90 >= s270 else (270, s270, c270, s90)
            )
            if best_c >= 12 and best_s > max(s0 * 1.25, alt_s * 1.15, 0.0):
                return best_deg
        return 0
    return 0


def rotate_clockwise(image, degrees: int):
    """Apply an exact lossless clockwise 90/180/270 rotation to a PIL image."""
    from PIL import Image

    deg = degrees % 360
    if deg == 90:
        return image.transpose(Image.Transpose.ROTATE_270)
    if deg == 180:
        return image.transpose(Image.Transpose.ROTATE_180)
    if deg == 270:
        return image.transpose(Image.Transpose.ROTATE_90)
    return image


def detect_skew_angle(gray_np, max_angle: float = 15.0) -> float:
    """Estimate small skew angle in degrees via projection-profile variance maximization.

    Returns the clockwise correction angle (degrees) to level horizontal text
    lines, or ``0.0`` when the page is straight or lacks clear text lines.
    """
    import cv2
    import numpy as np

    h, w = gray_np.shape
    if h < 48 or w < 48:
        return 0.0
    # Downsample to <= 600 px on long edge for deterministic, fast (~10 ms) sweep.
    max_side = max(h, w)
    if max_side > 600:
        scale = 600.0 / max_side
        small = cv2.resize(gray_np, (max(1, int(w * scale)), max(1, int(h * scale))),
                           interpolation=cv2.INTER_AREA)
    else:
        small = gray_np

    bg = float(np.percentile(small, 75))
    ink = (small < (bg - 20.0)).astype(np.uint8)
    ink_ratio = float(ink.mean())
    if ink_ratio < 0.002 or ink_ratio > 0.6:
        return 0.0

    sh, sw = ink.shape
    center = (sw * 0.5, sh * 0.5)

    def score_angle(angle: float) -> float:
        if angle == 0.0:
            rot = ink
        else:
            mat = cv2.getRotationMatrix2D(center, angle, 1.0)
            rot = cv2.warpAffine(ink, mat, (sw, sh), flags=cv2.INTER_NEAREST,
                                 borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        profile = rot.sum(axis=1, dtype=np.float64)
        return float(np.var(profile))

    base_score = score_angle(0.0)
    if base_score <= 0:
        return 0.0

    best_angle, best_score = 0.0, base_score
    for deg in range(-int(max_angle), int(max_angle) + 1):
        if deg == 0:
            continue
        sc = score_angle(float(deg))
        if sc > best_score:
            best_score, best_angle = sc, float(deg)

    # Fine 0.2° refinement around the best coarse angle
    coarse = best_angle
    for step in range(-4, 5):
        cand = round(coarse + step * 0.2, 2)
        if abs(cand) > max_angle:
            continue
        sc = score_angle(cand)
        if sc > best_score:
            best_score, best_angle = sc, cand

    # Only deskew when variance improves meaningfully and tilt is >= 0.5°
    if abs(best_angle) < 0.5 or best_score < base_score * 1.08:
        return 0.0
    return round(best_angle, 2)


def deskew_image(image, angle_deg: float):
    """Rotate a PIL image by ``angle_deg`` (counter-clockwise OpenCV convention) with white fill."""
    if abs(angle_deg) < 0.5:
        return image
    import cv2
    import numpy as np
    from PIL import Image

    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    h, w = rgb.shape[:2]
    center = (w * 0.5, h * 0.5)
    mat = cv2.getRotationMatrix2D(center, angle_deg, 1.0)
    cos = abs(mat[0, 0])
    sin = abs(mat[0, 1])
    new_w = int(math.ceil(h * sin + w * cos))
    new_h = int(math.ceil(h * cos + w * sin))
    mat[0, 2] += (new_w - w) * 0.5
    mat[1, 2] += (new_h - h) * 0.5
    rotated = cv2.warpAffine(
        rgb, mat, (new_w, new_h), flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT, borderValue=(255, 255, 255),
    )
    return Image.fromarray(rotated, mode="RGB")


def enhance_fax_contrast(image, *, force: bool = False):
    """Clean up faint scans, low-contrast faxes, and isolated speckle noise.

    Clean, high-contrast scans are returned untouched (``enhanced=False``).
    """
    import cv2
    import numpy as np
    from PIL import Image

    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    min_val = int(gray.min())
    if min_val == 255:
        return image, False

    p50, p95 = np.percentile(gray, [50, 95])
    bg = max(float(p50), float(p95), 1.0)
    ink_mask = gray < (bg - 20.0)
    ink_ratio = float(ink_mask.mean())

    low_contrast = False
    if min_val >= 220:
        low_contrast = True
    elif ink_ratio > 0.0002:
        dark_p10 = float(np.percentile(gray[ink_mask], 10))
        if dark_p10 > 145.0 or (bg - dark_p10) < 85.0:
            low_contrast = True
    elif (int(gray.max()) - min_val) < 60:
        low_contrast = True

    # Detect isolated salt-and-pepper fax speckles
    noisy = False
    if gray.shape[0] >= 32 and gray.shape[1] >= 32 and ink_ratio > 0.001:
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

    if not (force or low_contrast or noisy):
        return image, False

    out = gray
    if noisy:
        out = cv2.medianBlur(out, 3)

    # Stretch dynamic range gently so faint gray text becomes crisp dark ink on white.
    lo = float(np.percentile(out, 1))
    hi = float(np.percentile(out, 96))
    if hi - lo >= 3.0:
        stretched = np.clip((out.astype(np.float32) - lo) * (255.0 / (hi - lo)), 0, 255).astype(np.uint8)
    else:
        stretched = out

    if low_contrast or force:
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        enhanced_gray = clahe.apply(stretched)
        # Keep bright background white to avoid gray haze on clean paper margins
        bg_val = float(np.percentile(enhanced_gray, 90))
        if bg_val > 180.0:
            enhanced_gray = np.where(enhanced_gray >= bg_val - 12.0, 255, enhanced_gray).astype(np.uint8)
    else:
        enhanced_gray = stretched

    return Image.fromarray(enhanced_gray, mode="L").convert("RGB"), True


def preprocess_image(image, triage: str = "scan_standard", *, dpi: int = STANDARD_DPI,
                     mixed_orientation: bool = False) -> PreprocessResult:
    """Run deterministic preprocessing on a scanned page or raster image."""
    import numpy as np

    img = image.convert("RGB")
    warnings: list[str] = []

    # 1. Upscale small pages so short side >= ~1600 px
    img, upscaled = upscale_if_small(img)

    # 2. Auto-rotate (0 / 90 / 180 / 270)
    rotation_deg = detect_orientation(img)
    if rotation_deg:
        img = rotate_clockwise(img, rotation_deg)

    # 3. Fine deskew (0.5°–15°)
    gray = np.asarray(img.convert("L"), dtype=np.uint8)
    skew_deg = detect_skew_angle(gray)
    if abs(skew_deg) >= 0.5:
        img = deskew_image(img, skew_deg)

    # 4. Fax & contrast cleanup (only when faint/low-contrast/noisy, or hard scan with low contrast)
    img, enhanced = enhance_fax_contrast(img, force=False)

    return PreprocessResult(
        image=img,
        dpi=dpi,
        rotation_deg=rotation_deg,
        skew_deg=skew_deg,
        upscaled=upscaled,
        enhanced=enhanced,
        mixed_orientation=mixed_orientation,
        warnings=warnings,
    )


def preprocess_pdf_page(page, triage: str = "scan_standard", *, fitz_mod=None,
                        mixed_orientation: bool = False) -> PreprocessResult:
    """Render a scanned PDF page adaptively (200–300 DPI) and preprocess it for OCR."""
    from PIL import Image

    if fitz_mod is None:
        import pymupdf as fitz_mod
    dpi = choose_render_dpi(page.rect.width, page.rect.height, triage)
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz_mod.csRGB, alpha=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    return preprocess_image(image, triage=triage, dpi=dpi, mixed_orientation=mixed_orientation)
