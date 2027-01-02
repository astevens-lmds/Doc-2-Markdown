"""Phase 4 GUI backend API, security, launcher, and 16 GB Mac memory tests."""
import io
import json
import os
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pymupdf

import app
import doc2md
from doc2md.engine import slots
from doc2md.launcher import find_app_dir, pick_port
from .test_api import finished, submit, web  # noqa: F401
from .test_engine import record_pdf
from .test_web_pages import allow, by_path, scan_ocr, settled, stopped


ROOT = Path(__file__).resolve().parents[1]


def make_failed_redaction_pdf(path: Path) -> Path:
    """Synthetic PDF with live text covered by an opaque black rectangle."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Synthetic visible header paragraph for testing.", fontsize=12)
    page.insert_text((72, 150), "SYNTHETIC-COVERED-TOKEN-999", fontsize=12)
    page.draw_rect(pymupdf.Rect(68, 134, 340, 160), fill=(0, 0, 0), color=(0, 0, 0))
    doc.save(str(path))
    doc.close()
    return path


def test_gui_has_no_cloud_options_or_external_assets(monkeypatch):
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    client = app.app.test_client()
    html = client.get("/", headers={"Host": "127.0.0.1:5005"}).text
    css = client.get("/index.css", headers={"Host": "127.0.0.1:5005"}).text
    js = client.get("/app.js", headers={"Host": "127.0.0.1:5005"}).text
    combined = (html + "\n" + css + "\n" + js).lower()
    for forbidden in ("datalab", "openrouter", "anthropic", "fonts.googleapis", "fonts.gstatic", "cdn."):
        assert forbidden not in combined, forbidden
    # No cloud provider key input fields
    assert "setting-key-" not in html
    assert "local only" in html.lower()
    assert "agpl" in html.lower()


def test_new_endpoints_require_session_token_and_loopback():
    client = app.app.test_client()
    jid = "a" * 32
    for method, url in (
        ("GET", "/api/about"),
        ("GET", "/api/ocr-models"),
        ("POST", "/api/ocr-models/download"),
        ("POST", "/api/local-ai/test"),
        ("POST", "/api/convert-folder"),
        ("POST", "/api/reveal"),
        ("POST", "/api/jobs/download-zip"),
        ("GET", f"/api/jobs/{jid}/pages"),
        ("GET", f"/api/jobs/{jid}/page/1/image"),
        ("POST", f"/api/jobs/{jid}/page/1/rerun"),
    ):
        resp = client.open(url, method=method)
        assert resp.status_code == 403, (method, url, resp.status_code)
        resp_bad_host = client.open(
            url, method=method,
            headers={"Host": "evil.invalid", "X-Session-Token": app.SESSION_TOKEN},
        )
        assert resp_bad_host.status_code == 403
        resp_bad_origin = client.open(
            url, method=method,
            headers={"Origin": "https://evil.invalid", "X-Session-Token": app.SESSION_TOKEN},
        )
        assert resp_bad_origin.status_code == 403


def test_status_about_and_ocr_models(web, monkeypatch):
    monkeypatch.setenv("DOC2MD_MEMORY_GB", "16")
    st = web.get("/api/status").json
    assert st["status"] == "online"
    assert st["version"] == doc2md.__version__
    assert ".pdf" in st["supported_extensions"]
    assert st["system_memory_gb"] == 16.0
    assert st["low_memory_machine"] is True
    assert st["default_workers"] <= 4

    about = web.get("/api/about").json
    assert about["local_only"] is True
    assert ("nothing leaves this PC" if os.name == "nt" else "nothing leaves this Mac") in about["statement"]
    assert any("AGPL" in item["licence"] for item in about["licences"])

    ocr = web.get("/api/ocr-models").json
    assert "engine" in ocr and "ready" in ocr


def test_inspect_upload_and_16gb_memory_advice(web, tmp_path, monkeypatch):
    monkeypatch.setenv("DOC2MD_MEMORY_GB", "16")
    pdf = record_pdf(tmp_path / "scanned.pdf", 60, scans=set(range(1, 61)))
    resp = web.post("/api/inspect", data={"file": (io.BytesIO(pdf.read_bytes()), "scanned.pdf")})
    assert resp.status_code == 200
    data = resp.json
    assert data["pages"] == 60
    assert data["looks_like"] == "scanned"
    assert data["low_memory_machine"] is True
    assert data["memory_advice"] and "16 GB" in data["memory_advice"]


def test_folder_inspect_convert_and_symlink_escape_rejection(web, tmp_path):
    root, outside = tmp_path / "allowed", tmp_path / "outside"
    (root / "sub").mkdir(parents=True)
    outside.mkdir()
    doc1 = record_pdf(root / "one.pdf", 2)
    doc2 = root / "sub" / "note.txt"
    doc2.write_text("Synthetic legal note.", encoding="utf-8")
    secret = record_pdf(outside / "secret.pdf", 1)
    # Symlink escape, hardlink, and AppleDouble companion inside allowed folder
    (root / "escape.pdf").symlink_to(secret)
    os.link(doc1, root / "hardlinked.pdf")
    (root / "._one.pdf").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 32)
    symlink_dir = tmp_path / "link_to_allowed"
    symlink_dir.symlink_to(root, target_is_directory=True)

    # Refused before allowing root
    assert web.post("/api/convert-folder", json={"path": str(root)}).status_code == 400
    allow(web, root)
    # Refused: outside root and symlinked folder
    assert web.post("/api/convert-folder", json={"path": str(outside)}).status_code == 400
    assert web.post("/api/convert-folder", json={"path": str(symlink_dir)}).status_code == 400

    # Inspect allowed folder
    insp = web.post("/api/inspect", json={"path": str(root)})
    assert insp.status_code == 200
    assert insp.json["is_folder"] is True
    # Only note.txt is regular + single-link (doc1 has nlink==2 due to hardlinked.pdf)
    assert insp.json["file_count"] == 1
    assert "._one.pdf" not in insp.json["sample_files"]
    assert "escape.pdf" not in insp.json["sample_files"]

    # Remove hardlink so one.pdf has nlink==1, then convert folder
    (root / "hardlinked.pdf").unlink()
    conv = web.post("/api/convert-folder", json={"path": str(root), "preset": "fast"})
    assert conv.status_code == 200
    jobs = conv.json["jobs"]
    assert len(jobs) == 2
    names = {j["filename"] for j in jobs}
    assert names == {"one.pdf", "note.txt"}
    for item in jobs:
        state = settled(web, item["job_id"])
        assert state["status"] == "done"


def test_review_pages_image_streaming_redaction_and_rerun(web, tmp_path, monkeypatch):
    monkeypatch.setenv("DOC2MD_PAGE_WORKERS", "1")
    # 1. Failed redaction screen banner + page image + streamed single page
    red_pdf = make_failed_redaction_pdf(tmp_path / "redacted.pdf")
    jid = submit(web, "redacted.pdf", red_pdf.read_bytes()).json["job_id"]
    state = settled(web, jid)
    assert state["status"] == "done"
    assert state["screen_findings"]["warning_count"] >= 1
    assert "POSSIBLE_FAILED_REDACTION" in state["screen_findings"]["summary"]
    # Never store live text snippets in job.json
    job_json_text = (app.TEMP_DIR / jid / "job.json").read_text()
    assert "SYNTHETIC-COVERED-TOKEN-999" not in job_json_text

    # Page metadata list
    pages_meta = web.get(f"/api/jobs/{jid}/pages").json
    assert pages_meta["total_pages"] == 1
    assert pages_meta["has_source_preview"] is True
    assert pages_meta["page_details"][0]["needs_review"] is True

    # Single page streamed markdown
    p1 = web.get(f"/api/jobs/{jid}/pages?page=1").json
    assert "Synthetic visible header" in p1["markdown"]
    assert web.get(f"/api/jobs/{jid}/pages?page=99").status_code == 404

    # Original PDF page image rendered locally
    img_resp = web.get(f"/api/jobs/{jid}/page/1/image?dpi=100")
    assert img_resp.status_code == 200
    assert img_resp.mimetype == "image/png"
    assert img_resp.data[:8] == b"\x89PNG\r\n\x1a\n"
    assert web.get(f"/api/jobs/{jid}/page/99/image").status_code == 404

    # Symlink attack on .review-source.pdf is refused
    review_src = app.TEMP_DIR / jid / app.REVIEW_SOURCE_NAME
    review_src.unlink()
    review_src.symlink_to(red_pdf)
    assert web.get(f"/api/jobs/{jid}/page/1/image").status_code == 404

    # 2. Partial job -> single-page rerun fixes failed page and upgrades to done
    allow(web, tmp_path)
    scan_ocr(monkeypatch, "mixed.pdf", {1: "Synthetic page one", 2: None})
    mixed = record_pdf(tmp_path / "mixed.pdf", 2, scans={1, 2})
    mjid = by_path(web, mixed).json["job_id"]
    mstate = settled(web, mjid)
    assert mstate["status"] == "partial" and mstate["failed_pages"] == [2]
    assert mstate["download_name"].endswith(".partial.md")
    stopped(mjid)

    # Now OCR succeeds for page 2; re-run only page 2
    scan_ocr(monkeypatch, "mixed.pdf", {2: "Recovered synthetic page two"})
    rerun = web.post(f"/api/jobs/{mjid}/page/2/rerun", json={"force_ocr": True})
    assert rerun.status_code == 200
    updated = rerun.json["job"]
    assert updated["status"] == "done" and updated["failed_pages"] == []
    assert not updated["download_name"].endswith(".partial.md")
    dl = web.get(f"/api/download?job_id={mjid}")
    assert dl.status_code == 200
    assert "Recovered synthetic page two" in dl.text


def test_download_formats_and_batch_zip(web, tmp_path, monkeypatch):
    monkeypatch.setenv("DOC2MD_PAGE_WORKERS", "1")
    j1 = submit(web, "alpha.txt", b"# Heading\n\nSynthetic text alpha.").json["job_id"]
    assert finished(web, j1)["status"] == "done"
    txt_resp = web.get(f"/api/download?job_id={j1}&format=txt")
    assert txt_resp.status_code == 200 and "Synthetic text alpha." in txt_resp.text
    docx_resp = web.get(f"/api/download?job_id={j1}&format=docx")
    assert docx_resp.status_code == 200 and docx_resp.data[:2] == b"PK"

    scan_ocr(monkeypatch, "part.pdf", {1: "Page one ok", 2: None})
    part_pdf = record_pdf(tmp_path / "part.pdf", 2, scans={1, 2})
    j2 = submit(web, "part.pdf", part_pdf.read_bytes()).json["job_id"]
    assert settled(web, j2)["status"] == "partial"

    zresp = web.post("/api/jobs/download-zip", json={"job_ids": [j1, j2]})
    assert zresp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zresp.data)) as zf:
        names = set(zf.namelist())
        assert "alpha.md" in names
        assert "part.partial.md" in names


def test_reveal_in_finder_security(web, tmp_path, monkeypatch):
    opened_targets = []
    monkeypatch.setattr(app, "_open_in_finder", lambda target: opened_targets.append(target))
    monkeypatch.setattr(app.sys, "platform", "darwin")

    root, outside = tmp_path / "allowed", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    doc = root / "brief.txt"
    doc.write_text("Synthetic brief", encoding="utf-8")
    secret = outside / "secret.txt"
    secret.write_text("Private", encoding="utf-8")
    (root / "escape.txt").symlink_to(secret)
    allow(web, root)

    # Allowed path works
    assert web.post("/api/reveal", json={"path": str(doc)}).status_code == 200
    assert opened_targets[-1] == doc.resolve()

    # Outside path, symlink escape, traversal, unknown job_id all refused
    for payload in (
        {"path": str(secret)},
        {"path": str(root / "escape.txt")},
        {"path": str(root / ".." / "outside" / "secret.txt")},
        {"job_id": "0" * 32},
        {"job_id": "../etc/passwd"},
    ):
        assert web.post("/api/reveal", json=payload).status_code == 403, payload

    # Verified job output works, tampered job output refused
    jid = submit(web, "note.txt", b"hello").json["job_id"]
    assert finished(web, jid)["status"] == "done"
    assert web.post("/api/reveal", json={"job_id": jid}).status_code == 200
    (app.TEMP_DIR / jid / "output.md").write_text("tampered")
    assert web.post("/api/reveal", json={"job_id": jid}).status_code == 403


def test_local_ai_test_connection(web):
    class Stub(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": "qwen2.5:14b"}]}).encode())

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"details": {"family": "qwen2"}}).encode())

        def log_message(self, *_args):
            pass

    # Non-loopback and cloud-tagged rejected
    assert web.post("/api/local-ai/test", json={"local_base_url": "https://example.com/v1"}).status_code == 400
    assert web.post("/api/local-ai/test", json={"local_base_url": "http://127.0.0.1:11434/v1",
                                                "local_model": "llama-cloud:latest"}).status_code == 400

    with HTTPServer(("127.0.0.1", 0), Stub) as srv:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/v1"
            resp = web.post("/api/local-ai/test", json={"local_base_url": url, "local_model": "qwen2.5:14b"})
            assert resp.status_code == 200 and resp.json["ok"] is True
        finally:
            srv.shutdown()
            t.join()


def test_bounded_queue_serializes_batch_jobs_and_respects_low_memory(web, tmp_path, monkeypatch):
    monkeypatch.setenv("DOC2MD_MEMORY_GB", "16")
    assert slots.detected_memory_gb() == 16.0
    assert slots.default_workers() <= 4

    # Track concurrency across queued jobs
    active_count = 0
    max_active = 0
    lock = threading.Lock()
    real_convert = app.converter.convert_file

    def slow_convert(*args, **kwargs):
        nonlocal active_count, max_active
        with lock:
            active_count += 1
            max_active = max(max_active, active_count)
        time.sleep(0.05)
        try:
            return real_convert(*args, **kwargs)
        finally:
            with lock:
                active_count -= 1

    monkeypatch.setattr(app.converter, "convert_file", slow_convert)
    ids = [submit(web, f"doc{i}.txt", f"Body {i}".encode()).json["job_id"] for i in range(3)]
    for jid in ids:
        assert finished(web, jid)["status"] == "done"
    assert max_active == 1

    # Verify low_memory flag caps workers to 1 and isolates Docling in a child process on 16 GB Mac
    captured_execs = []
    real_exec = doc2md.engine.Execution

    def spy_exec(*args, **kwargs):
        captured_execs.append(dict(kwargs))
        return real_exec(*args, **kwargs)

    monkeypatch.setattr(doc2md.engine, "Execution", spy_exec)
    pdf = record_pdf(tmp_path / "small.pdf", 2)
    jid = submit(web, "small.pdf", pdf.read_bytes(), low_memory="true").json["job_id"]
    assert settled(web, jid)["status"] == "done"
    assert len(captured_execs) == 1
    assert captured_execs[0].get("workers") is None
    assert captured_execs[0].get("max_workers") == 1
    assert captured_execs[0].get("min_parallel_windows") == 1
    assert captured_execs[0].get("slots").docling_count == 1


def test_launcher_telemetry_and_extras():
    import tomllib
    # Launcher sets telemetry opt-outs before any import
    launcher_text = (ROOT / "src/doc2md/launcher.py").read_text()
    assert '_os.environ["ORT_DISABLE_TELEMETRY"] = "1"' in launcher_text
    assert '_os.environ["HF_HUB_OFFLINE"] = "1"' in launcher_text
    assert '_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"' in launcher_text
    cmd_text = (ROOT / "Doc2MD.command").read_text()
    assert "export ORT_DISABLE_TELEMETRY=1" in cmd_text
    assert "export HF_HUB_OFFLINE=1" in cmd_text

    assert find_app_dir() == ROOT.resolve()
    port = pick_port(0)
    assert 1024 <= port <= 65535

    extras = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]
    assert "app" in extras and any("pywebview" in d for d in extras["app"])
    assert "gui-legacy" in extras and any("tkinterdnd2" in d for d in extras["gui-legacy"])


def test_launcher_enables_pywebview_downloads(monkeypatch, tmp_path):
    """B2: native pywebview window must enable ALLOW_DOWNLOADS before webview.start()."""
    import sys
    import types
    from doc2md import launcher

    events = []
    fake_webview = types.ModuleType("webview")
    fake_webview.settings = {"ALLOW_DOWNLOADS": False}

    def fake_create_window(title, url, **kwargs):
        events.append(("create_window", dict(fake_webview.settings), url))

    def fake_start(**kwargs):
        events.append(("start", dict(fake_webview.settings), kwargs))

    fake_webview.create_window = fake_create_window
    fake_webview.start = fake_start

    class FakeServer:
        def serve_forever(self):
            pass

        def shutdown(self):
            events.append(("shutdown",))

    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(launcher, "has_pywebview", lambda: True)
    monkeypatch.setattr(launcher, "_load_flask_app", lambda _d: object())
    monkeypatch.setattr(launcher, "_wait_ready", lambda _u: True)
    monkeypatch.setattr("werkzeug.serving.make_server", lambda *_a, **_kw: FakeServer())

    rc = launcher.run_app(port=None, browser=False, no_open=False)
    assert rc == 0
    assert fake_webview.settings["ALLOW_DOWNLOADS"] is True
    start_events = [e for e in events if e[0] == "start"]
    assert len(start_events) == 1
    assert start_events[0][1]["ALLOW_DOWNLOADS"] is True


def test_html_export_sanitizes_hostile_content_and_adds_csp(tmp_path):
    """B3: CLI/MCP ExportManager.to_html must escape raw HTML, strip images/unsafe links, and add CSP."""
    from bs4 import BeautifulSoup
    from doc2md.export import ExportManager

    hostile = (
        "# Heading\n\n"
        "<script>window.__pwned=1</script>\n\n"
        "<img src=x onerror=\"window.__pwned=2\">\n\n"
        "<svg onload=\"window.__pwned=3\"></svg>\n\n"
        "<iframe src=\"http://198.51.100.7/\"></iframe>\n\n"
        "<object data=\"http://198.51.100.7/o\"></object>\n\n"
        "<style>body{background:url(http://198.51.100.7/c)}</style>\n\n"
        "[bad js](javascript:window.__pwned=4) "
        "[bad file](file:///etc/passwd) "
        "[bad data](data:text/html,<script>alert(1)</script>) "
        "[bad proto](//198.51.100.7/x) "
        "[good link](https://example.invalid/doc) "
        "[anchor](#sec1) "
        "[email](mailto:test@example.invalid)\n\n"
        "![remote pixel](http://198.51.100.7/pixel.gif)\n\n"
        "| col1 | col2 |\n|---|---|\n| <b onmouseover=alert(1)>cell</b> | `<code>` |\n"
    )
    out = tmp_path / "safe.html"
    assert ExportManager.to_html(hostile, str(out)) is True
    html_text = out.read_text(encoding="utf-8")

    # Strict CSP meta tag present
    assert 'http-equiv="Content-Security-Policy"' in html_text
    assert "default-src 'none'" in html_text
    assert "script-src 'none'" in html_text
    assert "img-src 'none'" in html_text

    soup = BeautifulSoup(html_text, "html.parser")
    body = soup.body
    assert body is not None
    # Zero active/external-loading tags in body
    for forbidden_tag in ("script", "iframe", "svg", "img", "object", "embed", "style", "form", "meta", "link"):
        assert body.find(forbidden_tag) is None, f"found forbidden tag <{forbidden_tag}>"
    # Zero event-handler or src attributes anywhere in body
    for el in body.find_all(True):
        for attr in el.attrs:
            assert not attr.lower().startswith("on"), f"event handler attr {attr} on {el.name}"
            assert attr.lower() not in ("src", "srcdoc", "style"), f"forbidden attr {attr} on {el.name}"
    # Only safe hrefs survive
    hrefs = [a.get("href") for a in body.find_all("a")]
    assert "https://example.invalid/doc" in hrefs
    assert "#sec1" in hrefs
    assert "mailto:test@example.invalid" in hrefs
    for href in hrefs:
        assert not any(bad in href.lower() for bad in ("javascript:", "file:", "data:", "198.51.100.7"))
    # Remote markdown image replaced with safe alt text, URL stripped
    assert "[Image: remote pixel]" in body.get_text()
    # Escaped raw HTML text preserved harmlessly
    assert "<script>window.__pwned=1</script>" in body.get_text()


def test_web_refuses_html_format_and_serves_local_favicon(web):
    """B3 + UX: web /api/convert and /api/download refuse html; local favicon returns 200."""
    # Convert refuses output_format=html
    bad = submit(web, "note.txt", b"hello", output_format="html")
    assert bad.status_code == 400

    # Download refuses format=html
    jid = submit(web, "note.txt", b"hello").json["job_id"]
    assert finished(web, jid)["status"] == "done"
    assert web.get(f"/api/download?job_id={jid}&format=html").status_code == 400

    # Bare MIME types (F8: no double charset)
    txt_resp = web.get(f"/api/download?job_id={jid}&format=txt")
    assert txt_resp.status_code == 200
    assert txt_resp.headers["Content-Type"].lower().count("charset=") <= 1

    # Local favicon returns 200 without 404
    fav_svg = web.get("/favicon.svg")
    assert fav_svg.status_code == 200 and b"<svg" in fav_svg.data
    fav_ico = web.get("/favicon.ico")
    assert fav_ico.status_code == 200


def test_rerun_lock_default_mode_failed_preservation_slots_and_recovery(web, tmp_path, monkeypatch):
    """B4: per-job lock, default original mode, failed re-run keeps old output, shared slots, crash recovery."""
    allow(web, tmp_path)
    pdf = record_pdf(tmp_path / "digital.pdf", 2)
    jid = by_path(web, pdf).json["job_id"]
    assert settled(web, jid)["status"] == "done"
    before_bytes = web.get(f"/api/download?job_id={jid}").data

    # 1. Default mode on a Fast job must NOT force OCR, and must pass shared slots
    captured = {}
    real_convert = doc2md.convert

    def spy_convert(path, options, **kwargs):
        captured["force_ocr"] = options.force_ocr
        captured["slots"] = kwargs["execution"].slots
        captured["stage_parent"] = Path(path).parent.parent
        return real_convert(path, options, **kwargs)

    monkeypatch.setattr(doc2md, "convert", spy_convert)
    r = web.post(f"/api/jobs/{jid}/page/1/rerun", json={})
    assert r.status_code == 200
    assert captured["force_ocr"] is False
    assert captured["slots"] is not None
    assert captured["stage_parent"] == (app.TEMP_DIR / jid)

    # 2. Failed re-run must leave previous verified output and record untouched
    before_failed = web.get(f"/api/download?job_id={jid}").data
    assert b"\n[[PAGE_START: 2]]" in before_failed
    from types import SimpleNamespace
    from doc2md.results import PageReport
    monkeypatch.setattr(
        doc2md, "convert",
        lambda *_a, **_kw: SimpleNamespace(
            markdown="[[PAGE_START: 1]]\n\n[failed]",
            pages=(PageReport(1, "failed"),),
            status="failed",
            release=lambda: None,
        ),
    )
    failed_resp = web.post(f"/api/jobs/{jid}/page/1/rerun", json={"force_ocr": True})
    assert failed_resp.status_code == 422
    assert "kept" in failed_resp.json["error"].lower()
    assert web.get(f"/api/convert/status/{jid}").json["status"] == "done"
    assert web.get(f"/api/download?job_id={jid}").data == before_failed

    # 3. Concurrent re-run gets clear 409 "already running", and DELETE is blocked during re-run
    entered = threading.Event()
    release = threading.Event()

    def slow_convert(path, options, **kwargs):
        entered.set()
        release.wait(15)
        return real_convert(path, options, **kwargs)

    monkeypatch.setattr(doc2md, "convert", slow_convert)
    first_result = {}

    def run_first():
        client = app.app.test_client()
        client.environ_base["HTTP_X_SESSION_TOKEN"] = app.SESSION_TOKEN
        first_result["resp"] = client.post(f"/api/jobs/{jid}/page/2/rerun", json={})

    t = threading.Thread(target=run_first)
    t.start()
    assert entered.wait(10)
    second = web.post(f"/api/jobs/{jid}/page/1/rerun", json={})
    assert second.status_code == 409
    assert "already running" in second.json["error"].lower()
    assert web.delete(f"/api/jobs/{jid}").status_code == 409
    release.set()
    t.join(15)
    assert first_result["resp"].status_code == 200
    assert web.get(f"/api/download?job_id={jid}").status_code == 200

    # 4. Forward crash recovery: committed job.json + output.next.md reconciles on restore_jobs
    job_dir = app.TEMP_DIR / jid
    committed_bytes = (job_dir / "output.md").read_bytes()
    (job_dir / "output.next.md").write_bytes(committed_bytes)
    (job_dir / "output.md").write_bytes(b"stale prior bytes")
    stale_rerun = job_dir / ".rerun-abandoned"
    stale_rerun.mkdir()
    (stale_rerun / "copy.pdf").write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(app, "_JOBS", {})
    app.restore_jobs()
    assert app._JOBS[jid]["status"] == "done"
    assert not stale_rerun.exists()
    assert not (job_dir / "output.next.md").exists()
    assert web.get(f"/api/download?job_id={jid}").data == committed_bytes

    # 5. Deleting the job deletes .review-source.pdf too
    review_src = job_dir / app.REVIEW_SOURCE_NAME
    assert review_src.is_file()
    assert web.delete(f"/api/jobs/{jid}").status_code == 200
    assert not review_src.exists() and not job_dir.exists()


def test_memory_override_bad_values_warn_and_fallback(monkeypatch, caplog):
    """F2: bad DOC2MD_MEMORY_GB values log a warning and fall back cleanly."""
    import logging
    caplog.set_level(logging.WARNING, logger="doc2md.engine.slots")
    for bad in ("inf", "1e400", "nan", "-4", "0", "abc"):
        caplog.clear()
        monkeypatch.setenv("DOC2MD_MEMORY_GB", bad)
        gb = slots.detected_memory_gb()
        assert gb is None or (0.5 <= gb <= 4096.0)
        assert slots.default_workers() >= 1
        assert any("Ignoring invalid DOC2MD_MEMORY_GB" in rec.message for rec in caplog.records), bad


def test_download_zip_streams_and_lists_missing_unverified_artifacts(web):
    """F5: download-zip omits tampered/unverified jobs into MISSING.txt and headers."""
    j1 = submit(web, "good.txt", b"Verified content one.").json["job_id"]
    j2 = submit(web, "tampered.txt", b"Original content two.").json["job_id"]
    assert finished(web, j1)["status"] == "done"
    assert finished(web, j2)["status"] == "done"
    # Tamper j2 on disk so digest verification fails
    (app.TEMP_DIR / j2 / "output.md").write_text("tampered bytes", encoding="utf-8")

    resp = web.post("/api/jobs/download-zip", json={"job_ids": [j1, j2]})
    assert resp.status_code == 200
    assert resp.headers.get("X-Doc2Md-Missing-Count") == "1"
    assert "tampered.txt" in (resp.headers.get("X-Doc2Md-Missing-Files") or "")
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        names = set(zf.namelist())
        assert "good.md" in names
        assert "tampered.md" not in names
        assert "MISSING.txt" in names
        missing_txt = zf.read("MISSING.txt").decode("utf-8")
        assert "tampered.txt" in missing_txt


def test_needs_review_rule_precise_categories(tmp_path):
    """UX: Needs review flags only failed, blank-with-text-expected, low-text, fallback, and redaction."""
    from types import SimpleNamespace

    # 1. Legitimate short-text 40-page scan (30 chars/page, OCR engine, no fallback): 0 flagged
    short_md = tmp_path / "short_scan.md"
    short_md.write_text(
        "\n\n".join(f"[[PAGE_START: {n}]]\n\nReceipt #{n:03d} total $12.50 ok" for n in range(1, 41)),
        encoding="utf-8",
    )
    short_pages = [
        SimpleNamespace(number=n, status="ok", triage="scan_hard", engine="tesseract", fallback=False)
        for n in range(1, 41)
    ]
    short_details = app._build_page_details(short_pages, short_md)
    assert all(not d["needs_review"] for d in short_details)

    # 2. Mixed document testing every category explicitly
    dense_body = "Synthetic legal record paragraph with detailed text content. " * 6
    mixed_md = tmp_path / "mixed.md"
    mixed_md.write_text(
        "\n\n".join([
            f"[[PAGE_START: 1]]\n\n{dense_body}",          # normal ok
            f"[[PAGE_START: 2]]\n\n{dense_body}",          # normal OCR (no fallback)
            "[[PAGE_START: 3]]\n\n[extraction failed]",    # failed
            "[[PAGE_START: 4]]\n\n",                       # truly blank page (not expected)
            "[[PAGE_START: 5]]\n\n",                       # blank page with text expected
            "[[PAGE_START: 6]]\n\nTiny 18 char text..",    # low-text outlier in dense doc
            f"[[PAGE_START: 7]]\n\n{dense_body}",          # fallback OCR
            f"[[PAGE_START: 8]]\n\n{dense_body}",          # redaction warning
        ]),
        encoding="utf-8",
    )
    # Build matching source PDF where page 4 is truly empty and page 5 has a drawing (content expected)
    pdf_path = tmp_path / "mixed.pdf"
    doc = pymupdf.open()
    for n in range(1, 9):
        page = doc.new_page()
        if n == 5:
            page.draw_rect(pymupdf.Rect(50, 50, 200, 200), fill=(0.9, 0.9, 0.9))
        elif n != 4:
            page.insert_text((50, 72), f"Page {n} synthetic text", fontsize=11)
    doc.save(str(pdf_path))
    doc.close()

    pages = [
        SimpleNamespace(number=1, status="ok", triage="digital", engine="pymupdf", fallback=False),
        SimpleNamespace(number=2, status="ok", triage="scan_clean", engine="tesseract", fallback=False),
        SimpleNamespace(number=3, status="failed", triage="scan_hard", engine="tesseract", fallback=False),
        SimpleNamespace(number=4, status="blank", triage="blank", engine=None, fallback=False),
        SimpleNamespace(number=5, status="blank", triage=None, engine="tesseract", fallback=False),
        SimpleNamespace(number=6, status="ok", triage="digital", engine="pymupdf", fallback=False),
        SimpleNamespace(number=7, status="ok", triage="scan_hard", engine="tesseract", fallback=True),
        SimpleNamespace(number=8, status="ok", triage="digital", engine="pymupdf", fallback=False),
    ]
    screen_findings = {"warnings": [{"code": "POSSIBLE_FAILED_REDACTION", "page": 8}]}
    details = app._build_page_details(pages, mixed_md, screen_findings, source_pdf_path=pdf_path)
    by_num = {d["number"]: d for d in details}
    assert by_num[1]["needs_review"] is False   # normal digital
    assert by_num[2]["needs_review"] is False   # normal OCR (not flagged!)
    assert by_num[3]["needs_review"] is True    # failed
    assert by_num[4]["needs_review"] is False   # truly blank page
    assert by_num[5]["needs_review"] is True    # blank with content expected
    assert by_num[6]["needs_review"] is True    # low-text outlier
    assert by_num[7]["needs_review"] is True    # fallback OCR
    assert by_num[8]["needs_review"] is True    # redaction warning


def test_duplicate_filenames_get_distinct_output_names(web, tmp_path):
    """UX: colliding stems (same name or different extensions) receive distinct output names."""
    j1 = submit(web, "hostile.txt", b"First document").json["job_id"]
    pdf = record_pdf(tmp_path / "hostile.pdf", 1)
    j2 = submit(web, "hostile.pdf", pdf.read_bytes()).json["job_id"]
    s1 = finished(web, j1)
    s2 = settled(web, j2)
    assert s1["download_name"] == "hostile.md"
    assert s2["download_name"] == "hostile (2).md"

    # Folder with a.pdf and sub/a.pdf
    root = tmp_path / "dups"
    (root / "sub").mkdir(parents=True)
    record_pdf(root / "a.pdf", 1)
    record_pdf(root / "sub" / "a.pdf", 1)
    allow(web, root)
    conv = web.post("/api/convert-folder", json={"path": str(root)}).json
    assert conv["total"] == 2
    dl_names = sorted(settled(web, j["job_id"])["download_name"] for j in conv["jobs"])
    assert dl_names == ["a (2).md", "a.md"]


def test_phase3b_integration_images_docling_workers_and_rerun_cache_clear(web, tmp_path, monkeypatch):
    """Phase 3b + Phase 4 integration: Docling-aware status/preflight, paged images, rerun cache clear."""
    from PIL import Image, ImageDraw
    from doc2md import models as ocr_models
    from doc2md.engine import docling_engine

    monkeypatch.setenv("DOC2MD_MEMORY_GB", "16")
    monkeypatch.delenv("DOC2MD_PAGE_WORKERS", raising=False)
    monkeypatch.setattr(slots.os, "cpu_count", lambda: 10)

    # 1. /api/status and _memory_info expose Docling-aware worker budget
    st = web.get("/api/status").json
    assert st["default_workers"] == 4
    assert st["docling_workers"] == 2
    for ext in (".tif", ".tiff", ".jpg", ".jpeg", ".png"):
        assert ext in st["supported_extensions"]

    # 2. Preflight estimate reports Docling worker count (2 on 16 GB) when scanned & models ready
    scanned = record_pdf(tmp_path / "scan120.pdf", 120, scans=set(range(1, 121)))
    monkeypatch.setattr(ocr_models, "models_ready", lambda *a, **kw: True)
    insp = web.post("/api/inspect", data={"file": (io.BytesIO(scanned.read_bytes()), "scan120.pdf")}).json
    assert insp["uses_docling"] is True
    assert insp["workers"] == 2
    assert insp["low_memory_estimate"]["workers"] == 1
    assert insp["low_memory_estimate"]["est_seconds"] > insp["est_seconds"]
    assert insp["docling_workers"] == 2
    assert insp["triage_counts"]["scan_standard"] == 120

    # 3. Images in upload AND /api/convert-folder go through _run_pages (paged=True)
    monkeypatch.setattr(ocr_models, "models_ready", lambda *a, **kw: False)
    monkeypatch.setenv("DOC2MD_PAGE_WORKERS", "1")
    monkeypatch.setattr(docling_engine, "_ocr_pil_tesseract", lambda img: ("Synthetic image OCR text", None))
    img_path = tmp_path / "exhibit.png"
    img = Image.new("RGB", (600, 200), "white")
    ImageDraw.Draw(img).text((20, 40), "Exhibit A", fill="black")
    img.save(img_path)

    up_resp = submit(web, "exhibit.png", img_path.read_bytes())
    assert up_resp.status_code == 200
    up_jid = up_resp.json["job_id"]
    up_state = settled(web, up_jid)
    assert up_state["status"] == "done"
    assert isinstance(app._get_job(up_jid).get("pages"), dict)
    assert up_state["has_source_preview"] is False

    folder = tmp_path / "img_folder"
    folder.mkdir()
    img.save(folder / "scan_page.png")
    allow(web, folder)
    fconv = web.post("/api/convert-folder", json={"path": str(folder), "preset": "fast"})
    assert fconv.status_code == 200 and fconv.json["total"] == 1
    fjid = fconv.json["jobs"][0]["job_id"]
    fstate = settled(web, fjid)
    assert fstate["status"] == "done"
    assert isinstance(app._get_job(fjid).get("pages"), dict)

    # 4. rerun_job_page clears Docling converter cache in finally
    cleared = []
    monkeypatch.setattr(docling_engine, "clear_converter_cache", lambda: cleared.append(True))
    pdf = record_pdf(tmp_path / "one.pdf", 1)
    pjid = submit(web, "one.pdf", pdf.read_bytes()).json["job_id"]
    assert settled(web, pjid)["status"] == "done"
    stopped(pjid)
    cleared.clear()
    r = web.post(f"/api/jobs/{pjid}/page/1/rerun", json={"force_ocr": False})
    assert r.status_code == 200
    assert cleared == [True]

    # Feature flag enabled by default; disabling it returns 404
    assert app.RERUN_ENABLED is True
    monkeypatch.setattr(app, "RERUN_ENABLED", False)
    assert web.post(f"/api/jobs/{pjid}/page/1/rerun", json={"force_ocr": False}).status_code == 404


def test_show_in_explorer(web, tmp_path, monkeypatch):
    folder = tmp_path / "allowed"
    folder.mkdir()
    doc = folder / "a brief.txt"
    doc.write_text("synthetic")
    allow(web, folder)
    opened = []
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    from types import SimpleNamespace
    monkeypatch.setattr(app, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(app.subprocess, "Popen", lambda command, **kw: opened.append(command))
    features = web.get("/api/status").json["features"]
    assert features["show_in_explorer"] and not features["reveal_in_finder"]
    assert web.post("/api/reveal", json={"path": str(doc)}).status_code == 200
    assert web.post("/api/reveal", json={"path": str(tmp_path)}).status_code == 403
    assert opened == [[str(tmp_path / "explorer.exe"), "/select,", str(doc.resolve())]]


def test_show_comma_name_in_explorer(web, tmp_path, monkeypatch):
    if os.name != "nt":
        import pytest
        pytest.skip("Uses Windows shell item IDs")
    from win32com.shell import shell

    target = tmp_path / "Smith,John&sons.txt"
    target.write_text("synthetic")
    allow(web, tmp_path)
    selected = []

    def select(folder, items, flags):
        item, = items
        selected.append(Path(shell.SHGetPathFromIDListW(folder + item)))

    monkeypatch.setattr(shell, "SHOpenFolderAndSelectItems", select)
    assert web.post("/api/reveal", json={"path": str(target)}).status_code == 200
    assert selected == [target.resolve()]
