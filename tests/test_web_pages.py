"""Web app on the page-window engine: path input, volumes, cancel and resume."""
import io
import json
import os
import time
import zipfile
from pathlib import Path

import pytest

import app
import doc2md
from .test_api import finished, submit, web  # noqa: F401  (fixture)
from .test_engine import record_pdf


@pytest.fixture(autouse=True)
def serial_pages(monkeypatch):
    monkeypatch.setenv("DOC2MD_PAGE_WORKERS", "1")


def settled(web, job_id, seconds=120):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        state = web.get("/api/convert/status/" + job_id).json
        if state["status"] in ("done", "partial", "error"):
            return state
        time.sleep(.05)
    pytest.fail("job did not finish")


RESTART = (
    "import json, app\n"
    "print(json.dumps({k: {f: v.get(f) for f in ('status', 'resumable', 'error', 'failed_pages')}\n"
    "                  for k, v in app._JOBS.items()}))\n")


def fresh_server_jobs():
    """Import the web app in a new interpreter on the same data folder; return its restored jobs."""
    import json
    import subprocess
    import sys
    done = subprocess.run([sys.executable, "-c", RESTART], cwd=Path(app.__file__).parent, capture_output=True,
                          text=True, timeout=120, env=dict(os.environ, DOC2MD_DATA_DIR=str(app.TEMP_DIR.parent)))
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def allow(web, *roots):
    return web.post("/api/config", json={"input_roots": [str(r) for r in roots]})


def by_path(web, path, **options):
    return web.post("/api/convert", data={"path": str(path), **options})


def test_input_roots_setting_refuses_broad_or_missing_folders(web, tmp_path):
    for value in (["/"], [str(Path.home())], ["relative/folder"], [str(tmp_path / "missing")],
                  [7], "not-a-list", [str(tmp_path)] * 21):
        assert web.post("/api/config", json={"input_roots": value}).status_code == 400, value
    assert web.get("/api/config").json["input_roots"] == []
    assert allow(web, tmp_path).status_code == 200
    assert web.get("/api/config").json["input_roots"] == [str(tmp_path.resolve())]


def test_path_input_is_confined_to_allowed_folders(web, tmp_path):
    root, outside = tmp_path / "records", tmp_path / "outside"
    (root / "nested").mkdir(parents=True)
    outside.mkdir()
    pdf = record_pdf(root / "nested" / "record.pdf", 3)
    secret = record_pdf(outside / "secret.pdf", 1)
    assert by_path(web, pdf).status_code == 400  # path input off until a folder is allowed
    assert allow(web, root).status_code == 200
    (root / "link.pdf").symlink_to(secret)
    (root / "inner-link.pdf").symlink_to(pdf)
    (root / "dir-link").symlink_to(outside, target_is_directory=True)
    if hasattr(os, "mkfifo"):
        os.mkfifo(root / "pipe.pdf")
    os.link(pdf, root / "hardlink.pdf")
    started = time.monotonic()
    for denied in (secret, root / "link.pdf", root / "inner-link.pdf", root / "dir-link" / "secret.pdf",
                   root / "nested" / ".." / ".." / "outside" / "secret.pdf", root / "pipe.pdf",
                   root / "hardlink.pdf", root, "nested/record.pdf", root / "missing.pdf"):
        response = by_path(web, denied)
        assert response.status_code == 400, denied
        assert str(tmp_path) not in response.text
    assert time.monotonic() - started < 5  # the FIFO never blocks
    assert not app._JOBS and not [p for p in app.TEMP_DIR.iterdir() if not p.name.startswith(".")]

    (root / "hardlink.pdf").unlink()
    job = by_path(web, pdf).json["job_id"]
    state = finished(web, job)
    assert state["status"] == "done" and state["input_name"] == "record.pdf"
    assert str(tmp_path) not in str(state)
    upload = submit(web, "record.pdf", pdf.read_bytes()).json["job_id"]
    assert finished(web, upload)["status"] == "done"
    assert web.get("/api/download?job_id=" + job).data == web.get("/api/download?job_id=" + upload).data
    assert not (app.TEMP_DIR / job / "record.pdf").exists()  # input copy removed on success
    assert pdf.exists()  # the original is never touched


def test_preflight_inspect_by_path(web, tmp_path):
    record_pdf(tmp_path / "record.pdf", 12)
    assert web.post("/api/inspect", json={"path": str(tmp_path / "record.pdf")}).status_code == 400
    allow(web, tmp_path)
    data = web.post("/api/inspect", json={"path": str(tmp_path / "record.pdf")}).json
    assert data["pages"] == 12 and data["text_pages"] == 12 and "12 pages" in data["summary"]
    assert data["over_limit"] is False and str(tmp_path) not in str(data)
    assert not list(app.TEMP_DIR.glob(".inspect-*"))


def test_split_volumes_download_as_zip(web, tmp_path):
    allow(web, tmp_path)
    pdf = record_pdf(tmp_path / "record.pdf", 12)
    assert by_path(web, pdf, split_pages="5", use_ai="true").status_code == 400
    assert by_path(web, pdf, split_pages="x").status_code == 400
    assert submit(web, "note.txt", split_pages="5").status_code == 400
    job = by_path(web, pdf, split_pages="5").json["job_id"]
    state = finished(web, job)
    assert state["volumes"] == ["record.index.md", "record.vol01.md", "record.vol02.md", "record.vol03.md"]
    assert state["accounting"].startswith("12 pages: ok 12")
    response = web.get(f"/api/download?part=volumes&job_id={job}")
    assert response.headers["Content-Disposition"].endswith("record.volumes.zip")
    with zipfile.ZipFile(io.BytesIO(response.data)) as bundle:
        assert sorted(bundle.namelist()) == sorted(state["volumes"])
        index = bundle.read("record.index.md").decode()
        third = bundle.read("record.vol03.md").decode()
    assert "| 3 | record.vol03.md | 11–12 | 2 | SYN0000011–SYN0000012 |" in index
    assert "[[PAGE_START: 11]]" in third and "[[PAGE_START: 10]]" not in third
    assert "Synthetic visit note 12.0" in web.get("/api/download?job_id=" + job).text


def test_cancel_then_resume_gives_the_same_output(web, tmp_path):
    allow(web, tmp_path)
    pdf = record_pdf(tmp_path / "long.pdf", 240)
    job = by_path(web, pdf).json["job_id"]
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        state = web.get("/api/convert/status/" + job).json
        if state.get("percent", 0) > 15:
            break
        time.sleep(.01)
    assert web.post(f"/api/jobs/{job}/cancel").status_code == 200
    state = settled(web, job)
    assert state["status"] == "error" and state["resumable"] and "Resume" in state["error"]
    folder = app.TEMP_DIR / job
    assert (folder / "long.pdf").is_file() and list((folder / "pages").glob("*/w*.json"))
    assert web.post(f"/api/jobs/{job}/cancel").status_code == 409

    # A restart keeps it resumable: a fresh interpreter imports the app with this data folder.
    restarted = fresh_server_jobs()
    assert restarted[job]["status"] == "error" and restarted[job]["resumable"], restarted[job]
    app._JOBS.clear()
    app.restore_jobs()
    assert app._get_job(job)["resumable"]
    assert web.post(f"/api/jobs/{job}/resume").status_code == 200
    state = settled(web, job)
    assert state["status"] == "done" and not state["resumable"]
    # The job is committed before the worker removes its input and checkpoints: wait for the
    # worker to finish (PR #12 review 3: this assertion raced the cleanup).
    stopped(job)
    assert not (folder / "long.pdf").exists() and not list((folder / "pages").glob("*/w*.json"))
    assert web.post(f"/api/jobs/{job}/resume").status_code == 409
    expected = doc2md.convert(pdf, execution=doc2md.Execution(workers=1)).markdown
    assert web.get("/api/download?job_id=" + job).text == expected
    assert web.delete("/api/jobs/" + job).status_code == 200 and not folder.exists()


def test_page_limit_is_not_resumable(web, tmp_path, monkeypatch):
    monkeypatch.setenv("DOC2MD_MAX_PAGES", "2")
    pdf = record_pdf(tmp_path / "record.pdf", 3)
    job = submit(web, "record.pdf", pdf.read_bytes()).json["job_id"]
    state = finished(web, job)
    assert state["status"] == "error" and not state["resumable"] and "limit is 2" in state["error"]
    assert not (app.TEMP_DIR / job / "record.pdf").exists()
    assert web.post(f"/api/jobs/{job}/resume").status_code == 409


# -- PR #12 review, blocker 3: status comes from the page accounting -------------

def scan_ocr(monkeypatch, name, table):
    """Fake OCR for ``name``: page -> text, or None for a failure (like a missing Tesseract)."""
    import pdf_to_markdown as core
    from doc2md.lab import synthetic
    ocr = synthetic.FakeOcr(fixtures=[])
    ocr.table = {(name, n): text for n, text in table.items()}
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", ocr)


def stopped(job, seconds=60):
    deadline = time.monotonic() + seconds
    while job in app._CANCELS and time.monotonic() < deadline:
        time.sleep(.02)
    assert job not in app._CANCELS


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # the simulated kill
def test_web_never_reports_done_for_an_interrupted_or_failed_job(web, tmp_path, monkeypatch):
    from unittest.mock import Mock
    allow(web, tmp_path)
    scan_ocr(monkeypatch, "scans.pdf", {1: None, 2: "Scanned intake two", 3: None, 4: "Scanned intake four"})
    pdf = record_pdf(tmp_path / "scans.pdf", 4, scans={1, 2, 3, 4})
    real_zip = app._volume_zip
    # Killed on entry to ZIP creation: SystemExit ends the worker thread without any handler,
    # after the Markdown exists but before the job is committed.
    monkeypatch.setattr(app, "_volume_zip", Mock(side_effect=SystemExit))
    job = by_path(web, pdf, split_pages="2").json["job_id"]
    stopped(job)
    folder = app.TEMP_DIR / job
    assert (folder / "output.md").is_file()

    restarted = fresh_server_jobs()[job]
    assert restarted["status"] == "error" and restarted["resumable"], restarted
    assert "interrupted" in restarted["error"]
    app._JOBS.clear()
    app.restore_jobs()
    assert not (folder / "output.md").exists()  # uncommitted output removed
    assert web.get("/api/download?job_id=" + job).status_code == 404

    monkeypatch.setattr(app, "_volume_zip", real_zip)
    assert web.post(f"/api/jobs/{job}/resume").status_code == 200
    state = settled(web, job)
    assert state["status"] == "partial" and state["failed_pages"] == [1, 3], state
    assert state["download_name"] == "scans.partial.md" and state["volumes_name"] == "scans.partial.volumes.zip"
    assert state["volumes"] == ["scans.partial.index.md", "scans.partial.vol01.md", "scans.partial.vol02.md"]
    markdown = web.get("/api/download?job_id=" + job)
    assert markdown.headers["Content-Disposition"].endswith("scans.partial.md")
    archive = web.get(f"/api/download?part=volumes&job_id={job}")
    assert archive.headers["Content-Disposition"].endswith("scans.partial.volumes.zip")
    with zipfile.ZipFile(io.BytesIO(archive.data)) as bundle:
        assert sorted(bundle.namelist()) == sorted(state["volumes"])
        assert "Failed pages: 1, 3" in bundle.read("scans.partial.index.md").decode()
    assert fresh_server_jobs()[job]["status"] == "partial"  # committed: survives a restart

    # A changed artifact (or a planted hard link) is never served.
    (folder / "output.md").write_text("tampered")
    assert web.get("/api/download?job_id=" + job).status_code == 409
    (folder / "output.md").unlink()
    os.link(pdf, folder / "output.md")
    assert web.get("/api/download?job_id=" + job).status_code == 404


def test_web_all_pages_failed_is_a_failed_job(web, tmp_path, monkeypatch):
    allow(web, tmp_path)
    scan_ocr(monkeypatch, "scans.pdf", {n: None for n in range(1, 12)})
    pdf = record_pdf(tmp_path / "scans.pdf", 11, scans=set(range(1, 12)))
    job = by_path(web, pdf, split_pages="5").json["job_id"]
    state = settled(web, job)
    assert state["status"] == "error" and not state["resumable"], state
    assert "No page could be converted: pages 1–11 failed" in state["error"]
    assert state["failed_pages"] == list(range(1, 12))
    assert web.get("/api/download?job_id=" + job).status_code == 404
    assert web.post(f"/api/jobs/{job}/resume").status_code == 409
    folder = app.TEMP_DIR / job
    assert not (folder / "scans.pdf").exists() and not (folder / "output.md").exists()
    assert fresh_server_jobs()[job]["status"] == "error"


def test_web_job_never_starts_without_its_record(web, tmp_path, monkeypatch):
    allow(web, tmp_path)
    pdf = record_pdf(tmp_path / "fax.pdf", 2)
    real = app._save_job

    def failing(state):
        raise OSError("disk full")
    monkeypatch.setattr(app, "_save_job", failing)
    reply = by_path(web, pdf)
    assert reply.status_code == 500
    assert not app._JOBS and not app._CANCELS
    assert not [p for p in app.TEMP_DIR.iterdir()]      # nothing staged, nothing running
    monkeypatch.setattr(app, "_save_job", real)
    assert settled(web, by_path(web, pdf).json["job_id"])["status"] == "done"


def test_missing_or_damaged_job_record_never_becomes_done(web, tmp_path, monkeypatch):
    allow(web, tmp_path)
    scan_ocr(monkeypatch, "fax.pdf", {1: "Synthetic fax cover", 2: None})
    pdf = record_pdf(tmp_path / "fax.pdf", 2, scans={1, 2})
    job = by_path(web, pdf).json["job_id"]
    state = settled(web, job)
    assert state["status"] == "partial" and state["failed_pages"] == [2]
    folder = app.TEMP_DIR / job
    record = (folder / "job.json").read_text()

    # A truncated record, then a missing one (as if killed before the terminal save).
    for damage in (lambda: (folder / "job.json").write_text(record[:len(record) // 2]),
                   lambda: (folder / "job.json").unlink()):
        damage()
        restarted = fresh_server_jobs()[job]
        assert restarted["status"] == "error" and not restarted["resumable"], restarted
        assert "could not be verified" in restarted["error"]
        app._JOBS.clear()
        app.restore_jobs()
        assert web.get("/api/download?job_id=" + job).status_code == 404        # no ordinary download
        assert web.get(f"/api/download?part=volumes&job_id={job}").status_code == 404
        review = web.get(f"/api/download?review=1&job_id={job}")
        assert review.status_code == 200
        assert review.headers["Content-Disposition"].endswith(".partial.md")
        assert "extraction failed" in review.data.decode()

    # A legacy record that never reached a terminal state is not trusted either.
    other = app.TEMP_DIR / ("b" * 32)
    other.mkdir()
    (other / "job.json").write_text('{"status": "queued", "filename": "notes.md"}')
    (other / "output.md").write_text("half a conversion")
    app._JOBS.clear()
    app.restore_jobs()
    assert app._JOBS["b" * 32]["status"] == "error" and app._JOBS["b" * 32]["unverified"]
    assert web.get("/api/download?job_id=" + "b" * 32).status_code == 404
    assert web.get("/api/download?review=1&job_id=" + "b" * 32).headers[
        "Content-Disposition"].endswith("notes.partial.md")
    assert web.get("/api/download?review=1&job_id=" + "0" * 32).status_code == 404   # unknown job


# -- PR #12 review 3, blocker 4: ordinary downloads need the artifact's recorded digest ----

def _restart(web):
    app._JOBS.clear()
    app.restore_jobs()


def test_legacy_or_bare_done_records_never_serve_as_done(web, tmp_path):
    """A text job whose record predates artifact digests, with its Markdown truncated, came
    back Done and served as history.md. So did a bare {"status": "done"}."""
    job = submit(web, "history.txt", ("Synthetic history line.\n" * 1000).encode()).json["job_id"]
    assert finished(web, job)["status"] == "done"
    folder = app.TEMP_DIR / job
    record = json.loads((folder / "job.json").read_text())
    assert "output.md" in record["artifacts"]            # this version records digests
    del record["artifacts"]                              # ...a legacy record does not
    (folder / "job.json").write_text(json.dumps(record))
    with open(folder / "output.md", "r+b") as stream:
        stream.truncate(58)
    restarted = fresh_server_jobs()[job]
    assert restarted["status"] == "error" and "could not be verified" in restarted["error"], restarted
    _restart(web)
    assert app._JOBS[job]["unverified"]
    assert web.get("/api/download?job_id=" + job).status_code == 404
    review = web.get(f"/api/download?review=1&job_id={job}")
    assert review.status_code == 200 and review.headers["Content-Disposition"].endswith("history.partial.md")
    assert len(review.data) == 58

    bare = app.TEMP_DIR / ("c" * 32)
    bare.mkdir()
    (bare / "job.json").write_text('{"status": "done"}')
    (bare / "output.md").write_text("a fragment")
    _restart(web)
    state = app._JOBS["c" * 32]
    assert state["status"] == "error" and state["unverified"]
    assert web.get("/api/download?job_id=" + "c" * 32).status_code == 404
    assert web.get("/api/download?review=1&job_id=" + "c" * 32).headers[
        "Content-Disposition"].endswith(".partial.md")


def test_an_archive_the_record_does_not_list_is_withheld(web, tmp_path):
    """Valid Markdown proof but no ZIP entry: a planted volumes.zip was served."""
    allow(web, tmp_path)
    pdf = record_pdf(tmp_path / "record.pdf", 4)
    job = by_path(web, pdf).json["job_id"]          # no split: the record lists output.md only
    assert settled(web, job)["status"] == "done"
    stopped(job)
    folder = app.TEMP_DIR / job
    (folder / "volumes.zip").write_bytes(b"PK\x03\x04 planted fragment")
    assert web.get(f"/api/download?part=volumes&job_id={job}").status_code == 404
    assert web.get("/api/download?job_id=" + job).status_code == 200
    _restart(web)                                   # after a restart, too
    assert app._JOBS[job]["status"] == "done"
    assert web.get(f"/api/download?part=volumes&job_id={job}").status_code == 404

    # A live record that lost its digest for an artifact never serves it either.
    with app._JOBS_LOCK:
        app._JOBS[job]["artifacts"] = {}
    assert web.get("/api/download?job_id=" + job).status_code == 404


# -- PR #12 review 4, blocker 4: downloads are served from a verified private snapshot ---------

@pytest.mark.parametrize("part", ["markdown", "volumes", "review"])
def test_truncating_the_artifact_mid_download_never_gives_a_short_200(web, tmp_path, part):
    allow(web, tmp_path)
    pdf = record_pdf(tmp_path / "record.pdf", 240)
    job = by_path(web, pdf, **({"split_pages": "20"} if part == "volumes" else {})).json["job_id"]
    assert settled(web, job)["status"] == "done"
    artifact = app.TEMP_DIR / job / ("volumes.zip" if part == "volumes" else "output.md")
    if part == "review":
        app._JOBS[job]["unverified"] = True
    original = artifact.read_bytes()
    assert len(original) > 8192   # more than one chunk
    query = {"markdown": "", "volumes": "&part=volumes", "review": "&review=1"}[part]
    response = web.get(f"/api/download?job_id={job}{query}", buffered=False)
    assert response.status_code == 200
    chunks = iter(response.response)
    received = next(chunks)
    assert 0 < len(received) < len(original)
    os.truncate(artifact, 4000)   # the same inode, shortened while the download runs
    received += b"".join(chunks)
    response.close()
    assert received == original   # b09eb9a: 4,000 bytes and a 200
    assert response.content_length == len(original)
    assert not os.listdir(app.TEMP_DIR.parent / "download-snapshots")   # nothing left behind
    if part != "review":   # the job file no longer has its recorded digest
        assert web.get(f"/api/download?job_id={job}{query}").status_code == 409


def test_a_snapshot_left_by_a_killed_server_is_swept_at_startup(web):
    folder = app.TEMP_DIR.parent / "download-snapshots"
    folder.mkdir()
    (folder / ("snapshot-" + "a" * 32)).write_bytes(b"left by a killed server")
    (folder / "notes.txt").write_text("not ours")
    app._sweep_download_snapshots()
    assert os.listdir(folder) == ["notes.txt"]
