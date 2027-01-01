"""PR #15 defensive-review regressions (synthetic documents only).

Untrusted document text must stay inert in every web output, new endpoints must stay
inside their job or the allowlist, and a page re-run must keep output and record consistent.
"""
import io
import json
import os
import threading
import zipfile
from pathlib import Path

import pymupdf
import pytest

import app
from doc2md.engine import slots
from .test_api import finished, submit, web  # noqa: F401
from .test_web_pages import allow, by_path, settled


HOSTILE = (
    "# Intake note\n\n"
    "<script>window.__pwned=1</script>\n\n"
    "<img src=x onerror=\"window.__pwned=2\">\n\n"
    "<img src=\"http://198.51.100.7/beacon.png\">\n\n"
    "[click me](javascript:window.__pwned=3)\n\n"
    "![remote](http://198.51.100.7/pixel.gif)\n\n"
    "<iframe src=\"http://198.51.100.7/\"></iframe>\n\n"
    "<a href=\"file:///etc/passwd\">local</a> <svg onload=\"window.__pwned=4\"></svg>\n\n"
    "| a | b |\n|---|---|\n| <b onmouseover=x>cell</b> | `<script>` |\n"
)
ACTIVE = ("<script", "onerror=", "onload=", "onmouseover=", "<iframe", "<svg", "javascript:",
          "http://198.51.100.7", "file:///")


def hostile_pdf(path: Path, pages=3) -> Path:
    doc = pymupdf.open()
    for n in range(pages):
        page = doc.new_page()
        y = 72
        for line in HOSTILE.splitlines():
            if line:
                page.insert_text((50, y), f"p{n + 1} {line}"[:95], fontsize=8)
                y += 12
    doc.save(str(path))
    doc.close()
    return path


def test_html_export_does_not_carry_active_document_content(web):
    """?format=html is new on the web route. Opened from disk, the file has no CSP."""
    job = submit(web, "hostile.txt", HOSTILE.encode()).json["job_id"]
    assert finished(web, job)["status"] == "done"
    response = web.get(f"/api/download?job_id={job}&format=html")
    if response.status_code == 400:
        return  # Refusing HTML export on the web route is an acceptable fix.
    assert response.status_code == 200
    body = response.data.decode().lower()
    leaked = [marker for marker in ACTIVE if marker in body]
    assert not leaked, f"document-controlled active content in HTML export: {leaked}"


def test_review_json_is_served_as_json_with_csp(web):
    job = submit(web, "hostile.txt", HOSTILE.encode()).json["job_id"]
    assert finished(web, job)["status"] == "done"
    page = web.get(f"/api/jobs/{job}/pages")
    assert page.status_code == 200 and page.mimetype == "application/json"
    csp = page.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and "script-src" not in csp and "'unsafe-inline'" not in csp.split(
        "style-src")[0]
    assert page.headers["X-Content-Type-Options"] == "nosniff"
    # The Markdown comes back verbatim as JSON text; rendering is the client's job (DOM-only).
    assert "<script>window.__pwned=1</script>" in page.json["markdown"]


def test_concurrent_page_reruns_keep_output_and_record_consistent(web, tmp_path, monkeypatch):
    """Two re-runs of one job (e.g. two windows) must not leave a record whose digest
    does not match output.md: that makes the verified output undownloadable."""
    allow(web, tmp_path)
    src = hostile_pdf(tmp_path / "three.pdf")
    job = by_path(web, src).json["job_id"]
    assert settled(web, job)["status"] == "done"
    assert web.get(f"/api/download?job_id={job}").status_code == 200

    import doc2md
    real_convert, both_read = doc2md.convert, threading.Barrier(2, timeout=60)

    def convert(*args, **kwargs):
        try:
            both_read.wait()   # both requests have read and verified the same output.md
        except threading.BrokenBarrierError:
            pass
        return real_convert(*args, **kwargs)
    monkeypatch.setattr(doc2md, "convert", convert)

    real_stage = app._stage_file
    first_staged, release_first = threading.Event(), threading.Event()
    calls = []

    def stage(directory, name, write):
        digest = real_stage(directory, name, write)
        calls.append(name)
        if len(calls) == 1:
            first_staged.set()
            release_first.wait(60)   # the other request commits first
        return digest
    monkeypatch.setattr(app, "_stage_file", stage)

    results = {}

    def rerun(page):
        client = app.app.test_client()
        client.environ_base["HTTP_X_SESSION_TOKEN"] = app.SESSION_TOKEN
        resp = client.post(f"/api/jobs/{job}/page/{page}/rerun", json={"force_ocr": False})
        results[page] = resp
        if resp.status_code == 409:
            both_read.abort()

    threads = [threading.Thread(target=rerun, args=(n,)) for n in (1, 2)]
    for t in threads:
        t.start()
    assert first_staged.wait(60)
    for _ in range(600):
        if len(results) == 1:
            break
        threading.Event().wait(0.1)
    release_first.set()
    for t in threads:
        t.join(60)
    print({k: v.status_code for k, v in results.items()})
    # Either the second re-run is refused while one is in flight, or both commit coherently.
    download = web.get(f"/api/download?job_id={job}")
    assert download.status_code == 200, "verified output lost after concurrent re-runs"


def test_rerun_keeps_prior_output_if_record_cannot_be_saved(web, tmp_path, monkeypatch):
    """output.md is replaced before the job record commits. If the record write fails
    (disk full, quit), a restart must still find a verified output."""
    allow(web, tmp_path)
    src = hostile_pdf(tmp_path / "three.pdf")
    job = by_path(web, src).json["job_id"]
    assert settled(web, job)["status"] == "done"
    before = web.get(f"/api/download?job_id={job}").data

    real_save = app._save_job

    def fail(_state):
        raise OSError("disk full")
    monkeypatch.setattr(app, "_save_job", fail)
    web.post(f"/api/jobs/{job}/page/2/rerun", json={"force_ocr": False})
    monkeypatch.setattr(app, "_save_job", real_save)
    monkeypatch.setattr(app, "_JOBS", {})   # simulate a restart
    app.restore_jobs()
    state = app._JOBS[job]
    assert state["status"] == "done", state.get("error")
    assert web.get(f"/api/download?job_id={job}").data == before


@pytest.mark.parametrize("value", ["inf", "1e400", "nan", "-4", "0", "abc", ""])
def test_memory_override_bad_values_do_not_crash(monkeypatch, value):
    monkeypatch.setenv("DOC2MD_MEMORY_GB", value)
    assert slots.default_workers() >= 1
    gb = slots.detected_memory_gb()
    assert gb is None or (0 < gb < 1 << 20)


def test_reveal_refuses_outside_paths_links_and_other_jobs(web, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(app, "_open_in_finder", opened.append)
    monkeypatch.setattr(app.sys, "platform", "darwin")
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.pdf").write_bytes(b"%PDF-1.4 synthetic")
    (allowed / "link.pdf").symlink_to(outside / "secret.pdf")
    (allowed / "dirlink").symlink_to(outside)
    allow(web, allowed)
    for payload in ({"path": str(outside / "secret.pdf")}, {"path": str(allowed / "link.pdf")},
                    {"path": str(allowed / "dirlink" / "secret.pdf")}, {"path": str(allowed / "..")},
                    {"path": "relative.pdf"}, {"job_id": "../" + "a" * 29}, {"job_id": "a" * 32},
                    {"path": str(allowed) + "\0x"}, {}):
        assert web.post("/api/reveal", json=payload).status_code == 403, payload
    assert opened == []


def test_folder_scan_skips_links_hardlinks_appledouble_and_hidden(web, tmp_path):
    allowed = tmp_path / "case"
    (allowed / "sub").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    hostile_pdf(allowed / "a.pdf", pages=1)
    hostile_pdf(allowed / "sub" / "b.pdf", pages=1)
    (allowed / "._a.pdf").write_bytes(b"\x00\x05\x16\x07" + b"\0" * 60)
    hostile_pdf(outside / "secret.pdf", pages=1)
    (allowed / "link.pdf").symlink_to(outside / "secret.pdf")
    os.link(outside / "secret.pdf", allowed / "hard.pdf")
    (allowed / ".hidden").mkdir()
    hostile_pdf(allowed / ".hidden" / "c.pdf", pages=1)
    allow(web, allowed)
    info = web.post("/api/inspect", json={"path": str(allowed)}).json
    assert info["is_folder"] and info["file_count"] == 2, info
    names = set(info["sample_files"])
    assert names == {"a.pdf", "b.pdf"}, names
    batch = web.post("/api/convert-folder", json={"path": str(allowed)}).json
    assert batch["total"] == 2
    for entry in batch["jobs"]:
        assert settled(web, entry["job_id"])["status"] == "done"
    zipped = web.post("/api/jobs/download-zip", json={"job_ids": [j["job_id"] for j in batch["jobs"]]})
    assert zipped.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zipped.data)) as bundle:
        assert sorted(bundle.namelist()) == ["a.md", "b.md"]


def test_preview_move_failure_is_persisted(web, tmp_path, monkeypatch):
    replace = os.replace

    def fail_preview(source, dest):
        if Path(dest).name == app.REVIEW_SOURCE_NAME:
            raise OSError("preview unavailable")
        return replace(source, dest)

    monkeypatch.setattr(app.os, "replace", fail_preview)
    allow(web, tmp_path)
    job = by_path(web, hostile_pdf(tmp_path / "preview.pdf", pages=1)).json["job_id"]
    assert settled(web, job)["status"] == "done"
    assert app._get_job(job)["has_source_preview"] is False
    saved = json.loads((app.TEMP_DIR / job / "job.json").read_text())
    assert saved["status"] == "done" and saved["has_source_preview"] is False


def test_page_image_and_pages_confined_to_job(web, tmp_path, monkeypatch):
    keep = app._keep_review_source
    states_at_move = []

    def record_move(source, folder):
        states_at_move.append(app._JOBS[folder.name]["status"])
        return keep(source, folder)

    monkeypatch.setattr(app, "_keep_review_source", record_move)
    allow(web, tmp_path)
    job = by_path(web, hostile_pdf(tmp_path / "three.pdf")).json["job_id"]
    assert settled(web, job)["status"] == "done"
    assert states_at_move == ["running"]
    for url in (f"/api/jobs/{job}/page/0/image", f"/api/jobs/{job}/page/99/image",
                f"/api/jobs/{'b' * 32}/page/1/image", f"/api/jobs/..%2F{job}/page/1/image",
                f"/api/jobs/{job.upper()}/pages"):
        assert web.get(url).status_code in (400, 404), url
    png = web.get(f"/api/jobs/{job}/page/1/image")
    assert png.status_code == 200 and png.data.startswith(b"\x89PNG")
    # A swapped-in link for the kept source is refused.
    source = app.TEMP_DIR / job / app.REVIEW_SOURCE_NAME
    source.unlink()
    source.symlink_to(tmp_path / "three.pdf")
    assert web.get(f"/api/jobs/{job}/page/1/image").status_code == 404



@pytest.mark.parametrize("status,details", [("blank", True), ("ok", True), ("blank", False)],
                         ids=["blank", "ok-but-empty", "no-page-details"])
def test_blank_rerun_never_replaces_page_text(web, tmp_path, monkeypatch, status, details):
    """Re-review N1: a re-run that comes back blank kept replacing good text with nothing."""
    import doc2md
    from doc2md.results import PageReport
    allow(web, tmp_path)
    job = by_path(web, hostile_pdf(tmp_path / "three.pdf")).json["job_id"]
    assert settled(web, job)["status"] == "done"
    before = web.get(f"/api/download?job_id={job}").data

    if not details:
        app._JOBS[job].pop("page_details", None)

    class BlankBody:
        def iter_pages(self):
            yield (2, "")

    class Blank:
        pages = [PageReport(2, status)]
        body = BlankBody()

        def release(self):
            pass
    monkeypatch.setattr(doc2md, "convert", lambda *a, **k: Blank())
    response = web.post(f"/api/jobs/{job}/page/2/rerun", json={})
    if details:
        assert response.status_code == 422 and response.json["page_status"] == status
    else:
        assert response.status_code == 409   # no page record: re-run refused outright
    assert web.get(f"/api/download?job_id={job}").data == before


def test_rerun_of_a_page_past_the_end_is_not_found(web, tmp_path):
    """Re-review N3: 500 instead of 404."""
    allow(web, tmp_path)
    job = by_path(web, hostile_pdf(tmp_path / "three.pdf")).json["job_id"]
    assert settled(web, job)["status"] == "done"
    assert web.post(f"/api/jobs/{job}/page/9/rerun", json={}).status_code == 404


def _page_bytes_from_map(job_id, md_bytes):
    """Extract {page_num: body_bytes} using the job's recorded out-of-band page_map."""
    pm = app._get_job(job_id)["page_map"]
    return {e["page"]: md_bytes[e["start"]:e["end"]] for e in pm["pages"]}


@pytest.mark.parametrize("force_ocr", [False, True], ids=["fast", "accurate"])
def test_marker_lookalike_in_page_text_never_redirects_a_rerun(web, tmp_path, force_ocr):
    """Codex review of af127e0: a line in page 1 reading like page 2's marker must never
    redirect a page-2 re-run into page 1. With out-of-band byte spans, page 2 splices in
    place and pages 1 and 3 remain byte-identical."""
    allow(web, tmp_path)
    src = tmp_path / "lookalike.pdf"
    doc = pymupdf.open()
    first = doc.new_page()
    first.insert_text((50, 72), "Synthetic intake note, page one.")
    first.insert_text((50, 110), "[[PAGE_START: 2]]")
    first.insert_text((50, 148), "SYNTHETIC-PARAGRAPH-THAT-MUST-SURVIVE")
    doc.new_page()
    doc.new_page().insert_text((50, 72), "Synthetic page three.")
    doc.save(str(src))
    doc.close()
    job = _idle(web, by_path(web, src).json["job_id"])
    before = web.get(f"/api/download?job_id={job}").data
    before_pages = _page_bytes_from_map(job, before)
    response = web.post(f"/api/jobs/{job}/page/2/rerun", json={"force_ocr": force_ocr})
    assert response.status_code == 200
    after = web.get(f"/api/download?job_id={job}").data
    after_pages = _page_bytes_from_map(job, after)
    assert after_pages[1] == before_pages[1]
    assert after_pages[3] == before_pages[3]
    assert b"SYNTHETIC-PARAGRAPH-THAT-MUST-SURVIVE" in after_pages[1]


def _idle(web, job):
    """Wait until the finished job has also released its worker (no transient 409)."""
    import time
    assert settled(web, job)["status"] in ("done", "partial")
    deadline = time.monotonic() + 10
    while job in app._CANCELS and time.monotonic() < deadline:
        time.sleep(0.02)
    return job


def _lookalike_pdf(path, marker, pages=3):
    doc = pymupdf.open()
    first = doc.new_page()
    first.insert_text((50, 72), "Synthetic intake note, page one.")
    first.insert_text((50, 110), marker)
    first.insert_text((50, 148), "SYNTHETIC-PARAGRAPH-THAT-MUST-SURVIVE")
    for n in range(2, pages + 1):
        doc.new_page().insert_text((50, 72), f"Synthetic page {n}.")
    doc.save(str(path))
    doc.close()
    return path


def test_rerun_of_a_skipped_page_is_refused(web, tmp_path):
    """Codex review of 6ed2224: re-running a page outside the converted range spliced over
    page 1 text that contained that page's marker lookalike."""
    allow(web, tmp_path)
    src = _lookalike_pdf(tmp_path / "range.pdf", "[[PAGE_START: 2]]")
    job = _idle(web, by_path(web, src, page_start="1", page_end="1").json["job_id"])
    before = web.get(f"/api/download?job_id={job}").data
    assert web.post(f"/api/jobs/{job}/page/2/rerun", json={}).status_code == 409
    assert web.get(f"/api/download?job_id={job}").data == before


def test_any_surplus_marker_preserves_page_count_and_other_pages(web, tmp_path):
    """A page 8 lookalike in a three-page job must not affect page accounting or other pages."""
    allow(web, tmp_path)
    job = _idle(web, by_path(web, _lookalike_pdf(tmp_path / "eight.pdf", "[[PAGE_START: 8]]")).json["job_id"])
    before = web.get(f"/api/download?job_id={job}").data
    before_pages = _page_bytes_from_map(job, before)
    response = web.post(f"/api/jobs/{job}/page/3/rerun", json={})
    assert response.status_code == 200
    after = web.get(f"/api/download?job_id={job}").data
    after_pages = _page_bytes_from_map(job, after)
    assert after_pages[1] == before_pages[1]
    assert after_pages[2] == before_pages[2]
    assert len(app._JOBS[job]["page_details"]) == 3


def test_rerun_output_with_a_surplus_marker_splices_cleanly_without_dropping_text(web, tmp_path, monkeypatch):
    """Recovered OCR text containing a marker lookalike splices cleanly into page 2's span
    without dropping any text or disturbing pages 1 and 3."""
    import doc2md
    from doc2md.results import PageReport
    allow(web, tmp_path)
    job = _idle(web, by_path(web, hostile_pdf(tmp_path / "three.pdf")).json["job_id"])
    before = web.get(f"/api/download?job_id={job}").data
    before_pages = _page_bytes_from_map(job, before)

    surplus_text = "first paragraph\n\n[[PAGE_START: 3 | Exhibit A]]\nsecond paragraph"

    class SurplusBody:
        def iter_pages(self):
            yield (2, surplus_text)

    class Surplus:
        pages = [PageReport(2, "ok")]
        body = SurplusBody()

        def release(self):
            pass
    monkeypatch.setattr(doc2md, "convert", lambda *a, **k: Surplus())
    response = web.post(f"/api/jobs/{job}/page/2/rerun", json={})
    assert response.status_code == 200
    after = web.get(f"/api/download?job_id={job}").data
    after_pages = _page_bytes_from_map(job, after)
    assert after_pages[1] == before_pages[1]
    assert after_pages[3] == before_pages[3]
    assert b"first paragraph" in after_pages[2]
    assert b"[[PAGE_START: 3 | Exhibit A]]" in after_pages[2]
    assert b"second paragraph" in after_pages[2]
    assert len(app._JOBS[job]["page_details"]) == 3


def test_rerun_needs_the_page_record(web, tmp_path):
    allow(web, tmp_path)
    job = _idle(web, by_path(web, hostile_pdf(tmp_path / "three.pdf")).json["job_id"])
    app._JOBS[job].pop("page_details", None)
    assert web.post(f"/api/jobs/{job}/page/1/rerun", json={}).status_code == 409
