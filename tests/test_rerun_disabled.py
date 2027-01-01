"""Single-page re-run availability rules (Phase 4b out-of-band page maps)."""
import json

import pytest

import app
from .test_api import finished, submit, web  # noqa: F401
from .test_engine import record_pdf
from .test_web_pages import allow, by_path, settled, stopped


@pytest.fixture(autouse=True)
def _serial_workers(monkeypatch):
    monkeypatch.setenv("DOC2MD_PAGE_WORKERS", "1")


def test_rerun_is_enabled_by_default(web, tmp_path):
    assert app.RERUN_ENABLED is True
    assert web.get("/api/status").json["features"]["rerun_page"] is True

    pdf = record_pdf(tmp_path / "record.pdf", 3)
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    state = settled(web, job_id)
    assert state["status"] == "done"
    stopped(job_id)

    pages_meta = web.get(f"/api/jobs/{job_id}/pages").json
    assert pages_meta["rerun_available"] is True
    assert pages_meta["rerun_unavailable_reason"] is None

    page_meta = web.get(f"/api/jobs/{job_id}/pages?page=2").json
    assert page_meta["rerun_available"] is True
    assert page_meta["rerun_unavailable_reason"] is None

    resp = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={})
    assert resp.status_code == 200


def test_rerun_unavailable_for_older_job_without_page_map(web, tmp_path):
    import os
    import shutil
    import time
    from pathlib import Path

    # Use a real job folder produced by commit 5f9a3b9 (main, before page maps existed).
    fixture = Path(__file__).resolve().parent / "fixtures" / "legacy" / "5f9a3b9_simple"
    job_id = "1" * 32
    job_dir = app.TEMP_DIR / job_id
    shutil.copytree(fixture, job_dir)
    review_pdf = job_dir / app.REVIEW_SOURCE_NAME
    if not review_pdf.exists():
        review_pdf.write_bytes(record_pdf(tmp_path / "legacy_src.pdf", 2).read_bytes())
    now = time.time()
    for f in job_dir.iterdir():
        os.utime(f, (now, now))
    app._JOBS.clear()
    app.restore_jobs()

    before = (job_dir / "output.md").read_bytes()
    meta = web.get(f"/api/jobs/{job_id}/pages").json
    assert meta["rerun_available"] is False
    assert meta["has_source_preview"] is False
    assert "made by an older version; convert again to enable re-run" in (
        meta["rerun_unavailable_reason"] or ""
    ).lower()

    resp = web.post(f"/api/jobs/{job_id}/page/1/rerun", json={})
    assert resp.status_code == 409
    assert "made by an older version; convert again to enable re-run" in resp.json["error"].lower()
    assert (job_dir / "output.md").read_bytes() == before


def test_rerun_unavailable_for_split_volume_job(web, tmp_path):
    allow(web, tmp_path)
    pdf = record_pdf(tmp_path / "volumes.pdf", 4)
    job_id = by_path(web, pdf, split_pages="2").json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    job_dir = app.TEMP_DIR / job_id
    before = (job_dir / "output.md").read_bytes()
    before_zip = (job_dir / "volumes.zip").read_bytes()

    meta = web.get(f"/api/jobs/{job_id}/pages").json
    assert meta["rerun_available"] is False
    assert "split-volume" in (meta["rerun_unavailable_reason"] or "").lower()

    resp = web.post(f"/api/jobs/{job_id}/page/1/rerun", json={})
    assert resp.status_code == 409
    assert "split-volume" in resp.json["error"].lower()
    assert (job_dir / "output.md").read_bytes() == before
    assert (job_dir / "volumes.zip").read_bytes() == before_zip


@pytest.mark.parametrize("fmt", ["docx", "txt"])
def test_rerun_unavailable_for_non_markdown_output_formats(web, tmp_path, fmt):
    pdf = record_pdf(tmp_path / f"out_{fmt}.pdf", 2)
    job_id = submit(web, pdf.name, pdf.read_bytes(), output_format=fmt).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    job_dir = app.TEMP_DIR / job_id
    before = (job_dir / "output.md").read_bytes()

    meta = web.get(f"/api/jobs/{job_id}/pages").json
    assert meta["rerun_available"] is False
    assert fmt.upper() in (meta["rerun_unavailable_reason"] or "")

    resp = web.post(f"/api/jobs/{job_id}/page/1/rerun", json={})
    assert resp.status_code == 409
    assert fmt.upper() in resp.json["error"]
    assert (job_dir / "output.md").read_bytes() == before


def test_rerun_unavailable_for_non_pdf_inputs(web, tmp_path):
    from docx import Document

    # Plain text input
    txt_id = submit(web, "memo.txt", b"Synthetic memo body.").json["job_id"]
    assert finished(web, txt_id)["status"] == "done"
    txt_meta = web.get(f"/api/jobs/{txt_id}/pages").json
    assert txt_meta["rerun_available"] is False
    assert txt_meta["rerun_unavailable_reason"]
    assert web.post(f"/api/jobs/{txt_id}/page/1/rerun", json={}).status_code == 409

    # DOCX input
    docx_path = tmp_path / "brief.docx"
    doc = Document()
    doc.add_paragraph("Synthetic Word brief.")
    doc.save(str(docx_path))
    docx_id = submit(web, "brief.docx", docx_path.read_bytes()).json["job_id"]
    assert finished(web, docx_id)["status"] == "done"
    docx_meta = web.get(f"/api/jobs/{docx_id}/pages").json
    assert docx_meta["rerun_available"] is False
    assert docx_meta["rerun_unavailable_reason"]
    assert web.post(f"/api/jobs/{docx_id}/page/1/rerun", json={}).status_code == 409


def test_rerun_unavailable_for_skipped_pages_in_page_range_job(web, tmp_path):
    allow(web, tmp_path)
    pdf = record_pdf(tmp_path / "range.pdf", 4)
    job_id = by_path(web, pdf, page_start="2", page_end="3").json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    job_dir = app.TEMP_DIR / job_id
    before = (job_dir / "output.md").read_bytes()

    # Job-level re-run is available for converted pages (2 and 3), unavailable for skipped pages (1 and 4).
    meta = web.get(f"/api/jobs/{job_id}/pages").json
    assert meta["rerun_available"] is True

    for skipped in (1, 4):
        p_meta = web.get(f"/api/jobs/{job_id}/pages?page={skipped}").json
        assert p_meta["skipped"] is True
        assert p_meta["rerun_available"] is False
        assert "skipped" in (p_meta["rerun_unavailable_reason"] or "").lower()

        resp = web.post(f"/api/jobs/{job_id}/page/{skipped}/rerun", json={})
        assert resp.status_code == 409
        assert "skipped" in resp.json["error"].lower()
        assert (job_dir / "output.md").read_bytes() == before

    # Page 2 (inside the converted range) is available and succeeds.
    p2_meta = web.get(f"/api/jobs/{job_id}/pages?page=2").json
    assert p2_meta["rerun_available"] is True
    assert web.post(f"/api/jobs/{job_id}/page/2/rerun", json={}).status_code == 200


@pytest.mark.parametrize("tamper", [
    "modify_output",
    "corrupt_page_sha",
    "shift_page_offset",
    "mismatch_file_sha",
    "corrupt_job_json",
    "remove_review_source",
    "symlink_review_source",
])
def test_rerun_unavailable_when_output_or_record_changed_outside_doc2md(web, tmp_path, tamper):
    pdf = record_pdf(tmp_path / f"tamper_{tamper}.pdf", 3)
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    job_dir = app.TEMP_DIR / job_id
    output_path = job_dir / "output.md"
    record_path = job_dir / "job.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))

    if tamper == "modify_output":
        output_path.write_bytes(output_path.read_bytes() + b"\nExternal edit\n")
    elif tamper == "corrupt_page_sha":
        record["page_map"]["pages"][1]["sha256"] = "0" * 64
        record_path.write_text(json.dumps(record), encoding="utf-8")
    elif tamper == "shift_page_offset":
        record["page_map"]["pages"][1]["end"] -= 1
        record_path.write_text(json.dumps(record), encoding="utf-8")
    elif tamper == "mismatch_file_sha":
        record["page_map"]["sha256"] = "f" * 64
        record_path.write_text(json.dumps(record), encoding="utf-8")
    elif tamper == "corrupt_job_json":
        record_path.write_text("{corrupt", encoding="utf-8")
    elif tamper == "remove_review_source":
        (job_dir / app.REVIEW_SOURCE_NAME).unlink()
    elif tamper == "symlink_review_source":
        src = job_dir / app.REVIEW_SOURCE_NAME
        src.unlink()
        src.symlink_to(pdf)

    before_bytes = output_path.read_bytes()

    if tamper != "modify_output":
        # Review view still opens (output.md digest matches), but hides Re-run with plain-English tooltip.
        meta = web.get(f"/api/jobs/{job_id}/pages").json
        assert meta["rerun_available"] is False
        assert meta["rerun_unavailable_reason"]

    resp = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={})
    assert resp.status_code == 409
    assert resp.json.get("error")
    assert output_path.read_bytes() == before_bytes
