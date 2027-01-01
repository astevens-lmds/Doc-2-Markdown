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
    assert "nothing leaves this Mac" in about["statement"]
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

    # Verify low_memory flag lowers workers to 1 on 16 GB Mac
    captured_workers = []
    real_exec = doc2md.engine.Execution

    def spy_exec(*args, **kwargs):
        captured_workers.append(kwargs.get("workers"))
        return real_exec(*args, **kwargs)

    monkeypatch.setattr(doc2md.engine, "Execution", spy_exec)
    pdf = record_pdf(tmp_path / "small.pdf", 2)
    jid = submit(web, "small.pdf", pdf.read_bytes(), low_memory="true").json["job_id"]
    assert settled(web, jid)["status"] == "done"
    assert captured_workers == [1]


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
