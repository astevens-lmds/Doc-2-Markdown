"""Phase 3b tests: per-page triage, preprocessing, Docling Tier 1, routing, fallback,
model provisioning (offline --from), checkpoint keys & resume, image inputs, and
sandbox-exec zero-egress Docling verification.

Synthetic inputs only.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import numpy as np
import pymupdf
import pytest
from PIL import Image, ImageDraw, ImageFont

import doc2md
from doc2md import ConvertOptions, Execution, models
from doc2md.engine import PageCheckpointStore, preprocess, route, slots, triage
from doc2md.engine.store import window_checkpoint_key
from doc2md.lab import compare as lab_compare
from doc2md.lab import synthetic

ROOT = Path(__file__).resolve().parent.parent
NO_NETWORK = (["sandbox-exec", "-p", "(version 1)(allow default)(deny network*)"]
              if sys.platform == "darwin" and shutil.which("sandbox-exec") else [])


def _require_docling_models(monkeypatch):
    host = models.platform_models_dir()
    if not models.models_ready(host):
        pytest.skip("Docling models not installed; run 'doc2md models download'")
    monkeypatch.setenv("DOC2MD_MODELS_DIR", str(host))
    return host


def _render_text_image(lines, *, width=1000, height=1400, font_size=32, bg=255, fg=15,
                       skew_deg=0.0, rotate_ccw=0, noise_ratio=0.0):
    img = Image.new("L", (width, height), bg)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=font_size)
    y = 120
    for line in lines:
        draw.text((90, y), line, fill=fg, font=font)
        y += int(font_size * 1.9)
    if noise_ratio > 0:
        rng = np.random.default_rng(11)
        arr = np.asarray(img, dtype=np.uint8).copy()
        arr[rng.random(arr.shape) < noise_ratio] = max(20, bg - 90)
        img = Image.fromarray(arr, mode="L")
    if abs(skew_deg) > 0.1:
        img = img.rotate(skew_deg, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=bg)
    if rotate_ccw:
        img = img.rotate(rotate_ccw, expand=True, fillcolor=bg)
    return img.convert("RGB")


# --- 1. Per-page triage -------------------------------------------------------

def test_triage_classes_on_synthetic_pages(tmp_path):
    pdf_path = tmp_path / "triage.pdf"
    with pymupdf.open() as doc:
        # Page 1: digital_clean
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((72, 100), "Ordinary single-column legal memorandum paragraph.\n" * 4, fontsize=11)

        # Page 2: digital_complex (ruled table)
        p2 = doc.new_page(width=612, height=792)
        for r in range(4):
            p2.draw_line((72, 100 + r * 24), (500, 100 + r * 24))
        for c in range(4):
            p2.draw_line((72 + c * 140, 100), (72 + c * 140, 172))
        p2.insert_text((80, 116), "Date       Provider       Amount", fontsize=10)
        p2.insert_text((80, 140), "2026-01-01 Clinic Alpha   100.00", fontsize=10)
        p2.insert_text((80, 164), "2026-01-02 Clinic Beta    250.00", fontsize=10)

        # Page 3: multi-column only -> stays digital_clean (Tier 0 pymupdf4llm preserves reading order)
        p3 = doc.new_page(width=612, height=792)
        for i in range(6):
            p3.insert_text((50, 100 + i * 18), f"Left column body line number {i} prose.", fontsize=10)
            p3.insert_text((340, 100 + i * 18), f"Right column body line number {i} prose.", fontsize=10)

        # Page 4: digital_complex (borderless 3-column table)
        p4t = doc.new_page(width=612, height=792)
        for i in range(5):
            p4t.insert_text((60, 100 + i * 18), f"Item{i}", fontsize=10)
            p4t.insert_text((240, 100 + i * 18), f"Code{i}", fontsize=10)
            p4t.insert_text((420, 100 + i * 18), f"Amount{i}", fontsize=10)

        # Page 5: scan_standard (crisp black-on-white scan)
        p4 = doc.new_page(width=612, height=792)
        buf = io.BytesIO()
        _render_text_image(["SCANNED EXHIBIT ONE", "Clear typed record page."]).save(buf, format="PNG")
        p4.insert_image(p4.rect, stream=buf.getvalue())

        # Page 6: scan_hard (skewed scan)
        p5 = doc.new_page(width=612, height=792)
        buf = io.BytesIO()
        _render_text_image(["SKEWED FAX PAGE", "Line two of skewed text", "Line three here",
                            "Line four tilted text"], skew_deg=6.0).save(buf, format="PNG")
        p5.insert_image(p5.rect, stream=buf.getvalue())

        # Page 7: scan_hard (low contrast faint fax)
        p6 = doc.new_page(width=612, height=792)
        buf = io.BytesIO()
        _render_text_image(["FAINT FAX HEADER", "Low contrast text line"], bg=240, fg=190).save(buf, format="PNG")
        p6.insert_image(p6.rect, stream=buf.getvalue())

        # Page 8: blank
        doc.new_page(width=612, height=792)
        doc.save(pdf_path)

    report = doc2md.inspect(pdf_path)
    classes = [p.triage for p in report.pages]
    assert classes == [
        triage.DIGITAL_CLEAN,
        triage.DIGITAL_COMPLEX,
        triage.DIGITAL_CLEAN,
        triage.DIGITAL_COMPLEX,
        triage.SCAN_STANDARD,
        triage.SCAN_HARD,
        triage.SCAN_HARD,
        triage.BLANK,
    ]
    d = report.to_dict()
    assert d["triage_counts"] == {
        "digital_clean": 2, "digital_complex": 2, "scan_standard": 1, "scan_hard": 2, "blank": 1,
    }


def test_triage_detects_mixed_page_orientation(tmp_path):
    pdf_path = tmp_path / "orient.pdf"
    with pymupdf.open() as doc:
        for i in range(4):
            w, h = (792, 612) if i == 2 else (612, 792)
            page = doc.new_page(width=w, height=h)
            page.insert_text((72, 100), f"Page {i + 1} body text for orientation test.", fontsize=11)
        doc.save(pdf_path)
    report = doc2md.inspect(pdf_path)
    assert any("Mixed page orientation" in w and "3" in w for w in report.warnings)
    assert triage.detect_mixed_orientations({1: (612, 792), 2: (612, 792), 3: (792, 612)}) == {3}


def test_triage_surfaced_in_cli_json_and_mcp(tmp_path, monkeypatch):
    from doc2md.mcp_documents import examine
    from doc2md.security import EgressPolicy, Limits, PathPolicy

    src = synthetic.build(synthetic.BY_NAME["mixed_pdf"], tmp_path)
    # CLI inspect --json
    out = subprocess.run(
        [sys.executable, "-m", "doc2md", "inspect", str(src), "--json"],
        capture_output=True, text=True, check=True,
    ).stdout
    data = json.loads(out)
    assert [p["triage"] for p in data["pages"]] == ["digital_clean", "scan_standard", "digital_clean"]
    assert data["triage_counts"]["digital_clean"] == 2
    assert data["triage_counts"]["scan_standard"] == 1

    # CLI convert --json
    out_conv = subprocess.run(
        [sys.executable, "-m", "doc2md", "convert", str(src), "--json", "--no-checkpoint"],
        capture_output=True, text=True, check=True,
        env=dict(os.environ, DOC2MD_DATA_DIR=str(tmp_path / "data")),
    ).stdout
    conv_data = json.loads(out_conv)
    assert [p["triage"] for p in conv_data["pages"]] == ["digital_clean", "scan_standard", "digital_clean"]
    assert conv_data["triage_counts"]["scan_standard"] == 1

    # MCP inspect_document
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(tmp_path))
    private = tmp_path / ".mcp-private"
    private.mkdir(mode=0o700)
    policy = PathPolicy(private, Limits())
    egress = EgressPolicy(private)
    mcp_res = examine(policy, egress, "inspect_document", {"path": str(src)})
    assert mcp_res["triage_counts"]["digital_clean"] == 2
    assert mcp_res["triage_counts"]["scan_standard"] == 1
    assert mcp_res["page_classes"] == [
        {"page": 1, "triage": "digital_clean"},
        {"page": 2, "triage": "scan_standard"},
        {"page": 3, "triage": "digital_clean"},
    ]


# --- 2. Preprocessing ---------------------------------------------------------

def test_preprocess_upscales_small_page_to_1600px():
    small = _render_text_image(["RECEIPT", "Total: $42.00"], width=400, height=600, font_size=24)
    dpi_small = preprocess.choose_render_dpi(288.0, 432.0, triage.SCAN_STANDARD)
    assert dpi_small >= 400  # 4 inch short side needs 400 DPI to reach 1600 px
    dpi_letter_std = preprocess.choose_render_dpi(612.0, 792.0, triage.SCAN_STANDARD)
    dpi_letter_hard = preprocess.choose_render_dpi(612.0, 792.0, triage.SCAN_HARD)
    assert dpi_letter_std == 200 and dpi_letter_hard == 300

    out, upscaled = preprocess.upscale_if_small(small)
    assert upscaled is True
    assert min(out.size) >= 1600


def test_preprocess_auto_rotates_90_and_deskews():
    # 90° rotated scan
    rot_img = _render_text_image(lab_compare.ROTATED_LINES, rotate_ccw=90)
    deg = preprocess.detect_orientation(rot_img)
    assert deg in (90, 270)
    fixed = preprocess.rotate_clockwise(rot_img, deg)
    # Upright image should now be portrait (height > width)
    assert fixed.height > fixed.width

    # Skewed scan (~6 degrees)
    skewed = _render_text_image(lab_compare.SKEWED_LINES, skew_deg=6.0)
    angle = preprocess.detect_skew_angle(np.asarray(skewed.convert("L"), dtype=np.uint8))
    assert 3.0 <= abs(angle) <= 9.0
    leveled = preprocess.deskew_image(skewed, angle)
    residual = preprocess.detect_skew_angle(np.asarray(leveled.convert("L"), dtype=np.uint8))
    assert abs(residual) < 1.5


def test_preprocess_enhances_faint_fax_but_skips_clean_scan():
    faint = _render_text_image(lab_compare.FAX_LINES, bg=240, fg=190, noise_ratio=0.004)
    enhanced_img, did_enhance = preprocess.enhance_fax_contrast(faint)
    assert did_enhance is True
    # Contrast improved: ink pixels are substantially darker than before
    assert int(np.asarray(enhanced_img.convert("L")).min()) < 100

    clean = _render_text_image(lab_compare.SCAN_STD_LINES, bg=255, fg=10)
    _, did_enhance_clean = preprocess.enhance_fax_contrast(clean)
    assert did_enhance_clean is False


def test_clean_digital_pages_skip_preprocessing_entirely(tmp_path, monkeypatch):
    def fail_if_called(*args, **kwargs):
        raise AssertionError("Preprocessing must not run on digital_clean pages")

    monkeypatch.setattr(preprocess, "preprocess_pdf_page", fail_if_called)
    monkeypatch.setattr(preprocess, "preprocess_image", fail_if_called)
    src = synthetic.build(synthetic.BY_NAME["text_pdf"], tmp_path)
    res = doc2md.convert(src, execution=Execution(workers=1))
    assert res.method == "pymupdf4llm"
    assert all(p.triage == triage.DIGITAL_CLEAN for p in res.pages)
    res.release()


# --- 3. Routing & worker budget ----------------------------------------------

def test_router_tier_assignments_and_3c_hook():
    r = route.Router(ConvertOptions(), has_fast_path=True)
    assert r.route_page(triage.DIGITAL_CLEAN) == (route.TIER0, route.FAST)
    assert r.route_page(triage.DIGITAL_COMPLEX) == (route.TIER1, route.DOCLING)
    assert r.route_page(triage.SCAN_STANDARD) == (route.TIER1, route.DOCLING)
    assert r.route_page(triage.SCAN_HARD) == r.hard_page_route() == (route.TIER1, route.DOCLING)

    legacy = route.Router(ConvertOptions(ocr_engine="tesseract"), has_fast_path=True)
    assert legacy.route_page(triage.SCAN_STANDARD) == (route.LEGACY, route.PER_PAGE)

    # Plan consecutive windows cleanly without mixing engines
    plan = route.plan_windows(
        [1, 2, 3, 4, 5],
        {1: ("tier0", "pymupdf4llm"), 2: ("tier0", "pymupdf4llm"),
         3: ("tier1", "docling"), 4: ("tier0", "pymupdf4llm"), 5: ("tier0", "pymupdf4llm")},
        window_pages=32,
    )
    assert plan == [(1, 2, "tier0", "pymupdf4llm"), (3, 3, "tier1", "docling"), (4, 5, "tier0", "pymupdf4llm")]


def test_docling_worker_budget_formula(monkeypatch):
    import psutil

    monkeypatch.delenv("DOC2MD_PAGE_WORKERS", raising=False)
    monkeypatch.delenv("DOC2MD_MEMORY_GB", raising=False)
    monkeypatch.setattr(slots.os, "cpu_count", lambda: 10)
    # Without Docling: 16->4, 24->6, 64->8; With Docling: 8->1, 16->2, 24->3, 32->4, 64->4
    for gb, expected_docling in ((8, 1), (16, 2), (24, 3), (32, 4), (64, 4)):
        monkeypatch.setattr(psutil, "virtual_memory", lambda g=gb: types.SimpleNamespace(total=g << 30))
        assert slots.default_workers(docling=True) == expected_docling, gb
        assert slots.default_workers(docling=True) <= slots.default_workers(docling=False)


# --- 4. Fallback when models are missing & checkpoint resume -----------------

def test_fallback_when_models_missing_warns_and_sets_retry_for_resume(tmp_path, monkeypatch):
    host_models = _require_docling_models(monkeypatch)
    src = synthetic.build(synthetic.BY_NAME["mixed_pdf"], tmp_path / "in")
    store = PageCheckpointStore(tmp_path / "pages")

    # Run 1: point DOC2MD_MODELS_DIR at an empty folder (models missing)
    empty_models = tmp_path / "empty-models"
    empty_models.mkdir()
    monkeypatch.setenv("DOC2MD_MODELS_DIR", str(empty_models))

    execution = Execution(workers=1, window_pages=32, page_store=store, resume=True)
    res1 = doc2md.convert(src, execution=execution)
    assert res1.status == "ok"
    assert any("doc2md models download" in w for w in res1.warnings)
    # Page 1 and 3 stayed on pymupdf4llm (no fallback); page 2 fell back!
    assert res1.pages[0].engine == "pymupdf4llm" and not res1.pages[0].fallback
    assert res1.pages[1].engine == "pymupdf" and res1.pages[1].fallback is True
    assert res1.pages[2].engine == "pymupdf4llm" and not res1.pages[2].fallback
    res1.body.keep()

    # Verify saved window 2 carries fallback + retry flags
    (key,) = store.keys()
    w2 = json.loads((tmp_path / "pages" / key / "w000002-000002.json").read_text())
    assert w2["pages"][0]["fb"] is True and w2["pages"][0]["r"] is True
    assert "window_key" in w2 and "model_revision" in w2

    # Run 2: install/restore models -> resume must reuse pages 1 & 3 and reconvert page 2 with Docling!
    monkeypatch.setenv("DOC2MD_MODELS_DIR", str(host_models))
    events = []
    res2 = doc2md.convert(src, execution=execution, progress=events.append)
    assert any("Resumed: 2 pages from checkpoints" in e.message for e in events)
    assert res2.method == "pymupdf4llm+docling"
    assert res2.pages[1].engine == "docling" and not res2.pages[1].fallback
    assert not any("models are not installed" in w for w in res2.warnings)
    assert "SCANNED EXHIBIT" in res2.markdown
    res2.release()


def test_checkpoint_window_key_invalidates_on_model_revision_or_route_change():
    k1 = window_checkpoint_key("tier1", "docling", "docling", "layout:aaa+tableformer:bbb")
    k2 = window_checkpoint_key("tier1", "docling", "docling", "layout:ccc+tableformer:bbb")
    k3 = window_checkpoint_key("tier0", "pymupdf4llm", "pymupdf4llm", "")
    k4 = window_checkpoint_key("tier1_fallback", "docling", "pymupdf", "")
    assert len({k1, k2, k3, k4}) == 4


def test_per_page_docling_error_falls_back_cleanly(tmp_path, monkeypatch):
    _require_docling_models(monkeypatch)
    from doc2md.engine.docling_engine import DoclingEngine

    def boom(self, *args, **kwargs):
        raise RuntimeError("simulated docling failure")

    monkeypatch.setattr(DoclingEngine, "_run_scanned_batch", boom)
    src = synthetic.build(synthetic.BY_NAME["scan_pdf"], tmp_path / "in")
    res = doc2md.convert(src, execution=Execution(workers=1))
    assert res.status == "ok"
    assert res.pages[0].fallback is True
    assert res.pages[0].engine == "pymupdf"
    assert any("Docling failed (RuntimeError); fell back to local OCR" in w for w in res.warnings)
    assert "SCANNED" in res.markdown
    res.release()


# --- 5. Model provisioning (status & offline --from) --------------------------

def test_models_offline_from_folder_and_checksum_verification(tmp_path, monkeypatch):
    # Create a tiny synthetic model spec to test offline copy + SHA-256 verification without copying 384 MB
    payload = b'{"test": "docling-model-weights"}'
    digest = hashlib.sha256(payload).hexdigest()
    fake_spec = (
        models.ModelSpec(
            name="tiny",
            repo_id="docling-project/tiny-test",
            folder="docling-project--tiny-test",
            revision="a" * 40,
            license="MIT",
            files=(models.ModelFile(path="weights.bin", size=len(payload), sha256=digest),),
        ),
    )
    monkeypatch.setattr(models, "DOCLING_MODELS", fake_spec)

    offline_bundle = tmp_path / "usb-bundle"
    (offline_bundle / "docling-project--tiny-test").mkdir(parents=True)
    (offline_bundle / "docling-project--tiny-test" / "weights.bin").write_bytes(payload)

    dest = tmp_path / "installed-models"
    assert models.models_ready(dest) is False
    status = models.download_models(dest, from_folder=offline_bundle)
    assert status["ready"] is True
    assert models.models_ready(dest) is True
    assert models.models_status(dest, verify=True)["ready"] is True

    # Corrupt file in bundle must be rejected by SHA-256 check and leave dest untouched
    bad_bundle = tmp_path / "bad-bundle"
    (bad_bundle / "docling-project--tiny-test").mkdir(parents=True)
    (bad_bundle / "docling-project--tiny-test" / "weights.bin").write_bytes(b"X" * len(payload))
    bad_dest = tmp_path / "bad-dest"
    with pytest.raises(ValueError, match="SHA-256 verification failed"):
        models.download_models(bad_dest, from_folder=bad_bundle)
    assert models.models_ready(bad_dest) is False


# --- 6. Image inputs (multi-page TIFF, JPG, PNG) -----------------------------

@pytest.mark.parametrize("ext,fmt", [(".png", "PNG"), (".jpg", "JPEG")])
def test_single_image_inputs_with_docling(tmp_path, monkeypatch, ext, fmt):
    _require_docling_models(monkeypatch)
    img_path = tmp_path / f"exhibit{ext}"
    _render_text_image(["EXHIBIT ALPHA", "Contract dated April 2026."]).save(img_path, format=fmt)

    report = doc2md.inspect(img_path)
    assert report.supported and report.source.page_count == 1
    assert report.pages[0].triage == triage.SCAN_STANDARD

    res = doc2md.convert(img_path, execution=Execution(workers=1))
    assert res.status == "ok" and res.method == "docling"
    assert "EXHIBIT ALPHA" in res.markdown
    assert "[[PAGE_START: 1]]" in res.markdown
    res.release()


def test_multipage_tiff_input_and_page_range(tmp_path, monkeypatch):
    _require_docling_models(monkeypatch)
    tiff_path = tmp_path / "records.tiff"
    lab_compare.build_multipage_tiff(tiff_path)

    report = doc2md.inspect(tiff_path)
    assert report.supported and report.source.page_count == 2
    assert len(report.pages) == 2

    res = doc2md.convert(tiff_path, execution=Execution(workers=1))
    assert res.status == "ok" and res.method == "docling"
    assert "EXHIBIT ONE" in res.markdown and "EXHIBIT TWO" in res.markdown
    assert "[[PAGE_START: 1]]" in res.markdown and "[[PAGE_START: 2]]" in res.markdown
    res.release()

    # page_range selects only page 2
    res2 = doc2md.convert(tiff_path, ConvertOptions(page_range=(2, 2)), execution=Execution(workers=1))
    assert [p.status for p in res2.pages] == ["skipped", "ok"]
    assert "EXHIBIT TWO" in res2.markdown and "EXHIBIT ONE" not in res2.markdown
    res2.release()


def test_docling_preserves_headers_footers_and_bates_across_scan_table_and_tiff(tmp_path, monkeypatch):
    """B1 regression: BODY + FURNITURE layers preserve hospital headers, footers, and Bates labels."""
    from doc2md.engine.pdf_engines import find_bates

    _require_docling_models(monkeypatch)
    for name, bates_label in (
        ("scan_bates_pdf", "LMDS-001231"),
        ("table_bates_pdf", "LMDS-002341"),
        ("tiff_bates", "LMDS-003451"),
    ):
        src = synthetic.build(synthetic.BY_NAME[name], tmp_path / name)
        res = doc2md.convert(src, execution=Execution(workers=1))
        try:
            assert res.status == "ok" and res.method == "docling", name
            md = res.markdown
            assert "MERCY GENERAL HOSPITAL" in md, name
            assert "Jordan Placeholder" in md, name
            assert "01/01/1970" in md, name
            assert "SYN-001042" in md, name
            assert "Page 1 of 1" in md, name
            assert bates_label in md, name
            assert find_bates(md) == bates_label, name
            assert res.pages[0].bates == [bates_label]
            assert res.pages[0].source_chars > 100 and res.pages[0].lost_chars == 0
        finally:
            res.release()


def test_digital_multi_column_stays_on_tier0_and_preserves_reading_order(tmp_path):
    """B2 regression: multi-column-only digital pages stay on Tier 0 pymupdf4llm (order 1.00)."""
    from doc2md.lab import score as scoring

    src = synthetic.build(synthetic.BY_NAME["multi_col_pdf"], tmp_path)
    res = doc2md.convert(src, execution=Execution(workers=1))
    try:
        assert res.method == "pymupdf4llm"
        assert res.pages[0].triage == triage.DIGITAL_CLEAN
        assert res.pages[0].engine == "pymupdf4llm"
        sc = scoring.score(res.markdown, synthetic.MULTI_COL_REFERENCE)
        assert sc["recall"] == 1.0 and sc["order"] == 1.0 and sc["dup"] == 0.0
        # Left column completes before right column starts
        assert res.markdown.index("neurologic deficit") < res.markdown.index("DISCHARGE PLAN")
    finally:
        res.release()


def test_scanned_two_column_consult_reading_order_and_title(tmp_path, monkeypatch):
    """B2 regression: scanned two-column consult keeps centered title before left column before right column."""
    from doc2md.lab import score as scoring

    _require_docling_models(monkeypatch)
    src = tmp_path / "scan_consult.pdf"
    lab_compare.build_scan_twocol_consult_pdf(src)
    res = doc2md.convert(src, execution=Execution(workers=1))
    try:
        assert res.method == "docling"
        assert res.pages[0].triage in (triage.SCAN_STANDARD, triage.SCAN_HARD)
        md = res.markdown
        sc = scoring.score(md, lab_compare.SCAN_CONSULT_REF)
        assert sc["recall"] >= 0.95 and sc["order"] >= 0.95 and sc["dup"] <= 0.02, sc
        # Title must appear before left column, and left column before right column, plus header & Bates
        assert "MERCY GENERAL HOSPITAL" in md and "LMDS-004567" in md
        pos_title = md.index("NEUROLOGY CONSULTATION REPORT")
        pos_left = md.index("HISTORY OF PRESENT ILLNESS")
        pos_right = md.index("IMPRESSION AND PLAN")
        assert pos_title < pos_left < pos_right
    finally:
        res.release()


def _split_pages_markdown(md: str) -> dict[int, str]:
    """Return ``{page_no: page_body}`` keyed by ``[[PAGE_START: n]]`` markers."""
    import re
    matches = list(re.finditer(r"(?m)^\[\[PAGE_START: (\d+)\]\]\n\n", md))
    out = {}
    for idx, m in enumerate(matches):
        num = int(m.group(1))
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(md)
        body = md[start:end]
        if idx + 1 < len(matches) and body.endswith("\n\n---\n\n"):
            body = body[:-len("\n\n---\n\n")]
        out[num] = body
    return out


def test_clean_digital_pages_byte_identical_to_main_with_interleaved_tables(tmp_path, monkeypatch):
    """B3 regression: 126-page digital PDF (122 clean + 4 table pages with larger title font).

    All 122 digital_clean pages must be byte-identical to main's whole-document pymupdf4llm
    output across workers=1, default workers, and multiple window sizes.
    """
    _require_docling_models(monkeypatch)
    pdf_path = tmp_path / "text126_with_tables.pdf"
    table_pages = {5, 37, 81, 120}
    with pymupdf.open() as doc:
        for num in range(1, 127):
            page = doc.new_page(width=612, height=792)
            if num in table_pages:
                # Larger title font (24 pt) on the table pages shifts heading ranking if omitted!
                page.insert_text((72, 68), f"Quarterly Billing Schedule {num}", fontsize=24, fontname="hebo")
                left, top, col, row = 72, 108, 150, 24
                for r in range(len(synthetic.TABLE_ROWS) + 1):
                    page.draw_line((left, top + r * row), (left + 3 * col, top + r * row))
                for c in range(4):
                    page.draw_line((left + c * col, top), (left + c * col, top + len(synthetic.TABLE_ROWS) * row))
                for r, cells in enumerate(synthetic.TABLE_ROWS):
                    for c, val in enumerate(cells):
                        page.insert_text((left + c * col + 6, top + r * row + 16), val, fontsize=10)
            else:
                y = 72
                if num % 10 == 1:
                    page.insert_text((72, y), f"Encounter {num // 10 + 1}: Outpatient Clinic", fontsize=18)
                    y += 32
                page.insert_text((72, y), "Progress Note", fontsize=14)
                y += 24
                for row_i in range(10):
                    page.insert_text(
                        (72, y),
                        f"Patient Jordan Placeholder visit line {num}.{row_i} steady recovery.",
                        fontsize=10,
                    )
                    y += 16
                page.insert_text((430, 760), f"SYN{num:07d}", fontsize=9)
        doc.save(pdf_path)

    # Main's exact output: all 126 pages through pymupdf4llm (ocr_engine="tesseract" + fast_path=True).
    main_res = doc2md.convert(
        pdf_path,
        ConvertOptions(fast_path=True, ocr_engine="tesseract"),
        execution=Execution(workers=1, window_pages=32),
    )
    try:
        assert main_res.method == "pymupdf4llm"
        main_pages = _split_pages_markdown(main_res.markdown)
        assert len(main_pages) == 126
        # Verify the 24pt table titles indeed pushed Progress Note to ### (level 3)
        assert "### Progress Note" in main_pages[1]
    finally:
        main_res.release()

    clean_nums = [n for n in range(1, 127) if n not in table_pages]
    assert len(clean_nums) == 122

    for workers, window in ((1, 32), (1, 7), (None, 16)):
        res = doc2md.convert(pdf_path, execution=Execution(workers=workers, window_pages=window))
        try:
            assert res.method == "pymupdf4llm+docling"
            for n in table_pages:
                assert res.pages[n - 1].triage == triage.DIGITAL_COMPLEX
                assert res.pages[n - 1].engine == "docling"
            got_pages = _split_pages_markdown(res.markdown)
            diffs = [n for n in clean_nums if got_pages[n].encode("utf-8") != main_pages[n].encode("utf-8")]
            assert diffs == [], f"Clean pages differed for workers={workers}, window={window}: {diffs[:5]}"
        finally:
            res.release()


def test_b4_docling_cpu_device_slot_budget_and_max_workers_cap(tmp_path, monkeypatch):
    """B4 regression: CPU accelerator, DOC2MD_MEMORY_GB formula, max_workers cap, and Docling slot pool."""
    from docling.datamodel.accelerator_options import AcceleratorDevice
    from doc2md.engine import docling_engine

    monkeypatch.delenv("DOC2MD_PAGE_WORKERS", raising=False)
    monkeypatch.setattr(slots.os, "cpu_count", lambda: 10)
    for gb, expected in (("8", 1), ("16", 2), ("24", 3), ("32", 4), ("64", 4)):
        monkeypatch.setenv("DOC2MD_MEMORY_GB", gb)
        assert slots.default_workers(docling=True) == expected, gb

    # On 16 GB, MCP/web pass max_workers=4 (cap); Docling must still be capped at 2.
    monkeypatch.setenv("DOC2MD_MEMORY_GB", "16")
    ex = Execution(max_workers=4)
    assert ex.worker_count(10, docling=False) == 4
    assert ex.worker_count(10, docling=True) == 2
    assert Execution(max_workers=1).worker_count(10, docling=True) == 1

    # Dedicated Docling slot pool caps machine-wide Docling workers at 2 while generic has 4.
    pool = slots.SlotPool(
        tmp_path / "page-slots", 4,
        docling_folder=tmp_path / "docling-slots", docling_count=2,
    )
    held_docling = pool.reserve(4, docling=True)
    try:
        assert len(held_docling) == 2
        # A second Docling job cannot acquire a 3rd Docling slot.
        assert pool.reserve(2, cancelled=lambda: True, docling=True) == []
        # Generic non-Docling jobs can still take the remaining 2 generic slots.
        held_generic = pool.reserve(4, docling=False)
        try:
            assert len(held_generic) == 2
        finally:
            for s in held_generic:
                slots.SlotPool.release(s)
    finally:
        for s in held_docling:
            slots.SlotPool.release(s)

    # Docling converter must always configure AcceleratorDevice.CPU.
    captured = {}

    class FakeConverter:
        def __init__(self, *, allowed_formats, format_options):
            captured["options"] = next(iter(format_options.values())).pipeline_options

    import docling.document_converter as dc_mod
    docling_engine.clear_converter_cache()
    monkeypatch.setattr(dc_mod, "DocumentConverter", FakeConverter)
    try:
        docling_engine._get_converter(
            tmp_path / "models", "tesseract", force_full_page_ocr=True, do_ocr=True, do_tables=True,
        )
        assert captured["options"].accelerator_options.device == AcceleratorDevice.CPU
    finally:
        docling_engine.clear_converter_cache()


def test_b4_multipage_tiff_uses_page_window_engine_checkpoints_and_mcp_page_limit(tmp_path, monkeypatch):
    """B4 regression: TIFFs run through page-window workers/checkpoints/resume and honor MCP max_pages."""
    from doc2md.engine import image_engine
    from doc2md.mcp_documents import convert_one, examine
    from doc2md.security import EgressPolicy, LimitExceeded, Limits, PathPolicy

    assert not hasattr(image_engine, "_load_frames")

    tiff_path = tmp_path / "sixpage.tiff"
    frames = [
        _render_text_image([f"TIFF RECORD PAGE {i}", f"Synthetic note for frame {i}."],
                           width=900, height=600, font_size=28)
        for i in range(1, 7)
    ]
    frames[0].save(tiff_path, format="TIFF", save_all=True, append_images=frames[1:])
    assert image_engine.image_frame_count(tiff_path) == 6

    # MCP must reject a 6-page TIFF when max_pages=3 on both inspect_document and convert_one.
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(tmp_path))
    private = tmp_path / ".mcp-private"
    private.mkdir(mode=0o700)
    policy = PathPolicy(private, Limits(max_pages=3))
    egress = EgressPolicy(private)
    with pytest.raises(LimitExceeded):
        examine(policy, egress, "inspect_document", {"path": str(tiff_path)})

    from doc2md.jobs import Checkpoint, JobStore
    job_store = JobStore(tmp_path / "mcp-data")
    job_id = job_store.create({"mode": "local_ocr", "items": [{"source": str(tiff_path)}]})
    with pytest.raises(LimitExceeded):
        convert_one(
            policy, egress, {"mode": "local_ocr", "items": [{"source": str(tiff_path)}]},
            {"source": str(tiff_path)}, doc2md.CancelToken(), lambda *a: None,
            Checkpoint(job_store, job_id, 0),
        )

    # Page-window checkpoints + resume on multi-page TIFF (uses 3 windows of 2 pages).
    _require_docling_models(monkeypatch)
    store = PageCheckpointStore(tmp_path / "tiff-checkpoints")
    ex = Execution(workers=2, window_pages=2, page_store=store, resume=True)
    res1 = doc2md.convert(tiff_path, execution=ex)
    try:
        assert res1.status == "ok" and res1.method == "docling"
        assert len(res1.pages) == 6
        # Markdown is streamed from the open run. Snapshot it before keep()
        # closes the run, so a resumed writer cannot change both operands.
        original = res1.markdown
        assert "TIFF RECORD PAGE 1" in original and "TIFF RECORD PAGE 6" in original
    finally:
        res1.body.keep()
    (key,) = store.keys()
    saved_windows = sorted(p.name for p in (tmp_path / "tiff-checkpoints" / key).glob("w*.json"))
    assert saved_windows == ["w000001-000002.json", "w000003-000004.json", "w000005-000006.json"]

    events = []
    res2 = doc2md.convert(tiff_path, execution=ex, progress=events.append)
    try:
        assert any("Resumed: 6 pages from checkpoints" in e.message for e in events)
        assert res2.markdown == original
    finally:
        res2.release()


# --- 8. Follow-up regressions ------------------------------------------------

def test_models_from_refuses_symlinks_and_status_matches_ready_on_symlinked_root(tmp_path, monkeypatch):
    """Follow-ups 1–3: --from refuses symlinks, status==ready on symlinked root, models_dir ignores DOC2MD_DATA_DIR."""
    payload = b'{"test": "docling-model-weights"}'
    digest = hashlib.sha256(payload).hexdigest()
    fake_spec = (
        models.ModelSpec(
            name="tiny",
            repo_id="docling-project/tiny-test",
            folder="docling-project--tiny-test",
            revision="a" * 40,
            license="MIT",
            files=(models.ModelFile(path="weights.bin", size=len(payload), sha256=digest),),
        ),
    )
    monkeypatch.setattr(models, "DOCLING_MODELS", fake_spec)

    # 1. --from refuses a symlinked bundle root
    real_bundle = tmp_path / "real-bundle"
    (real_bundle / "docling-project--tiny-test").mkdir(parents=True)
    (real_bundle / "docling-project--tiny-test" / "weights.bin").write_bytes(payload)
    link_bundle = tmp_path / "link-bundle"
    link_bundle.symlink_to(real_bundle)
    with pytest.raises(ValueError, match="symlink"):
        models.download_models(tmp_path / "dest-1", from_folder=link_bundle)

    # 2. --from refuses a file symlink pointing outside the bundle (even with valid SHA-256)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(payload)
    sym_file_bundle = tmp_path / "sym-file-bundle"
    (sym_file_bundle / "docling-project--tiny-test").mkdir(parents=True)
    (sym_file_bundle / "docling-project--tiny-test" / "weights.bin").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        models.download_models(tmp_path / "dest-2", from_folder=sym_file_bundle)

    # 3. Symlinked models root: download refuses it, and both models_status and models_ready report False
    real_models = tmp_path / "real-models"
    models.download_models(real_models, from_folder=real_bundle)
    assert models.models_ready(real_models) is True
    assert models.models_status(real_models)["ready"] is True

    link_models = tmp_path / "link-models"
    link_models.symlink_to(real_models)
    assert models.models_ready(link_models) is False
    st = models.models_status(link_models)
    assert st["ready"] is False and "symlink" in st.get("error", "")
    with pytest.raises(ValueError, match="symlink"):
        models.download_models(link_models, from_folder=real_bundle)

    # 4. models_dir() is independent of DOC2MD_DATA_DIR
    monkeypatch.delenv("DOC2MD_MODELS_DIR", raising=False)
    monkeypatch.setenv("DOC2MD_DATA_DIR", str(tmp_path / "custom-data"))
    assert models.models_dir() == models.platform_models_dir()


def test_preprocess_upright_sparse_ruled_form_does_not_rotate_when_osd_abstains(monkeypatch):
    """Follow-up 5: upright sparse ruled form stays at 0° when OSD abstains/low confidence."""
    img = Image.new("RGB", (1200, 1600), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Four tall vertical form rules that make vertical projection variance > 2x horizontal
    for x in (120, 420, 740, 1060):
        draw.line([(x, 80), (x, 1520)], fill=(15, 15, 15), width=4)
    font = ImageFont.load_default(size=30)
    draw.text((150, 180), "PATIENT INTAKE FORM", fill=(15, 15, 15), font=font)
    draw.text((150, 240), "Name: Jordan Placeholder   Date: 2026-01-15", fill=(15, 15, 15), font=font)

    monkeypatch.setattr(preprocess, "_osd_rotation", lambda _img: None)
    assert preprocess.detect_orientation(img) == 0

    # Meanwhile a genuinely 90°-rotated page still auto-rotates via Vision on macOS
    if sys.platform == "darwin":
        rot_img = _render_text_image(lab_compare.ROTATED_LINES, rotate_ccw=90)
        assert preprocess.detect_orientation(rot_img) == 90


def test_failed_fast_path_window_falls_back_to_text_layer_not_full_ocr(tmp_path, monkeypatch):
    """Follow-up 9: failed Tier 0 fast-path window falls back to pymupdf text layer, not Docling OCR."""
    from doc2md.engine.docling_engine import DoclingEngine
    from doc2md.engine.model import WindowOutput
    from doc2md.engine.pdf_engines import FastPathEngine

    _require_docling_models(monkeypatch)
    src = synthetic.build(synthetic.BY_NAME["text_pdf"], tmp_path)

    monkeypatch.setattr(FastPathEngine, "run_window", lambda self, *a, **kw: WindowOutput(pages=[], fast_path_ok=False))

    def fail_if_docling(*args, **kwargs):
        raise AssertionError("Docling must not be called as fallback for a failed Tier 0 digital window")

    monkeypatch.setattr(DoclingEngine, "run_window", fail_if_docling)

    res = doc2md.convert(src, execution=Execution(workers=1))
    try:
        assert res.status == "ok"
        assert res.method == "pymupdf"
        assert all(p.engine == "pymupdf" for p in res.pages)
        assert "Jane Placeholder" in res.markdown
        assert "Treatment Plan" in res.markdown
    finally:
        res.release()


def test_scratch_and_torchinductor_folders_removed_after_worker_run(tmp_path, monkeypatch):
    """Follow-up 8: worker scratch folders (including nested torchinductor dirs) are swept after runs."""
    _require_docling_models(monkeypatch)
    store_root = tmp_path / "checkpoints"
    store = PageCheckpointStore(store_root)
    # Also verify remove_scratch removes nested subdirectories (like torchinductor_<user>/) without following links
    scratch_path, lock = store.scratch()
    nested = scratch_path / "torchinductor_test" / "sub"
    nested.mkdir(parents=True)
    (nested / "cache.tmp").write_bytes(b"ok")
    store.remove_scratch(scratch_path, lock)
    assert not scratch_path.exists()

    # End-to-end multi-worker Docling run leaves zero .scratch-* folders behind
    tiff_path = tmp_path / "three_windows.tiff"
    frames = [
        _render_text_image([f"SCRATCH CLEANUP PAGE {i}", "Synthetic text."], width=900, height=600, font_size=28)
        for i in range(1, 7)
    ]
    frames[0].save(tiff_path, format="TIFF", save_all=True, append_images=frames[1:])
    res = doc2md.convert(
        tiff_path,
        execution=Execution(workers=2, window_pages=2, page_store=store),
    )
    res.release()
    leftovers = list(store_root.glob(".scratch-*"))
    assert leftovers == [], f"Leftover scratch folders: {leftovers}"


# --- 7. Network-denied sandbox-exec Docling conversion (including workers) ---

@pytest.mark.skipif(not NO_NETWORK, reason="needs macOS sandbox-exec")
def test_docling_conversion_under_sandbox_exec_zero_network_and_no_telemetry(tmp_path, monkeypatch):
    host_models = _require_docling_models(monkeypatch)
    home = tmp_path / "fresh-home"
    tmp = tmp_path / "fresh-tmp"
    work = tmp_path / "work"
    data = tmp_path / "data"
    for d in (home, tmp, work, data):
        d.mkdir(mode=0o700)

    # Build a multi-page PDF with digital_complex (table) + scan_standard pages across multiple windows
    # so spawned page workers also exercise Docling under network-denied sandbox-exec!
    pdf_path = work / "bundle.pdf"
    with pymupdf.open() as doc:
        # 6 pages: 3 table pages + 3 scanned pages -> with window_pages=2 & workers=2, spawns real workers!
        for i in range(3):
            p = doc.new_page(width=612, height=792)
            p.insert_text((72, 72), f"Billing Sheet {i + 1}", fontsize=16, fontname="hebo")
            left, top, col, row = 72, 100, 150, 24
            for r in range(4):
                p.draw_line((left, top + r * row), (left + 3 * col, top + r * row))
            for c in range(4):
                p.draw_line((left + c * col, top), (left + c * col, top + 3 * row))
            for r, cells in enumerate(synthetic.TABLE_ROWS):
                for c, val in enumerate(cells):
                    p.insert_text((left + c * col + 6, top + r * row + 16), val, fontsize=10)
        for i in range(3):
            p = doc.new_page(width=612, height=792)
            buf = io.BytesIO()
            _render_text_image([f"SCANNED EXHIBIT {i + 1}", "Zero egress verification page."]).save(buf, format="PNG")
            p.insert_image(p.rect, stream=buf.getvalue())
        doc.save(pdf_path)

    out_md = work / "bundle.md"
    env = {
        **{k: os.environ[k] for k in ("SystemRoot", "TEMP", "USERPROFILE", "LOCALAPPDATA", "PYTHONUTF8") if k in os.environ},
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "DOC2MD_DATA_DIR": str(data),
        "DOC2MD_MODELS_DIR": str(host_models),
        "PYTHONPATH": str(ROOT / "src"),
    }
    proc = subprocess.run(
        [
            *NO_NETWORK,
            sys.executable, "-m", "doc2md", "convert", str(pdf_path),
            "-o", str(out_md), "--window-pages", "2", "--workers", "2", "--json",
        ],
        cwd=work, env=env, capture_output=True, text=True, timeout=240,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr[-3000:]}"
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert payload["method"] == "docling"
    assert not any("fell back" in w for w in payload["warnings"])
    text = out_md.read_text(encoding="utf-8")
    assert "Clinic A" in text and "SCANNED EXHIBIT 3" in text

    # Zero telemetry files in fresh HOME or TMPDIR
    telemetry = [
        p for p in (*home.rglob("*"), *tmp.rglob("*"))
        if p.name in (".ses", "deviceid") or ".onnxruntime" in p.parts
    ]
    assert telemetry == [], f"Unexpected telemetry files: {telemetry}"
    assert not (home / "Library" / "Application Support" / "Microsoft").exists()
    assert not (home / ".cache" / "huggingface").exists()


# --- 8. N1, N2, N3, F2 regressions (Opus re-review fixes) ---

def test_n2_and_n3_docling_worker_clipping_and_memory_validation(monkeypatch, caplog):
    import logging
    from doc2md import cli
    from doc2md.engine import slots

    monkeypatch.setattr(slots.os, "cpu_count", lambda: 10)
    slots._CLIP_LOGGED.clear()

    # N3: non-finite or out-of-range DOC2MD_MEMORY_GB never crashes
    for bad in ("inf", "-inf", "nan", "0.25", "999999", "not-a-number"):
        monkeypatch.setenv("DOC2MD_MEMORY_GB", bad)
        assert slots._docling_memory_workers() >= 1
        assert slots.default_workers(docling=True) >= 1

    # N2: DOC2MD_PAGE_WORKERS=4 on 16 GB clips to 2 for Docling, logs once, leaves digital at 4
    monkeypatch.setenv("DOC2MD_MEMORY_GB", "16")
    monkeypatch.setenv("DOC2MD_PAGE_WORKERS", "4")
    slots._CLIP_LOGGED.clear()
    with caplog.at_level(logging.WARNING, logger="doc2md.engine.slots"):
        assert slots.default_workers(docling=False) == 4
        assert slots.default_workers(docling=True) == 2
        assert slots.default_workers(docling=True) == 2  # second call does not duplicate warning
    clip_logs = [r.message for r in caplog.records if "Clipping DOC2MD_PAGE_WORKERS=4" in r.message]
    assert len(clip_logs) == 1

    # N2: CLI --workers 4 clips Docling workers and docling_count to 2 on 16 GB, keeps digital at 4
    monkeypatch.delenv("DOC2MD_PAGE_WORKERS", raising=False)
    slots._CLIP_LOGGED.clear()
    caplog.clear()
    import argparse
    args = argparse.Namespace(window_pages=32, workers=4, no_checkpoint=True, file="scan.pdf", resume=True)
    ex = cli._execution(args)
    assert ex.slots.count == 4
    assert ex.slots.docling_count == 2
    with caplog.at_level(logging.WARNING, logger="doc2md.engine.slots"):
        assert ex.worker_count(10, docling=False) == 4
        assert ex.worker_count(10, docling=True) == 2
        assert ex.worker_count(10, docling=True) == 2
    cli_clip_logs = [r.message for r in caplog.records if "Clipping --workers=4" in r.message]
    assert len(cli_clip_logs) == 1


def test_f2_docling_isolates_in_child_when_min_parallel_windows_is_1(tmp_path):
    """min_parallel_windows=1 runs Docling windows in a child pool even for 1 worker / 1 window."""
    from doc2md.engine.model import WindowContext
    from doc2md.engine.route import DOCLING, FAST
    from doc2md.engine.run import Execution, _Runner
    from doc2md.engine.slots import SlotPool

    pool = SlotPool(tmp_path / "page", 4, docling_folder=tmp_path / "docling", docling_count=1)
    ex = Execution(max_workers=1, min_parallel_windows=1, slots=pool)
    runner = _Runner(ex, None, tasks=1, docling=True)
    called = []
    runner._run_pool = lambda kind, jobs, on_res, on_pg: (called.append("pool"), True)[1]
    runner._run_here = lambda kind, jobs, on_res, on_pg: (called.append("here"), True)[1]

    # Single Docling window with max_workers=1 -> must use _run_pool (child process)
    runner.run("window", [(DOCLING, WindowContext(path="x.pdf"), [1])], lambda j, o: True, lambda n: None)
    assert called == ["pool"]

    # Non-Docling window (or non-window phase) with workers=1 -> still runs in-process
    called.clear()
    runner.run("window", [(FAST, WindowContext(path="x.pdf"), [1])], lambda j, o: True, lambda n: None)
    assert called == ["here"]
    called.clear()
    runner.run("preflight", [(None, WindowContext(path="x.pdf"), [1])], lambda j, o: True, lambda n: None)
    assert called == ["here"]

    # Default min_parallel_windows=3 keeps single-worker CLI in-process
    runner_cli = _Runner(Execution(max_workers=1, slots=pool), None, tasks=1, docling=True)
    called.clear()
    runner_cli._run_pool = lambda kind, jobs, on_res, on_pg: (called.append("pool"), True)[1]
    runner_cli._run_here = lambda kind, jobs, on_res, on_pg: (called.append("here"), True)[1]
    runner_cli.run("window", [(DOCLING, WindowContext(path="x.pdf"), [1])], lambda j, o: True, lambda n: None)
    assert called == ["here"]


def test_n1_cross_process_batch_and_convert_share_docling_slots(tmp_path):
    """N1: batch.run and doc2md.convert() without Execution both enforce the machine-wide docling-slots cap."""
    data_dir = tmp_path / "data"
    probe_dir = tmp_path / "probe"
    active_dir = tmp_path / "active"
    batch_in = tmp_path / "batch_in"
    batch_out = tmp_path / "batch_out"
    single_dir = tmp_path / "single"
    for d in (data_dir, probe_dir, active_dir, batch_in, batch_out, single_dir):
        d.mkdir(mode=0o700)

    # Create 4 scanned PDFs for batch (2 pages each) and 1 scanned PDF for convert (6 pages)
    def make_scan_pdf(dest: Path, n_pages: int):
        with pymupdf.open() as doc:
            for i in range(n_pages):
                p = doc.new_page(width=400, height=300)
                buf = io.BytesIO()
                _render_text_image([f"SYNTHETIC SCAN PAGE {i + 1}"]).save(buf, format="PNG")
                p.insert_image(p.rect, stream=buf.getvalue())
            doc.save(dest)

    for idx in range(4):
        make_scan_pdf(batch_in / f"scan_{idx}.pdf", 2)
    single_pdf = single_dir / "record.pdf"
    make_scan_pdf(single_pdf, 6)

    # sitecustomize patches models_ready=True and DoclingEngine.run_window in every process
    # (parent + spawned page workers) to measure true cross-process concurrent Docling holders.
    # Concurrent appenders can race at EOF on Windows. Give each observed
    # window an exclusive record, separate from its live occupancy marker.
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    (probe_dir / "sitecustomize.py").write_text(f"""
import json, os, threading, time
from pathlib import Path
from doc2md import models
from doc2md.engine import docling_engine
from doc2md.engine.model import PageResult, WindowOutput

ACTIVE = Path({str(active_dir)!r})
EVENTS = Path({str(events_dir)!r})
models.models_ready = lambda *a, **kw: True
models.active_model_revision = lambda *a, **kw: "test-rev"

def fake_run_window(self, ctx, pages, check_cancel, page_done):
    marker = ACTIVE / f"{{os.getpid()}}-{{threading.get_ident()}}-{{time.monotonic_ns()}}"
    marker.write_text("1")
    try:
        peak = len(list(ACTIVE.iterdir()))
        with open(EVENTS / marker.name, "x") as f:
            f.write(json.dumps({{"pid": os.getpid(), "concurrent": peak, "pages": pages}}) + "\\n")
        time.sleep(0.18)
        out = []
        for n in pages:
            page_done(n)
            out.append(PageResult(number=n, status="ok", engine="docling", text=f"Page {{n}} synthetic",
                                  kind="scan", triage="scan_standard", tier="tier1"))
        return WindowOutput(pages=out, warnings=[])
    finally:
        marker.unlink(missing_ok=True)

docling_engine.DoclingEngine.run_window = fake_run_window
""", encoding="utf-8")

    # Test with DOC2MD_MEMORY_GB=16 -> docling_count == 2
    env = {
        **{k: os.environ[k] for k in ("SystemRoot", "TEMP", "USERPROFILE", "LOCALAPPDATA", "PYTHONUTF8") if k in os.environ},
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "DOC2MD_DATA_DIR": str(data_dir),
        "DOC2MD_MEMORY_GB": "16",
        "PYTHONPATH": f"{probe_dir}{os.pathsep}{ROOT / 'src'}",
    }
    p_batch = subprocess.Popen(
        [sys.executable, "-c",
         f"from doc2md import batch; import sys; "
         f"sys.exit(batch.run({str(batch_in)!r}, {str(batch_out)!r}, workers=4))"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    p_conv = subprocess.Popen(
        [sys.executable, "-c",
         f"import doc2md; from doc2md.engine import Execution; "
         f"r = doc2md.convert({str(single_pdf)!r}, execution=Execution(window_pages=2)); "
         f"assert r.status == 'ok' and len(r.pages) == 6; r.release()"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    out_b, err_b = p_batch.communicate(timeout=60)
    out_c, err_c = p_conv.communicate(timeout=60)
    assert p_batch.returncode == 0, f"batch failed: {out_b}\n{err_b}"
    assert p_conv.returncode == 0, f"convert failed: {out_c}\n{err_c}"
    assert len(list(batch_out.glob("*.md"))) == 4

    records = [json.loads(event.read_text()) for event in events_dir.iterdir()]
    assert len(records) >= 7  # 4 batch files + 3 windows in convert
    assert len({r["pid"] for r in records}) >= 2  # distinct OS processes exercised Docling
    assert max(r["concurrent"] for r in records) <= 2, f"Exceeded docling_count=2: {records}"


@pytest.mark.parametrize("workers", [1, 3])
def test_n4_batch_isolates_docling_in_child(tmp_path, monkeypatch, workers):
    """N4: batch never caches Docling in its own long-lived process (min_parallel_windows=1)."""
    from doc2md import batch
    src = tmp_path / "in"
    src.mkdir()
    for name in ("a.pdf", "b.pdf"):
        (src / name).write_bytes(b"%PDF-1.4\n%%EOF\n")
    seen = []

    def fake_convert(source, target, output_format, **kwargs):
        seen.append(kwargs["execution"])
        raise RuntimeError("stop after recording the execution")

    monkeypatch.setattr(batch, "convert_file", fake_convert)
    try:
        batch.run(str(src), str(tmp_path / "out"), workers=workers)
    except RuntimeError:
        pass   # the fake stops the run; only the recorded Execution matters
    assert seen and all(ex is not None and ex.min_parallel_windows == 1 for ex in seen)
    if workers > 1:
        assert all(ex.workers == 1 for ex in seen)
