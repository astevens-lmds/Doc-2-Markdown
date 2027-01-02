"""The core API writes nothing (PR #9 review, high 8).

convert() must not create the data folder, persist checkpoints or leave
staging files, including when a local AI cleanup is cancelled. Checkpoints go
only to a caller-owned store; the legacy file store stages privately.
"""
import dataclasses
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.private_access import private_mode

import doc2md
import pdf_to_markdown as core
from doc2md import checkpoints
from doc2md.lab import synthetic

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def fake_ocr(monkeypatch):
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", synthetic.FakeOcr())


@pytest.fixture
def local_ai(monkeypatch):
    """A loopback 'local' model that answers without a server."""
    monkeypatch.setattr(core, "verify_local_model", Mock())
    calls = []

    def complete(self, prompt, model, image=None):
        calls.append(model)
        return {"content": f"cleaned chunk {len(calls)}", "input_tokens": 3, "output_tokens": 2}
    monkeypatch.setattr(core.OpenRouterClient, "_complete", complete)
    return calls


def tree(*roots):
    return {root: sorted(str(p) for p in Path(root).rglob("*")) if Path(root).exists() else None
            for root in roots}


def long_pdf(folder):
    """A text PDF long enough to split into several AI chunks."""
    import pymupdf
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "long.pdf"
    doc = pymupdf.open()
    for page_number in range(12):
        page = doc.new_page()
        text = " ".join(f"Synthetic paragraph {page_number}-{n} about routine scheduling." for n in range(60))
        page.insert_textbox(pymupdf.Rect(36, 36, 576, 756), text, fontsize=7)
    doc.save(path)
    return path


def test_plain_conversion_creates_no_data_folder(tmp_path):
    source = synthetic.build(synthetic.BY_NAME["note_txt"], tmp_path / "in")
    data = tmp_path / "absent-data"
    env = dict(os.environ, DOC2MD_DATA_DIR=str(data))
    code = f"import doc2md; doc2md.convert({str(source)!r})"
    subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, check=True)
    assert not data.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["in"]


def test_cancelled_ai_conversion_leaves_the_filesystem_untouched(tmp_path, monkeypatch, local_ai):
    source = long_pdf(tmp_path / "in")
    work = tmp_path / "cwd"
    work.mkdir()
    monkeypatch.chdir(work)
    private_tmp = tmp_path / "systmp"  # tempfile's folder, watched without other processes' noise
    private_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(private_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(private_tmp))
    watched = (tmp_path, core.DATA_DIR)
    before = tree(*watched)
    token = doc2md.CancelToken()

    def progress(event):
        if event.message.startswith("AI chunk 2/"):
            token.cancel()
    options = doc2md.ConvertOptions(ai=doc2md.AiOptions(model="llama-local"))
    with pytest.raises(doc2md.Cancelled):
        doc2md.convert(source, options, progress=progress, cancel=token)
    assert local_ai == ["llama-local"]  # stopped after the first chunk
    # No exceptions: with ORT_DISABLE_TELEMETRY=1 onnxruntime writes no
    # $TMPDIR/.ses session marker either.
    assert tree(*watched) == before


def test_checkpoints_go_only_to_a_caller_owned_store(tmp_path, monkeypatch, local_ai):
    source = long_pdf(tmp_path / "in")
    monkeypatch.chdir(tmp_path)
    before = tree(tmp_path)
    store = checkpoints.MemoryCheckpointStore()
    token = doc2md.CancelToken()

    def progress(event):
        if event.message.startswith("AI chunk 2/"):
            token.cancel()
    options = doc2md.ConvertOptions(ai=doc2md.AiOptions(model="llama-local"), checkpoint_store=store)
    with pytest.raises(doc2md.Cancelled):
        doc2md.convert(source, options, progress=progress, cancel=token)
    assert store.saves == 1 and store.state["parts"] == ["cleaned chunk 1"]
    assert tree(tmp_path) == before

    # Resuming from the store skips the completed chunk.
    result = doc2md.convert(source, options)
    total = store.state["total_chunks"]
    assert total > 2 and store.state["chunk_index"] == total
    assert "cleaned chunk 1" in result.markdown and len(local_ai) == total  # chunk 1 ran once
    assert tree(tmp_path) == before
    assert doc2md.ConvertOptions(checkpoint_store=store).to_dict()["checkpoint_store"] == "MemoryCheckpointStore"


def test_file_store_stages_privately_and_never_follows_links(tmp_path):
    folder = tmp_path / "job"
    from doc2md import _safe_files
    _safe_files.mkdir(folder, 0o700)
    outside = tmp_path / "outside.txt"
    outside.write_text("unrelated file")
    # v2 staged at the fixed name checkpoint.json.tmp, which followed this link.
    (folder / "checkpoint.json.tmp").symlink_to(outside)
    store = checkpoints.FileCheckpointStore(folder)
    store.save({"parts": ["private text"]})
    assert outside.read_text() == "unrelated file"
    assert private_mode((folder / "checkpoint.json")) == 0o600
    assert store.load() == {"parts": ["private text"]}
    assert sorted(p.name for p in folder.iterdir()) == ["checkpoint.json", "checkpoint.json.tmp"]

    # A link planted at checkpoint.json is replaced, not written through, and
    # never read as a checkpoint.
    (folder / "checkpoint.json").unlink()
    (folder / "checkpoint.json").symlink_to(outside)
    assert store.load() is None
    store.save({"parts": ["again"]})
    assert outside.read_text() == "unrelated file"
    assert not (folder / "checkpoint.json").is_symlink()

    # A missing folder is created private, on first save only.
    fresh = checkpoints.FileCheckpointStore(tmp_path / "later" / "job")
    assert fresh.load() is None and not (tmp_path / "later").exists()
    fresh.save({"parts": ["x"]})
    assert private_mode((tmp_path / "later" / "job")) == 0o700


def test_legacy_checkpoint_dir_keeps_the_v2_layout(tmp_path, local_ai):
    converter = core.DocumentConverter()
    client = core.LocalClient()
    parts, _, _ = converter._run_ai_chunks(["one", "two"], client, "m", checkpoint_dir=tmp_path / "job")
    state = json.loads((tmp_path / "job" / "checkpoint.json").read_text())
    assert state["chunk_index"] == 2 and state["parts"] == parts
    assert sorted(p.name for p in (tmp_path / "job").iterdir()) == ["checkpoint.json"]
    legacy = doc2md.ConvertOptions.from_legacy(checkpoint_dir=tmp_path / "job")
    assert isinstance(legacy.checkpoint_store, checkpoints.FileCheckpointStore)


# --- PR #9 re-review, high 8: the legacy adapter and the file store -----------------

def test_empty_legacy_checkpoint_dir_is_disabled_not_the_working_directory(tmp_path, monkeypatch, local_ai):
    source = long_pdf(tmp_path / "in")
    work = tmp_path / "cwd"
    work.mkdir()
    monkeypatch.chdir(work)
    legacy = doc2md.ConvertOptions.from_legacy(checkpoint_dir="")
    assert legacy.checkpoint_store is None
    doc2md.convert(source, dataclasses.replace(legacy, ai=doc2md.AiOptions(model="llama-local")))
    assert list(work.iterdir()) == []
    # The store itself refuses an empty folder name.
    for empty in ("", "  "):
        with pytest.raises(ValueError):
            checkpoints.FileCheckpointStore(empty)
    converter = core.DocumentConverter()
    converter._run_ai_chunks(["one", "two"], core.LocalClient(), "m", checkpoint_dir="")
    assert list(work.iterdir()) == []


def test_file_store_refuses_a_linked_folder(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "job").symlink_to(elsewhere, target_is_directory=True)
    store = checkpoints.FileCheckpointStore(tmp_path / "job")
    with pytest.raises(ValueError):
        store.save({"parts": ["private text"]})
    assert list(elsewhere.iterdir()) == []
    (elsewhere / "checkpoint.json").write_text(json.dumps({"parts": ["planted"]}))
    assert store.load() is None


def test_file_store_pins_its_folder(tmp_path):
    folder = tmp_path / "job"
    store = checkpoints.FileCheckpointStore(folder)
    store.save({"parts": ["first"]})
    # The folder is swapped for a link after the store pinned it.
    if os.name == "nt":
        with pytest.raises(PermissionError):
            folder.rename(tmp_path / "job-original")
        store.save({"parts": ["second"]})
        assert store.load() == {"parts": ["second"]}
        store.close()
        return
    folder.rename(tmp_path / "job-original")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    folder.symlink_to(elsewhere, target_is_directory=True)
    store.save({"parts": ["second"]})
    assert list(elsewhere.iterdir()) == []
    assert json.loads((tmp_path / "job-original" / "checkpoint.json").read_text()) == {"parts": ["second"]}
    assert store.load() == {"parts": ["second"]}
    store.close()


def test_file_store_refuses_a_shared_folder(tmp_path):
    folder = tmp_path / "job"
    folder.mkdir()
    os.chmod(folder, 0o777)
    with pytest.raises(ValueError):
        checkpoints.FileCheckpointStore(folder).save({"parts": ["x"]})
    assert list(folder.iterdir()) == []


# --- PR #9 re-review, medium 11 and follow-up: cancellation and checkpoint snapshots -

@pytest.mark.parametrize("kind", ["pdf", "epub"])
def test_cancel_from_a_chunk_start_callback_runs_no_chunk(tmp_path, local_ai, kind):
    if kind == "pdf":
        source = long_pdf(tmp_path / "in")
    else:
        from tests.test_core_errors import long_epub
        source = long_epub(tmp_path / "manual.epub")
    token = doc2md.CancelToken()

    def progress(event):
        if event.message.startswith("AI chunk 1/"):
            token.cancel()
    options = doc2md.ConvertOptions(ai=doc2md.AiOptions(model="llama-local"))
    with pytest.raises(doc2md.Cancelled):
        doc2md.convert(source, options, progress=progress, cancel=token)
    assert local_ai == []


def test_checkpoint_stores_receive_a_snapshot_of_the_parts(tmp_path, local_ai):
    class Keeping:
        def __init__(self):
            self.states = []

        def load(self):
            return None

        def save(self, state):
            self.states.append(state)  # keeps the object, copies nothing
    store = Keeping()
    converter = core.DocumentConverter()
    converter._run_ai_chunks(["one", "two", "three"], core.LocalClient(), "m", checkpoint_store=store)
    assert [len(state["parts"]) for state in store.states] == [1, 2, 3]
    assert [state["chunk_index"] for state in store.states] == [1, 2, 3]
