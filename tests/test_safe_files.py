"""Synthetic cross-process safety tests. No dependency on fork or a live share."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from doc2md import _safe_files as fs, export
from doc2md.engine.slots import SlotPool
from doc2md.security import Limits, PathDenied, PathPolicy, private_dir
from tests.private_access import private_mode


@pytest.mark.parametrize("name", ["con", "NUL.pdf", "COM1.txt", "lpt².md", "CON .txt", "a.", "a ",
                                  "note.md:stream", "a/b", r"a\b", "x?", "..", "x\0"])
def test_windows_aliases(name):
    assert not fs.valid_windows_name(name)
    assert fs.valid_windows_name("Exhibit..A.pdf")


def test_exclusive_create_and_collision(tmp_path):
    source, target = tmp_path / "a", tmp_path / "b"
    for path in (source, target):
        with os.fdopen(fs.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(path.name.encode())
        assert private_mode(path) == 0o600
        with pytest.raises(FileExistsError):
            fs.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with pytest.raises(FileExistsError):
        fs.rename_noreplace(source, target)
    assert source.read_bytes() == b"a" and target.read_bytes() == b"b"


def test_crashed_stage_and_backup(tmp_path):
    # Hard exit after an overwrite moved the old file, before installation.
    program = """
import os, sys
from pathlib import Path
from doc2md import export
out = Path(sys.argv[1])
stage = export._Stage.create(out)
with export.destination_lock(out):
    export._back_up(stage, out / "note.md")
    built = stage / "set"
    built.mkdir()
    for name in ("keep", "remove"):
        path = built / name
        stage.keep(path, export._write_stage(path, "synthetic"))
    (built / "keep").write_bytes(b"edited")
    (built / "unknown").write_bytes(b"unknown")
    os._exit(9)
"""
    (tmp_path / "note.md").write_bytes(b"previous")
    child = subprocess.run([sys.executable, "-c", program, str(tmp_path)], timeout=30)
    assert child.returncode == 9
    stage, = export.recover(tmp_path)
    assert (stage / "set/keep").read_bytes() == b"edited"
    assert (stage / "set/unknown").read_bytes() == b"unknown"
    assert not (stage / "set/remove").exists()
    export.publish_output(tmp_path / "note.txt", tmp_path / "note.md", "new\n")
    assert (tmp_path / "note.md").read_bytes() == b"new\n"
    backup, = (tmp_path / export.REPLACED_FOLDER).iterdir()
    assert backup.read_bytes() == b"previous"


def test_worker_death_releases_both_slots(tmp_path):
    program = """
from doc2md.engine.slots import SlotPool
import sys
pool = SlotPool(sys.argv[1], 1, docling_folder=sys.argv[2], docling_count=1)
held = pool.acquire(docling=True)
print("held", flush=True)
sys.stdin.read()
"""
    pages, docling = tmp_path / "page-slots", tmp_path / "docling-slots"
    pool = SlotPool(pages, 1, docling_folder=docling, docling_count=1)
    with subprocess.Popen([sys.executable, "-c", program, str(pages), str(docling)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        assert child.stdout.readline().strip() == b"held"
        assert pool.acquire(cancelled=lambda: True) is None
        assert pool.acquire(cancelled=lambda: True, docling=True) is None
        child.kill()
    held = pool.acquire(cancelled=lambda: True, docling=True)
    assert held is not None
    pool.release(held)


windows = pytest.mark.skipif(not fs.WINDOWS, reason="Windows handle, ACL and namespace semantics")


@windows
def test_junction_and_roots(tmp_path, monkeypatch):
    a, b, outside = (tmp_path / name for name in ("a", "b", "outside"))
    for folder in (a, b, outside):
        folder.mkdir()
    (outside / "note.txt").write_text("outside")
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(a / "junction"), str(outside)], check=True)
    private = private_dir(tmp_path / "private")
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", f"{a};{b}")
    policy = PathPolicy(private, Limits())
    assert len(policy.roots) == 2
    assert policy.check(str(b).upper(), directory=True) == b
    with pytest.raises(PathDenied):
        policy.check("junction/note.txt")
    with pytest.raises(OSError):
        fs.open(a / "junction" / "bad.txt", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    assert not (outside / "bad.txt").exists()
    for name in ("CON.txt", "note.md:stream", "x.", "x "):
        with pytest.raises(PathDenied):
            policy.check(name, write=True)
    for broad in (Path.home(), tmp_path.anchor):
        monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(broad))
        with pytest.raises(PathDenied):
            PathPolicy(private, Limits())


@windows
def test_windows_paths(tmp_path, monkeypatch):
    from doc2md import config, models
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert config._default_data_dir() == tmp_path / "Doc-2-Markdown"
    assert models.platform_models_dir() == config._default_data_dir() / "models/docling"
    assert fs._extended(Path(r"\\server\share\records")) == r"\\?\UNC\server\share\records"
    folder = tmp_path / ("x" * 100) / ("y" * 100) / ("z" * 80)
    fs.makedirs(folder)
    ref = fs.open(folder, fs.DIRECTORY)
    try:
        fs.close(fs.open("a", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=ref))
        assert fs.listdir(ref) == ["a"]
    finally:
        fs.close(ref)


@windows
def test_exclusive_reader(tmp_path):
    import doc2md
    import win32file
    path = tmp_path / "source.txt"
    path.write_text("synthetic")
    handle = win32file.CreateFile(str(path), win32file.GENERIC_READ, 0, None, win32file.OPEN_EXISTING, 0, None)
    try:
        with pytest.raises(doc2md.SourceUnreadable):
            doc2md.convert(path)
        with pytest.raises(PermissionError, match="in use"):
            fs.rename_noreplace(path, tmp_path / "new.txt")
    finally:
        handle.Close()
    assert path.read_text() == "synthetic"


def test_transient_sharing_violation(monkeypatch):
    retries = []
    monkeypatch.setattr(fs.time, "sleep", retries.append)

    def move(source, dest):
        if not retries:
            error = PermissionError()
            error.winerror = 32
            raise error
        return dest

    assert fs._retry(move, "old", "new") == "new"
    assert retries == [0.025]


@windows
def test_unapproved_share_never_probed(tmp_path, monkeypatch):
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(tmp_path))
    policy = PathPolicy(tmp_path / "private", Limits())
    with monkeypatch.context() as patch:
        patch.setattr(fs, "validate", lambda *a, **kw: pytest.fail("probed an unapproved share"))
        with pytest.raises(PathDenied):
            policy.check(r"\\untrusted.invalid\share\document.txt")
        assert not policy.for_client([r"\\untrusted.invalid\share\records"]).roots


def test_windows_ocr_backend_and_install_hint(monkeypatch):
    from types import SimpleNamespace
    from doc2md.engine import docling_engine
    from doc2md.results import ConversionResult, PageReport, TESSERACT_HELP

    monkeypatch.setattr(docling_engine, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(docling_engine.shutil, "which", lambda name: "tesseract.exe")
    assert docling_engine.choose_ocr_backend() == "tesseract"
    monkeypatch.setattr(docling_engine.shutil, "which", lambda name: None)
    assert docling_engine.choose_ocr_backend() == "none"
    result = ConversionResult("", pages=(PageReport(1, "failed"),), warnings=(TESSERACT_HELP,))
    assert TESSERACT_HELP in str(result.all_failed())


@windows
def test_windows_scanned_memory_budget(tmp_path):
    from doc2md import models
    from doc2md.lab import bench
    host = models.platform_models_dir()
    if not models.models_ready(host):
        pytest.skip("Docling models not installed for the scanned memory test")
    source = bench.build("scanned", 4, tmp_path / "scans.pdf")
    stats = bench.run_cli(source, tmp_path / "out", extra=("--window-pages", "1", "--workers", "2"),
                          data_dir=tmp_path / "data",
                          env=dict(os.environ, DOC2MD_MEMORY_GB="16", DOC2MD_MODELS_DIR=str(host)))
    assert stats["exit_code"] == 0, stats
    assert 0 < stats["peak_rss_mb"] * (1 << 20) < 10_000_000_000, stats


def test_onnx_telemetry_disabled_before_in_process_layout(tmp_path, monkeypatch):
    import doc2md
    from doc2md import _hardening
    from doc2md.engine import pdf_engines
    from tests.test_volume_sets import note_pdf
    from types import SimpleNamespace

    if fs.WINDOWS:
        import onnxruntime as ort
    else:
        ort = pytest.importorskip("onnxruntime")
        monkeypatch.setattr(_hardening, "os", SimpleNamespace(name="nt", environ=os.environ))
    calls = []
    disable = ort.disable_telemetry_events

    def observe():
        calls.append((os.getpid(), os.environ.get("ORT_DISABLE_TELEMETRY")))
        return disable()

    run = pdf_engines.run_window
    windows = []

    def observe_window(*args, **kwargs):
        windows.append(calls.copy())
        return run(*args, **kwargs)

    source = note_pdf(tmp_path / "small.pdf", 1, "Synthetic")
    monkeypatch.setattr(ort, "disable_telemetry_events", observe)
    monkeypatch.setattr(pdf_engines, "run_window", observe_window)
    monkeypatch.setenv("ORT_DISABLE_TELEMETRY", "0")
    result = doc2md.convert(source, execution=doc2md.Execution(workers=1))
    try:
        assert windows and windows[0] and set(windows[0]) == {(os.getpid(), "1")}
    finally:
        result.release()


@windows
def test_unsupported_windows_folder_hint(tmp_path, monkeypatch):
    import doc2md
    path = tmp_path / "note.txt"
    path.write_text("synthetic")
    with monkeypatch.context() as patch:
        real = fs.wf.GetFinalPathNameByHandle
        patch.setattr(fs.wf, "GetFinalPathNameByHandle", lambda h, flags: real(h, flags) + "alias")
        with pytest.raises(PermissionError, match="Copy the file to a local folder"):
            with fs.pin(tmp_path):
                pass
    junction = tmp_path / "link"
    folder = tmp_path / "records"
    folder.mkdir()
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(folder)], check=True)
    with pytest.raises(doc2md.SourceUnreadable, match="Copy the file to a local folder"):
        doc2md.convert(junction / path.name)
