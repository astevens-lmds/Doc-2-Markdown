"""Phase 3a page-window engine: equivalence, resume, parallel order, volumes, limits.

Synthetic documents only. Everything runs locally; worker processes inherit
the test's network guard through the engine's own loopback-only audit hook.
"""
import io
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pymupdf
import pytest

from tests.private_access import private_mode

import doc2md
import pdf_to_markdown as core
from doc2md import ConvertOptions, Execution
from doc2md.engine import PageCheckpointStore
from doc2md.engine.assemble import NewlineCollapser, collapse_ranges
from doc2md.lab import synthetic

CASES = Path(__file__).parent / "golden" / "cases"
SIZES = [30, 26, 22, 18, 16, 14, 13]


def record_pdf(path, pages, *, headings=True, bates=True, scans=()):
    """Text pages with headings of varied sizes, so a per-window heading rank would differ."""
    with pymupdf.open() as pdf:
        for i in range(1, pages + 1):
            page = pdf.new_page(width=420, height=560)
            if i in scans:
                page.insert_image(page.rect, stream=synthetic._scan_image(f"SCANNED PAGE {i}"))
                continue
            if headings:
                page.insert_text((36, 60), f"Section {i}", fontsize=SIZES[i % len(SIZES)])
            for line in range(6):
                page.insert_text((36, 110 + 18 * line),
                                 f"Synthetic visit note {i}.{line} for a manufactured record.", fontsize=11)
            if bates:
                page.insert_text((300, 540), f"SYN{i:07d}", fontsize=9)
        pdf.save(path)
    return path


def engine(path, window, workers=1, **options):
    opts = ConvertOptions.from_legacy(**options) if options else ConvertOptions()
    return doc2md.convert(path, opts, execution=Execution(window_pages=window, workers=workers))


def legacy(path, **options):
    return core.DocumentConverter().convert_to_markdown(str(path), **options)[0]


# -- equivalence -------------------------------------------------------------

@pytest.mark.parametrize("name", [f.name for f in synthetic.FIXTURES
                                  if f.filename.endswith(".pdf")])
def test_goldens_identical_with_one_page_windows(name, tmp_path, monkeypatch):
    from doc2md import models
    if name in ("table_pdf", "scan_pdf", "mixed_pdf", "scan_blank_back_pdf",
                "scan_bates_pdf", "table_bates_pdf"):
        host_dir = models.platform_models_dir()
        if not models.models_ready(host_dir):
            pytest.skip("Docling models not installed; run 'doc2md models download'")
        monkeypatch.setenv("DOC2MD_MODELS_DIR", str(host_dir))
    elif name == "failed_ocr_pdf":
        monkeypatch.setenv("DOC2MD_MODELS_DIR", "")
    fixture = synthetic.BY_NAME[name]
    expect = json.loads((CASES / name / "expect.json").read_text())
    if expect.get("error"):
        pytest.skip("error fixture")
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", synthetic.FakeOcr())
    source = synthetic.build(fixture, tmp_path / "in")
    options = ConvertOptions.from_legacy(**fixture.options)
    for window in (1, 2):
        result = doc2md.convert(source, options, execution=Execution(window_pages=window, workers=1))
        assert result.markdown.encode() == (CASES / name / "output.md").read_bytes(), (name, window)


@pytest.mark.parametrize("options", [{}, {"use_pymupdf4llm": False}, {"detect_headers": False}])
def test_multi_window_documents_match_the_whole_document_reader(tmp_path, options):
    path = record_pdf(tmp_path / "record.pdf", 15)
    whole = legacy(path, **options)
    for window in (1, 2, 4, 32):
        assert engine(path, window, **options).markdown == whole, window
    # Heading levels come from the whole document, not from each window.
    assert re.findall(r"^#+ Section 1\b", whole, re.M)


def fake_ocr(name, pages):
    ocr = synthetic.FakeOcr(fixtures=[])
    ocr.table = {(name, n): f"Scanned page {n} intake form" for n in pages}
    return ocr


def test_mixed_scanned_record_takes_the_per_page_path(tmp_path, monkeypatch):
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", fake_ocr("mixed.pdf", {3, 7}))
    path = record_pdf(tmp_path / "mixed.pdf", 9, scans={3, 7})
    whole = legacy(path)
    result = engine(path, 2)
    assert result.markdown == whole and result.method == "pymupdf4llm+pymupdf"
    assert [p.triage for p in result.pages] == [
        "digital_clean", "digital_clean", "scan_standard", "digital_clean",
        "digital_clean", "digital_clean", "scan_standard", "digital_clean", "digital_clean",
    ]
    assert "Scanned page 7 intake form" in whole


def test_parallel_workers_assemble_in_page_order(tmp_path):
    path = record_pdf(tmp_path / "record.pdf", 24)
    serial = engine(path, 2).markdown
    parallel = engine(path, 2, workers=3)
    assert parallel.markdown == serial
    numbers = [int(n) for n in re.findall(r"\[\[PAGE_START: (\d+)\]\]", parallel.markdown)]
    assert numbers == list(range(1, 25))


def test_newline_collapser_and_segments_match_the_joined_text(tmp_path):
    rng = random.Random(7)
    for _ in range(300):
        chunks = ["".join(rng.choice("a\n\n\n") for _ in range(rng.randint(0, 9)))
                  for _ in range(rng.randint(1, 8))]
        collapser = NewlineCollapser()
        streamed = "".join(collapser.feed(c) for c in chunks) + collapser.flush()
        assert streamed == re.sub(r"\n{3,}", "\n\n", "".join(chunks))
    result = engine(record_pdf(tmp_path / "r.pdf", 11), 3)
    segments = list(result.body.segments(4))
    assert [s[:2] for s in segments] == [(1, 4), (5, 8), (9, 11)]
    assert "".join(s[2] for s in segments) == result.markdown
    stream = io.BytesIO()
    result.write_markdown(stream)
    assert stream.getvalue().decode() == result.markdown
    assert collapse_ranges([1201, 1202, 1203, 2877]) == "1201–1203, 2877"


# -- cancellation ------------------------------------------------------------

@pytest.mark.parametrize("workers", [1, 2])
def test_cancel_stops_within_a_page_or_two(tmp_path, workers):
    path = record_pdf(tmp_path / "long.pdf", 240)
    token = doc2md.CancelToken()
    cancelled_at = []

    def progress(event):
        if event.phase == "extract" and event.current >= 8 and not cancelled_at:
            cancelled_at.append(time.monotonic())
            threading.Thread(target=token.cancel).start()

    with pytest.raises(doc2md.Cancelled):
        doc2md.convert(path, progress=progress, cancel=token,
                       execution=Execution(window_pages=8, workers=workers))
    latency = time.monotonic() - cancelled_at[0]
    assert latency < (1.0 if workers == 1 else 3.0), latency
    time.sleep(.2)
    assert not [p for p in psutil.Process().children(recursive=True)
                if "spawn_main" in " ".join(p.cmdline())]


# -- resume after SIGKILL (CLI) ----------------------------------------------

def _cli(*args, env):
    return [sys.executable, "-m", "doc2md", "convert", *map(str, args)], env


def test_cli_resume_after_sigkill_gives_the_same_output(tmp_path):
    path = record_pdf(tmp_path / "record.pdf", 400)
    data = tmp_path / "data"
    env = dict(os.environ, DOC2MD_DATA_DIR=str(data))
    pages = data / "checkpoints" / "pages"
    cmd = [sys.executable, "-m", "doc2md", "convert", str(path), "-o", str(tmp_path / "out.md"),
           "--window-pages", "4", "--workers", "1"]
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 60
    while len(list(pages.glob("*/w*.json"))) < 3 and time.monotonic() < deadline:
        time.sleep(.01)
    proc.kill()
    proc.wait()
    assert not (tmp_path / "out.md").exists()
    run, = [p for p in pages.iterdir() if p.is_dir()]
    # Plaintext checkpoints are private: 0700 folders and 0600 files.
    for folder in (data / "checkpoints", pages, run):
        assert private_mode(folder) == 0o700, folder
    files = [p for p in run.iterdir() if p.name != ".lock"]
    assert files and all(private_mode(p) == 0o600 for p in files)
    saved = len(list(run.glob("w*.json")))

    resumed = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    assert resumed.returncode == 0, resumed.stderr
    assert re.search(r"Resumed: \d+ pages from checkpoints", resumed.stderr)
    assert saved >= 3
    fresh = subprocess.run([*cmd[:6], str(tmp_path / "fresh.md"), *cmd[7:], "--no-checkpoint"],
                           env=env, capture_output=True, text=True, timeout=120)
    assert fresh.returncode == 0, fresh.stderr
    assert (tmp_path / "out.md").read_bytes() == (tmp_path / "fresh.md").read_bytes()
    assert not [p for p in pages.iterdir() if p.is_dir()]  # cleaned on success


# -- volumes -----------------------------------------------------------------

def test_split_volumes_keep_page_numbers_and_index_bates(tmp_path):
    from doc2md.export import publish_volumes
    path = record_pdf(tmp_path / "record.pdf", 23)
    result = engine(path, 4)
    out = tmp_path / "out"
    out.mkdir()
    published = publish_volumes(path, out / "record.md", result.body, 10)
    names = [p.name for p in published["volumes"]]
    assert names == ["record.vol01.md", "record.vol02.md", "record.vol03.md"]
    folder = out / "record.volumes"     # one folder, holding the index too
    assert published["folder"] == folder and published["index"] == folder / "record.index.md"
    assert sorted(p.name for p in out.iterdir()) == ["record.volumes"]
    third = (folder / names[2]).read_text()
    assert re.findall(r"\[\[PAGE_START: (\d+)\]\]", third) == [str(n) for n in range(21, 24)]
    assert "volume: 3 of 3" in third and "volume_pages: 21-23" in third
    index = published["index"].read_text()
    assert "| 1 | record.vol01.md | 1–10 | 10 | SYN0000001–SYN0000010 |" in index
    assert "| 3 | record.vol03.md | 21–23 | 3 | SYN0000021–SYN0000023 |" in index
    assert "ok 23, blank 0, failed 0, skipped 0 (total 23)" in index
    again = publish_volumes(path, out / "record.md", result.body, 10)   # never replaces: the next free name
    assert again["folder"] == out / "record.volumes (2)" and again["replaced"] is None
    assert (folder / "record.index.md").read_text() == index
    body = "".join(re.split(r"\n---\n\n", (folder / n).read_text(), maxsplit=1)[-1] for n in names)
    assert all(f"Synthetic visit note {i}.0" in body for i in range(1, 24))


def test_page_range_marks_other_pages_skipped(tmp_path):
    path = record_pdf(tmp_path / "record.pdf", 12)
    result = doc2md.convert(path, ConvertOptions(page_range=(4, 6)), execution=Execution(workers=1))
    assert result.page_counts() == {"ok": 3, "blank": 0, "failed": 0, "skipped": 9}
    assert re.findall(r"\[\[PAGE_START: (\d+)\]\]", result.markdown) == ["4", "5", "6"]
    assert result.accounting().startswith("12 pages: ok 3")


# -- checkpoints ---------------------------------------------------------------

def test_checkpoint_retention_purge_and_live_lock(tmp_path):
    root = tmp_path / "pages"
    for key in "abc":
        run = PageCheckpointStore(root).open(key * 64)
        run.write_json("manifest.json", {"page_count": 1})
        run.close()
    holder = PageCheckpointStore(root).open("b" * 64)
    holder.lock(wait=False)  # a live conversion
    past = time.time() - 3 * 86400
    for key in ("a" * 64, "b" * 64):
        os.utime(root / key, (past, past))
    store = PageCheckpointStore(root, retention_days=1)
    assert store.sweep() == 1  # only the idle expired run
    assert not store.exists("a" * 64) and store.exists("b" * 64) and store.exists("c" * 64)
    assert private_mode(root) == 0o700
    assert store.purge() == 1 and store.exists("b" * 64)
    holder.close()
    assert store.purge() == 1 and not list(store.keys())


def test_checkpoints_refuse_foreign_or_shared_files(tmp_path):
    store = PageCheckpointStore(tmp_path / "pages")
    run = store.open("d" * 64)
    run.write_json("manifest.json", {"page_count": 2})
    target = tmp_path / "pages" / ("d" * 64) / "manifest.json"
    assert private_mode(target) == 0o600
    if os.name == "nt":
        import win32security as ws
        sd = ws.GetFileSecurity(str(target), ws.DACL_SECURITY_INFORMATION)
        shared = ws.GetFileSecurity(str(tmp_path), ws.DACL_SECURITY_INFORMATION)
        ws.SetFileSecurity(str(target), ws.DACL_SECURITY_INFORMATION, shared)
        assert run.read_json("manifest.json") is None
        ws.SetFileSecurity(str(target), ws.DACL_SECURITY_INFORMATION, sd)
    else:
        target.chmod(0o644)
        assert run.read_json("manifest.json") is None
        target.chmod(0o600)
    os.link(target, tmp_path / "extra")
    assert run.read_json("manifest.json") is None
    run.discard()


# -- APFS clone and fallback ------------------------------------------------------

def test_clone_and_streaming_fallback_give_the_same_identity(tmp_path, monkeypatch):
    from doc2md import _clone
    path = record_pdf(tmp_path / "record.pdf", 3)
    if _clone.available():
        with open(path, "rb") as source:
            assert _clone.clone_fd(source.fileno(), tmp_path / "copy.pdf")
        assert (tmp_path / "copy.pdf").read_bytes() == path.read_bytes()
        with open(path, "rb") as source, pytest.raises(FileExistsError):
            _clone.clone_fd(source.fileno(), tmp_path / "copy.pdf")
    cloned = doc2md.convert(path, execution=Execution(workers=1))
    monkeypatch.setenv("DOC2MD_NO_CLONE", "1")
    with open(path, "rb") as source:
        assert _clone.clone_fd(source.fileno(), tmp_path / "other.pdf") is False
    copied = doc2md.convert(path, execution=Execution(workers=1))
    assert copied.source.sha256 == cloned.source.sha256
    assert copied.markdown == cloned.markdown


# -- limits ----------------------------------------------------------------------

def test_default_limits_fit_large_records(monkeypatch):
    from doc2md.security import Limits
    for key in ("DOC2MD_MAX_FILE_MB", "DOC2MD_MAX_PAGES"):
        monkeypatch.delenv(key, raising=False)
    limits = Limits.from_env()
    assert (limits.max_file_mb, limits.max_pages) == (4096, 10000)
    assert limits.max_page_workers >= 1
    monkeypatch.setenv("DOC2MD_MAX_PAGES", "0")
    with pytest.raises(ValueError):
        Limits.from_env()


def test_preflight_estimate(tmp_path):
    path = record_pdf(tmp_path / "mixed.pdf", 10, scans={2, 5})
    estimate = doc2md.inspect(path).estimate(workers=4)
    assert estimate["pages"] == 10 and estimate["scanned_pages"] == 2
    assert estimate["est_seconds"] > 0 and "10 pages" in estimate["summary"]


# -- PR #12 review, blocker 5: checkpoints are keyed by the source digest ----------

def two_records(tmp_path):
    first = record_pdf(tmp_path / "first.pdf", 5)
    second = tmp_path / "second.pdf"
    with pymupdf.open() as pdf:
        for i in range(1, 6):
            pdf.new_page(width=420, height=560).insert_text((36, 110), f"Other record body {i}.", fontsize=11)
        pdf.save(second)
    return first, second


def test_page_engine_never_resumes_another_documents_checkpoints(tmp_path):
    import hashlib
    from doc2md.engine import convert_pdf_pages
    from doc2md.errors import InvalidOptions
    first, second = two_records(tmp_path)
    store = PageCheckpointStore(tmp_path / "pages")
    execution = Execution(workers=1, window_pages=2, page_store=store, resume=True)
    # No digest given: the engine hashes the file itself, so two documents never share a key.
    one = convert_pdf_pages(first, "first.pdf", ConvertOptions(), execution)
    one.keep()
    two = convert_pdf_pages(second, "second.pdf", ConvertOptions(), execution)
    text = two.text()
    assert "Other record body 1." in text and "Synthetic visit note" not in text
    assert text == doc2md.convert(second, execution=Execution(workers=1)).markdown
    two.release()
    assert len(store.keys()) == 1  # the first document's checkpoints are still its own

    # A digest that does not match the document is refused before any checkpoint is read.
    wrong = hashlib.sha256(first.read_bytes()).hexdigest()
    with pytest.raises(InvalidOptions):
        convert_pdf_pages(second, "second.pdf", ConvertOptions(), execution, source_sha256=wrong)
    with pytest.raises(InvalidOptions):
        convert_pdf_pages(second, "second.pdf", ConvertOptions(), execution, source_sha256="not-a-digest")
    right = hashlib.sha256(second.read_bytes()).hexdigest()
    again = convert_pdf_pages(second, "second.pdf", ConvertOptions(), execution, source_sha256=right)
    assert again.text() == text
    again.release()

    # A checkpoint folder recorded for another source is not reused even under a colliding key.
    resumed = convert_pdf_pages(first, "first.pdf", ConvertOptions(), execution)
    key = resumed.run.key
    resumed.keep()
    run = store.open(key)
    manifest = run.read_json("manifest.json")
    run.write_json("manifest.json", dict(manifest, source_sha256=right))
    run.close()
    fresh = convert_pdf_pages(first, "first.pdf", ConvertOptions(), execution)
    assert fresh.text() == doc2md.convert(first, execution=Execution(workers=1)).markdown
    assert fresh.run.read_json("manifest.json")["source_sha256"] == hashlib.sha256(first.read_bytes()).hexdigest()
    fresh.release()


# -- PR #12 review follow-ups: checkpoint cleanup races and failed-window retry -----

def test_discard_never_deletes_a_second_conversions_windows(tmp_path, monkeypatch):
    from doc2md.engine import store as store_module
    from doc2md.engine.model import PageResult
    store = PageCheckpointStore(tmp_path / "pages")
    key = "e" * 64
    first = store.open(key)
    first.lock(wait=False)
    first.write_json("manifest.json", {"page_count": 1})
    second = {}
    real_remove = store_module._remove_tree

    def interleaved(fd_parent, name):
        # A second conversion of the same key arrives while the first is cleaning up.
        run = store.open(key)
        try:
            run.lock(wait=False)
        except OSError:
            second["refused"] = True
            run.close()
        else:
            run.save_window(1, 1, [PageResult(number=1, status="ok", engine="pymupdf", text="second")], [], "pymupdf")
            second["run"] = run
        return real_remove(fd_parent, name)

    monkeypatch.setattr(store_module, "_remove_tree", interleaved)
    first.discard()
    monkeypatch.setattr(store_module, "_remove_tree", real_remove)
    if "run" in second:  # it got the lock: its windows must have survived
        assert second["run"].load_window(second["run"].window_name(1, 1)) is not None
    else:
        assert second["refused"]
    # Afterwards the key opens cleanly, and a lock on a removed folder is reported as stale.
    run = store.open(key)
    run.lock(wait=False)
    run.discard()
    assert not store.exists(key)
    ghost = store.open(key)
    if os.name == "nt":
        assert not store_module._remove_tree(store._pin(), key)  # held directory blocks removal
        ghost.close()
        assert store_module._remove_tree(store._pin(), key)
        return
    store_module._remove_tree(store._pin(), key)
    with pytest.raises(store_module.StaleCheckpoint):
        ghost.lock(wait=False)
    ghost.close()


def test_cleanup_tolerates_entries_that_vanish(tmp_path, monkeypatch):
    from doc2md.engine import store as store_module
    store = PageCheckpointStore(tmp_path / "pages")
    run = store.open("f" * 64)
    run.lock(wait=False)
    run.write_json("manifest.json", {})
    real_listdir = os.listdir
    # exFAT: unlinking .lock also removes its AppleDouble sidecar, listed a moment earlier.
    monkeypatch.setattr(store_module.os, "listdir",
                        lambda fd: [*real_listdir(fd), "._.lock"] if isinstance(fd, int) else real_listdir(fd))
    run.discard()
    monkeypatch.setattr(store_module.os, "listdir", real_listdir)
    assert not store.exists("f" * 64)


def test_resume_retries_windows_with_failed_pages(tmp_path, monkeypatch):
    path = record_pdf(tmp_path / "mixed.pdf", 6, scans={2, 5})
    broken = fake_ocr("mixed.pdf", {5})
    broken.table[("mixed.pdf", 2)] = None   # OCR unavailable for page 2
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", broken)
    execution = Execution(workers=1, window_pages=2, page_store=PageCheckpointStore(tmp_path / "pages"),
                          resume=True)
    first = doc2md.convert(path, execution=execution)
    assert first.failed_pages == [2]
    first.body.keep()   # not published: a rerun resumes
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", fake_ocr("mixed.pdf", {2, 5}))
    events = []
    second = doc2md.convert(path, execution=execution, progress=events.append)
    assert second.failed_pages == [] and "Scanned page 2 intake form" in second.markdown
    assert any(e.message == "Resumed: 4 pages from checkpoints" for e in events)
    second.release()


# -- PR #12 review follow-up: Bates false positives ----------------------------------

@pytest.mark.parametrize("footer", ["MRN12345678", "NPI1234567890", "DOB01011980", "ACCT-12345678",
                                    "MRN-SYN 0012345", "Claim CLAIM-00123456"])
def test_record_numbers_are_not_bates_labels(footer):
    from doc2md.engine.pdf_engines import find_bates
    assert find_bates(f"Visit note.\n{footer}") is None


def test_bates_labels_must_form_one_rising_series():
    from doc2md.engine.pdf_engines import consistent_bates, find_bates
    assert find_bates("Note.\nSYN0000012") == "SYN0000012"
    assert find_bates("Note.\nSMITH-MED 000123") == "SMITH-MED000123"
    labels = {1: "SYN0000001", 2: "SYN0000002", 3: "XYZ0000009", 4: "SYN0000003", 5: "SYN0000004"}
    assert consistent_bates(labels, 5) == {1: "SYN0000001", 2: "SYN0000002", 4: "SYN0000003", 5: "SYN0000004"}
    falling = {1: "SYN0000009", 2: "SYN0000002", 3: "SYN0000003"}
    assert consistent_bates(falling, 3) == {2: "SYN0000002", 3: "SYN0000003"}
    assert consistent_bates({7: "ABC1234567"}, 20) == {}          # a lone match proves nothing
    assert consistent_bates({1: "ABC1234567"}, 1) == {1: "ABC1234567"}


def test_index_bates_ranges_ignore_stray_record_numbers(tmp_path):
    from doc2md.export import publish_volumes
    path = tmp_path / "record.pdf"
    with pymupdf.open() as pdf:
        for i in range(1, 7):
            page = pdf.new_page(width=420, height=560)
            page.insert_text((36, 110), f"Synthetic visit note {i}.", fontsize=11)
            # Pages 1-3 carry record numbers and one stray label; 4-6 carry Bates stamps.
            footer = {1: "MRN12345671", 2: "XREF0012345", 3: "NPI1234567893"}.get(i, f"SYN{i:07d}")
            page.insert_text((300, 540), footer, fontsize=9)
        pdf.save(path)
    result = engine(path, 2)
    out = tmp_path / "out"
    out.mkdir()
    index = publish_volumes(path, out / "record.md", result.body, 3)["index"].read_text()
    assert "| 1 | record.vol01.md | 1–3 | 3 | — |" in index
    assert "| 2 | record.vol02.md | 4–6 | 3 | SYN0000004–SYN0000006 |" in index
    result.release()


# -- PR #12 review follow-up: OCR temporaries stay private --------------------------

@pytest.mark.skipif(not __import__("shutil").which("tesseract"), reason="needs a local Tesseract")
def test_page_worker_ocr_temporaries_never_reach_the_system_temp_folder(tmp_path):
    path = record_pdf(tmp_path / "scans.pdf", 16, scans=set(range(1, 17)))
    data, system = tmp_path / "data", tmp_path / "system-tmp"
    system.mkdir()
    env = dict(os.environ, DOC2MD_DATA_DIR=str(data), TMPDIR=str(system))
    pages = data / "checkpoints" / "pages"
    cmd = [sys.executable, "-m", "doc2md", "convert", str(path), "-o", str(tmp_path / "out.md"),
           "--window-pages", "1", "--workers", "2"]
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    seen, deadline = set(), time.monotonic() + 120
    while time.monotonic() < deadline and len(list(pages.glob("*/w*.json"))) < 4:
        seen.update(p.name for p in system.rglob("*"))
        time.sleep(.01)
    scratch = list(pages.glob(".scratch-*"))
    proc.kill()   # killed mid-OCR: no cleanup runs
    proc.wait()
    seen.update(p.name for p in system.rglob("*"))
    # Only the CLI's private source copy (a 0700 doc2md-* folder, as in 3.0) uses the
    # system temp folder; every OCR temporary goes to the private scratch folder.
    assert not [name for name in seen if not (name.startswith("doc2md-") or name == "scans.pdf")], seen
    assert len(scratch) == 1 and private_mode(scratch[0]) == 0o700
    time.sleep(1)   # let the orphaned workers notice and exit
    done = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr
    assert "SCANNED PAGE 16" in (tmp_path / "out.md").read_text()
    seen.update(p.name for p in system.rglob("*"))
    assert not [name for name in seen if not (name.startswith("doc2md-") or name == "scans.pdf")], seen
    assert not list(pages.glob(".scratch-*"))   # the abandoned scratch was swept


# -- PR #12 review follow-up: one worker budget for CLI, MCP and web --------------

def test_default_workers_fit_memory(monkeypatch):
    import types
    import psutil
    from doc2md.engine import slots
    monkeypatch.delenv("DOC2MD_PAGE_WORKERS", raising=False)
    monkeypatch.delenv("DOC2MD_MEMORY_GB", raising=False)
    monkeypatch.setattr(slots.os, "cpu_count", lambda: 10)
    for gigabytes, expected in ((16, 4), (24, 6), (64, 8), (4, 1)):
        monkeypatch.setattr(psutil, "virtual_memory", lambda g=gigabytes: types.SimpleNamespace(total=g << 30))
        assert slots.default_workers() == expected, gigabytes
    monkeypatch.setenv("DOC2MD_PAGE_WORKERS", "7")
    assert slots.default_workers() == 7


def test_front_ends_share_one_slot_folder(tmp_path):
    import argparse
    from doc2md import cli
    from doc2md.config import DATA_DIR
    from doc2md.engine.slots import shared_slots
    args = argparse.Namespace(window_pages=32, workers=None, no_checkpoint=True, file=str(tmp_path / "a.pdf"),
                              resume=True)
    assert cli._execution(args).slots.folder == shared_slots().folder == str(DATA_DIR / "page-slots")
    source = Path(__file__).resolve().parents[1]
    assert "shared_slots(" in (source / "app.py").read_text()
    assert "shared_slots(" in (source / "src/doc2md/mcp_documents.py").read_text()


def test_pool_reserves_its_budget_before_spawning(tmp_path):
    from doc2md.engine.run import _Runner
    from doc2md.engine.slots import SlotPool
    pool = SlotPool(tmp_path / "slots", 3)
    others = [pool.acquire(), pool.acquire()]   # another conversion holds two of three
    runner = _Runner(Execution(workers=3, slots=pool), None, tasks=20)
    runner._start_pool()
    try:
        assert runner.workers == 1 and len(runner.held) == 1
    finally:
        runner.close()
    for fd in others:
        SlotPool.release(fd)
    held = pool.reserve(3)
    assert len(held) == 3   # everything was released
    for fd in held:
        SlotPool.release(fd)


def test_estimate_uses_the_planned_worker_count(tmp_path):
    report = doc2md.inspect(record_pdf(tmp_path / "long.pdf", 97, headings=False))
    assert report.estimate(workers=8)["workers"] == 4   # 97 pages make four 32-page windows
    assert report.estimate(workers=8, window_pages=8)["workers"] == 8
    short = doc2md.inspect(record_pdf(tmp_path / "short.pdf", 40, headings=False))
    assert short.estimate(workers=8)["workers"] == 1    # two windows run in this process


# -- PR #12 re-review: failed OCR preflight is retried on resume; no slot deadlock ---------------

def faint_pdf(path, readable):
    """A text cover, then a faint raster (gray 245 on white): readable text, or a bare speck."""
    from PIL import Image, ImageDraw, ImageFont
    image = Image.new("L", (1600, 400), 255)
    draw = ImageDraw.Draw(image)
    if readable:
        draw.text((60, 120), "FAINT INTAKE NOTE", fill=245, font=ImageFont.load_default(size=90))
    else:
        draw.rectangle((700, 180, 706, 186), fill=246)
    stream = io.BytesIO()
    image.save(stream, "PNG")
    with pymupdf.open() as pdf:
        cover = pdf.new_page(width=420, height=560)
        cover.insert_text((36, 80), "Synthetic intake cover", fontsize=16)
        for line in range(6):
            cover.insert_text((36, 120 + 18 * line), f"Cover line {line} for a synthetic record.", fontsize=11)
        pdf.new_page(width=420, height=560).insert_image(pymupdf.Rect(20, 100, 400, 195), stream=stream.getvalue())
        pdf.save(path)
    return path


@pytest.mark.skipif(not __import__("shutil").which("tesseract"), reason="needs local Tesseract")
@pytest.mark.parametrize("readable", [True, False], ids=["faint-text", "faint-blank"])
def test_resume_retries_failed_ocr_preflight_once_tesseract_is_back(tmp_path, monkeypatch, readable):
    import pytesseract
    from doc2md.engine.store import RunFolder
    path = faint_pdf(tmp_path / "fax.pdf", readable)
    assert [core.DocumentConverter()._page_kind(p) for p in pymupdf.open(path)] == ["text", "faint"]
    fresh = doc2md.convert(path, execution=Execution(workers=1))
    store = PageCheckpointStore(tmp_path / "pages")
    execution = Execution(workers=1, window_pages=1, page_store=store)

    # Tesseract off the PATH; the conversion is killed once window 1 is saved.
    monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", str(tmp_path / "no-tesseract"))
    real_save = RunFolder.save_window

    def killed_after_first(self, *args, **kwargs):
        real_save(self, *args, **kwargs)
        raise KeyboardInterrupt   # like SIGKILL: window 1 and the preflight are on disk
    monkeypatch.setattr(RunFolder, "save_window", killed_after_first)
    with pytest.raises(KeyboardInterrupt):
        doc2md.convert(path, execution=execution)
    (key,) = store.keys()
    manifest = json.loads((tmp_path / "pages" / key / "manifest.json").read_text())
    assert manifest["preflight"]["2"][1] == "TesseractNotFoundError"

    # Tesseract restored: the resume equals a fresh run.
    monkeypatch.setattr(RunFolder, "save_window", real_save)
    monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "tesseract")
    resumed = doc2md.convert(path, execution=execution)
    assert resumed.markdown == fresh.markdown
    assert resumed.failed_pages == fresh.failed_pages == []
    assert resumed.blank_pages == fresh.blank_pages == ([] if readable else [2])
    assert ("FAINT INTAKE NOTE" in resumed.markdown) is readable
    resumed.release()


def test_a_runner_holding_one_slot_never_waits_for_another(tmp_path):
    """Two conversions that each reserved one slot must not wait on each other for a second:
    here this test holds the other slot, as the second process did in the review's repro."""
    from doc2md import CancelToken
    from doc2md.engine.slots import SlotPool
    path = record_pdf(tmp_path / "long.pdf", 70, headings=False, bates=False)
    pool = SlotPool(tmp_path / "slots", 2)
    other = pool.acquire()                       # the other conversion's slot
    token, done = CancelToken(), {}

    def convert():
        try:
            done["result"] = doc2md.convert(path, cancel=token, execution=Execution(
                workers=4, window_pages=1, slots=pool, quiet_workers=True))
        except BaseException as error:   # noqa: BLE001 - reported below
            done["error"] = error
    worker = threading.Thread(target=convert)
    worker.start()
    worker.join(180)
    if worker.is_alive():
        token.cancel()
        worker.join(60)
        pytest.fail("the conversion waited for a second slot while holding one")
    SlotPool.release(other)
    assert "error" not in done, done.get("error")
    assert done["result"].markdown == doc2md.convert(path, execution=Execution(workers=1)).markdown


# -- PR #12 review 4: OCR under a /tmp/ data folder; failed forced OCR is retried on resume -------

def _tmp_alias_dir():
    """A fresh folder under the literal ``/tmp/`` path (not ``/private/tmp``), as a user may set."""
    import tempfile
    return Path(tempfile.mkdtemp(prefix="d2m-r4-", dir=None if os.name == "nt" else "/tmp"))


@pytest.mark.skipif(sys.platform != "darwin" or not __import__("shutil").which("tesseract"),
                    reason="needs macOS (Leptonica's /tmp/ rewrite) and a local Tesseract")
def test_default_parallel_ocr_works_with_a_tmp_data_folder(tmp_path):
    import shutil
    path = record_pdf(tmp_path / "scans.pdf", 65, scans={1, 33, 65})
    data = _tmp_alias_dir()
    try:
        env = dict(os.environ, DOC2MD_DATA_DIR=str(data))
        env.pop("DOC2MD_PAGE_WORKERS", None)
        out = tmp_path / "out.md"
        done = subprocess.run([sys.executable, "-m", "doc2md", "convert", str(path), "-o", str(out)],
                              env=env, capture_output=True, text=True, timeout=600)
        assert done.returncode == 0, done.stderr
        text = out.read_text()
        for number in (1, 33, 65):
            assert f"SCANNED PAGE {number}" in text, number
        assert "extraction failed" not in text
    finally:
        shutil.rmtree(data, ignore_errors=True)


@pytest.mark.skipif(not __import__("shutil").which("tesseract"), reason="needs a local Tesseract")
def test_single_process_ocr_works_with_a_tmp_temp_folder(tmp_path, monkeypatch):
    import shutil
    import tempfile
    path = record_pdf(tmp_path / "scan.pdf", 1, scans={1})
    alias = _tmp_alias_dir()
    try:
        monkeypatch.setattr(tempfile, "tempdir", str(alias))
        result = doc2md.convert(path, execution=Execution(workers=1))
        assert "SCANNED PAGE 1" in result.markdown and result.failed_pages == []
        result.release()
    finally:
        shutil.rmtree(alias, ignore_errors=True)


def test_unreadable_tesseract_stderr_is_an_ocr_failure_for_that_page(tmp_path, monkeypatch):
    import pytesseract
    from doc2md.errors import OcrFailed

    def binary_stderr(*args, **kwargs):
        b"\x89PNG".decode("utf-8")   # what pytesseract's get_errors does with binary stderr
    monkeypatch.setattr(pytesseract, "image_to_string", binary_stderr)
    path = record_pdf(tmp_path / "scan.pdf", 2, scans={2})
    reader = core.DocumentConverter()
    with pymupdf.open(path) as pdf:
        with pytest.raises(OcrFailed):
            reader.ocr_page(pdf[1])
        assert reader._try_ocr(pdf[1]) == ("", "OcrFailed")
    result = doc2md.convert(path, execution=Execution(workers=1))
    assert result.failed_pages == [2] and "Section 1" in result.markdown
    result.release()


@pytest.mark.skipif(not __import__("shutil").which("tesseract"), reason="needs a local Tesseract")
def test_resume_retries_forced_ocr_that_failed_behind_usable_text(tmp_path, monkeypatch):
    path = record_pdf(tmp_path / "text.pdf", 6)
    options = ConvertOptions(force_ocr=True)
    fresh = doc2md.convert(path, options, execution=Execution(workers=1))
    store = PageCheckpointStore(tmp_path / "pages")
    execution = Execution(workers=2, window_pages=2, page_store=store)

    # Tesseract absent (the page workers inherit PATH): every page falls back to its text layer.
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    first = doc2md.convert(path, options, execution=execution)
    assert first.failed_pages == [] and first.markdown != fresh.markdown
    first.body.keep()   # not published: the checkpoints stay for a resume
    (key,) = store.keys()
    saved = json.loads((tmp_path / "pages" / key / "w000001-000002.json").read_text())

    # Tesseract restored: the resume must redo those pages and equal a fresh run.
    monkeypatch.undo()
    resumed = doc2md.convert(path, options, execution=execution)
    assert resumed.markdown == fresh.markdown   # b09eb9a: the text-layer fallback, reused
    assert not [w for w in resumed.warnings if "local OCR failed" in w]
    assert all(page.get("r") is True for page in saved["pages"])   # the persisted retry flag
    resumed.release()
    fresh.release()


def test_older_checkpoints_with_an_ocr_error_are_retried():
    from doc2md.engine.model import PageResult
    old = {"n": 3, "s": "ok", "e": "pymupdf", "t": "text layer", "k": "text",
           "w": ["Page 3: local OCR failed (TesseractNotFoundError)."]}
    assert PageResult.from_json(old).retry
    assert not PageResult.from_json(dict(old, w=[])).retry


@pytest.mark.parametrize("text", [
    "The treating physician recommended conservative care (Ex. C, LMDS-000654).",
    "Plaintiff testified that the pain began after the collision (Ex. C, LMDS-000783). ",
    "Please see the record at LMDS-000441. Sincerely,",
    "As reflected at LMDS-000441, the patient declined surgery.",
    "[LMDS-000441]",
    "Specimen ID S2025000101",
])
def test_bates_cited_in_text_is_not_a_stamp(text):
    from doc2md.engine.pdf_engines import find_bates
    assert find_bates(f"Body text.\n{text}") is None


@pytest.mark.parametrize("line,label", [
    ("LMDS-000003", "LMDS-000003"),
    ("CONFIDENTIAL - SUBJECT TO PROTECTIVE ORDER LMDS-000003", "LMDS-000003"),
    ("Page 3 of 10   LMDS-000003", "LMDS-000003"),
    ("Highly Confidential - Attorneys' Eyes Only   DEF_00000041", "DEF_00000041"),
    ("Produced by Defendant   MERCY-HOSP-000041", "MERCY-HOSP-000041"),
    ("SMITH-MED 000123", "SMITH-MED000123"),
])
def test_stamp_lines_with_page_numbers_and_legends(line, label):
    from doc2md.engine.pdf_engines import find_bates
    assert find_bates(f"Body text of the record.\n{line}") == label
