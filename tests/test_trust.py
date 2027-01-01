"""Page audits use synthetic data exclusively, including raw OCR stubs."""
import json
import re

import pymupdf
import pytest

import doc2md
from doc2md import ConvertOptions, Execution
from doc2md.engine import trust
from doc2md.engine.model import PageResult, WindowContext, WindowOutput
from doc2md.engine.store import PageCheckpointStore
from doc2md.engine.triage import triage_pdf_page
from doc2md.lab import synthetic
from . import test_api
from .test_api import finished, submit

web = test_api.web


@pytest.mark.parametrize("lost,review", [(0, False), (1, False), (2, True), (7, True)])
def test_loss_threshold_and_markdown(lost, review):
    page = PageResult(1, "ok", "pymupdf4llm", text="## **" + "x" * (100 - lost) + "**\n")
    trust.audit_page(page, "x " * 100, [], WindowContext(""))
    audit = trust.finish_audit(page.audit)
    assert audit["lost_chars"] == lost and audit["lost_ratio"] == lost / 100
    assert audit["needs_review"] is review
    if review:
        assert audit["reasons"] == [f"About {lost}% of this page's text did not make it into the Markdown"]


def test_dropped_line_reaches_cli_and_web(tmp_path, monkeypatch, web, capsys):
    from doc2md import cli
    from doc2md.engine.pdf_engines import FastPathEngine

    path = tmp_path / "loss.pdf"
    synthetic.build_text_pdf(path)
    original = FastPathEngine.run_window

    def drop(*args):
        output = original(*args)
        output.pages[0].text = output.pages[0].text.replace(synthetic.TEXT_P1[-1], "")
        return output

    monkeypatch.setattr(FastPathEngine, "run_window", drop)
    cli.main(["convert", str(path), "--json", "--no-checkpoint"])
    result = json.loads(capsys.readouterr().out)
    expected = len(trust.normalize(synthetic.TEXT_P1[-1]))
    assert result["trust_summary"]["lost_chars"] == expected
    assert result["pages"][0]["needs_review"]
    state = finished(web, submit(web, "loss.pdf", path.read_bytes()).json["job_id"])
    assert state["trust_summary"] == result["trust_summary"]
    assert state["page_details"][0]["lost_chars"] == expected
    assert state["page_details"][0]["needs_review"]


def test_ocr_loss_and_cell_noise_are_independent():
    text = "| Test | Range | Units |\n|---|---|---|\n| Hgb | 23-19zł | g/aL |"
    page = PageResult(1, "ok", "docling", text)
    source = [trust.Line("Test Range Units Hgb 23-19zł g/aL", .2, .8, .5),
              trust.Line("Dose 15 mg", .2, .8, .6)]
    trust.audit_window(WindowContext("", source_kind="image"), WindowOutput([page]), {1: source}, lambda: None)
    audit = trust.finish_audit(page.audit)
    assert page.text == text
    assert audit["lost_chars"] == 8 and audit["needs_review"]
    assert "column 2 (23-19zł)" in audit["reasons"][0]
    assert not trust.noisy_cells("| 12 µg | 37 °C | ≤2.1 | 12–15 | José |\n23-19zł")


@pytest.mark.parametrize("engine", ["auto", "tesseract"])
@pytest.mark.parametrize("recognized", ["Dose 19 mg", ""])
def test_digit_mapping_never_falls_back_to_wrong_text(tmp_path, monkeypatch, recognized, engine):
    from doc2md.readers import DocumentConverter
    path = tmp_path / "digits.pdf"
    synthetic.build_bad_digits_pdf(path)
    with pymupdf.open(path) as pdf:
        assert "Dose 91 mg" in pdf[0].get_text()
        assert "broken_font" in triage_pdf_page(pdf[0]).reasons
    monkeypatch.setattr(DocumentConverter, "ocr_page", lambda self, page: recognized)
    result = doc2md.convert(path, ConvertOptions(ocr_engine=engine))
    assert result.pages[0].needs_review
    assert "untrusted_digits" in result.pages[0].reason_codes
    assert "91 mg" not in result.markdown
    assert (recognized in result.markdown if recognized else result.outcome == "failed")


@pytest.mark.parametrize("numbers,x,removed", [(range(1, 29), 30, 28), (range(1, 29), 95, 0),
                                               ([1, 2, *range(4, 29)], 30, 0)])
def test_only_complete_margin_sequences(tmp_path, numbers, x, removed):
    path = tmp_path / "pleading.pdf"
    synthetic.build_pleading_pdf(path, numbers, x)
    for keep in (False, True):
        result = doc2md.convert(path, ConvertOptions(keep_pleading_numbers=keep))
        assert result.pages[0].pleading_numbers_removed == (0 if keep else removed)
        assert result.pages[0].lost_chars == 0
        assert "28 tablets" in result.markdown and "01/19/2026" in result.markdown
        assert bool(re.search(r"(?m)^1 *$", result.markdown)) == (keep or not removed)
        result.release()


def test_repeated_lines_cross_windows_and_resume(tmp_path):
    path = tmp_path / "stamps.pdf"
    synthetic.build_running_pdf(path)
    execution = Execution(workers=1, window_pages=1, page_store=PageCheckpointStore(tmp_path / "store"))
    original = doc2md.convert(path, execution=execution)
    assert original.markdown.count("Synthetic clinic record") == 4
    original.release()
    options = ConvertOptions(strip_repeated_headers_footers=True)
    result = doc2md.convert(path, options, execution=execution)
    assert all(p.bates == ["LMDS-000123", "ABC 0001234"] for p in result.pages)
    assert all(p.running_lines_removed == 2 and not p.lost_chars for p in result.pages)
    assert result.trust_summary()["last_bates"] == "ABC 0001234"
    assert result.trust_summary()["first_bates"] == "LMDS-000123"
    markdown = result.markdown
    assert "Synthetic clinic record" not in markdown and "Confidential copy" not in markdown
    assert markdown.count("Keep this repeated body line.") == markdown.count("LMDS-000123") == 4
    result.body.keep()
    resumed = doc2md.convert(path, options, execution=execution)
    assert resumed.markdown == markdown and resumed.pages == result.pages
    resumed.release()
    short = doc2md.convert(path, ConvertOptions(page_range=(2, 3), strip_repeated_headers_footers=True))
    assert short.markdown.count("Synthetic clinic record") == 2


def test_repetitions_require_same_band_consecutive_pages_and_protect_custom_stamps():
    assert not trust.repeated_lines({1: {"A": "top"}, 2: {"A": "top"}, 3: {"A": "bottom"}, 5: {"A": "top"}})
    page = PageResult(1, "ok", "docling", "Xyz-12\nMRN123456\nLMDS-000123")
    lines = [trust.Line(row, .2, .5, .04) for row in page.text.splitlines()]
    assert trust.labels(page.text, "Xyz") == ["Xyz-12", "LMDS-000123"]
    assert trust.margin_candidates(page, lines, "Xyz") == {"MRN123456": "top"}


def test_heading_ranking_and_scans(tmp_path):
    from doc2md.engine.store import TemporaryPageStore
    store = TemporaryPageStore()
    run = store.open("a" * 64)
    try:
        pages = [PageResult(1, "ok", "docling", "## Title\n## Subhead"),
                 PageResult(2, "ok", "docling", "## Scan")]
        ctx = WindowContext("", kinds={1: "text", 2: "scan"})
        lines = [trust.Line("Title", .2, .5, .1, 22), trust.Line("Subhead", .2, .5, .2, 12)]
        for p in pages:
            trust.audit_page(p, p.text, lines, ctx)
        run.save_window(1, 2, pages, [], "docling")
        trust.finalize(run, [(1, 2)], {p.number: p.audit for p in pages}, {16}, lambda: None)
        got = run.load_window(run.window_name(1, 2))[3]
        assert got[0].text == "# Title\n### Subhead" and got[1].text == "## Scan"
    finally:
        run.discard()
        store.remove()


def test_estimate_parallel_startup():
    from doc2md.engine.run import estimate_seconds
    assert estimate_seconds(["scan_standard"] * 40, 1) == pytest.approx(29)
    assert estimate_seconds(["scan_standard"] * 40, 1, isolated=True) == pytest.approx(41)
    assert estimate_seconds(["scan_standard"] * 300, 2) == pytest.approx(134, abs=1)
    assert estimate_seconds(["digital_clean"] * 10) < 1
    assert estimate_seconds(["scan_standard"], docling=False) < 2


@pytest.mark.parametrize("missing,bad_gid", [(True, False), (False, False), (False, True)])
def test_cid_mapping(tmp_path, missing, bad_gid):
    path = tmp_path / "cid.pdf"
    synthetic.build_cid_digits_pdf(path, missing_map=missing, bad_gid=bad_gid)
    with pymupdf.open(path) as pdf:
        assert ("broken_font" in triage_pdf_page(pdf[0]).reasons) == (missing or bad_gid)


@pytest.mark.parametrize("glyph", ["\ufffd", "\ue123", "\U000f0001"])
def test_even_one_unmapped_glyph_flags_a_short_run(glyph):
    from doc2md.engine.triage import _has_broken_fonts
    assert _has_broken_fonts("1" + glyph, None, pymupdf)


def test_ocr_furniture_and_dropped_line(tmp_path, monkeypatch):
    from doc2md import models
    from doc2md.engine import docling_engine

    host = models.platform_models_dir()
    if not models.models_ready(host):
        pytest.skip("Local models unavailable")
    monkeypatch.setenv("DOC2MD_MODELS_DIR", str(host))
    path = tmp_path / "repeated.pdf"
    synthetic.build_calibration_pdf(path, 3)
    original = docling_engine._export_page_markdown

    def omit_line(doc, page_no):
        body = original(doc, page_no)
        return body.replace(synthetic.SCAN_BATES_BODY[-1], "") if page_no == 2 else body

    monkeypatch.setattr(docling_engine, "_export_page_markdown", omit_line)
    result = doc2md.convert(path, ConvertOptions(strip_repeated_headers_footers=True))
    assert [p.needs_review for p in result.pages] == [False, True, False]
    assert result.pages[1].lost_chars == len(trust.normalize(synthetic.SCAN_BATES_BODY[-1]))
    assert result.trust_summary()["running_lines_removed"] == 3
    assert result.trust_summary()["last_bates"] == "LMDS-000003"
    assert "MERCY GENERAL" not in result.markdown
    assert result.markdown.count("LMDS-") == 3


def test_web_bates_and_options(tmp_path, web):
    path = tmp_path / "stamps.pdf"
    synthetic.build_running_pdf(path)
    response = submit(web, path.name, path.read_bytes(), strip_repeated_headers_footers="true")
    state = finished(web, response.json["job_id"])
    assert state["trust_summary"]["running_lines_removed"] == 8
    assert state["page_details"][0]["bates"] == ["LMDS-000123", "ABC 0001234"]


def test_get_job_stamps_and_margin_options(tmp_path):
    from .test_mcp_stdio import session

    root = tmp_path / "cases"
    root.mkdir()
    synthetic.build_running_pdf(root / "stamps.pdf")
    synthetic.build_pleading_pdf(root / "pleading.pdf")
    with session(tmp_path) as client:
        result = client.call("convert_document", path="stamps.pdf", strip_repeated_headers_footers=True)
        job = client.call("get_job", job_id=result["job_id"], include_files=True)
        assert job["trust_summary"]["last_bates"] == "ABC 0001234"
        assert job["files"][0]["page_details"][0]["bates"] == ["LMDS-000123", "ABC 0001234"]
        assert "Confidential copy" not in result["markdown"]
        kept = client.call("convert_document", path="pleading.pdf", keep_pleading_numbers=True)
        assert kept["trust_summary"]["pleading_numbers_removed"] == 0
        assert re.search(r"(?m)^28 *$", kept["markdown"])


def test_real_docling_and_fast_headings_share_ranking(tmp_path, monkeypatch):
    from doc2md import models
    host = models.platform_models_dir()
    if not models.models_ready(host):
        pytest.skip("Local models unavailable")
    monkeypatch.setenv("DOC2MD_MODELS_DIR", str(host))
    path = tmp_path / "headings.pdf"
    synthetic.build_ranked_headings_pdf(path)
    result = doc2md.convert(path, execution=Execution(workers=1, window_pages=1))
    assert [p.engine for p in result.pages] == ["docling", "pymupdf4llm"]
    assert "# Billing Summary" in result.markdown.splitlines()
    assert "## **Treatment Plan**" in result.markdown
