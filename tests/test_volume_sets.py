"""Split volumes are published as one set: never a mixed set presented as complete.

Synthetic records only. A publish is killed (``os._exit``, no cleanup, like
SIGKILL) after its Nth filesystem step (rename, link or no-replace rename); whatever is left must be the old complete
set, the new complete set, or a set whose index is clearly marked incomplete.
"""
import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pymupdf
import pytest

from doc2md.batch import read_manifest, record_exports
from doc2md.export import publish_volumes, verify_volume_set

ROOT = Path(__file__).resolve().parents[1]


def note_pdf(path, pages, word):
    """``pages`` text pages whose notes say ``word``; Bates labels stay SYN0000001..."""
    with pymupdf.open() as pdf:
        for i in range(1, pages + 1):
            page = pdf.new_page(width=420, height=560)
            page.insert_text((36, 60), f"Section {i}", fontsize=16)
            for line in range(4):
                page.insert_text((36, 110 + 18 * line), f"{word} visit note {i}.{line} for a synthetic record.",
                                 fontsize=11)
            page.insert_text((300, 540), f"SYN{i:07d}", fontsize=9)
        pdf.save(path)
    return path


PUBLISH = textwrap.dedent("""
    import os, sys
    from pathlib import Path
    import doc2md
    from doc2md import Execution
    from doc2md.batch import read_manifest, record_exports
    from doc2md import export

    source, target, split, kill_after = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
    result = doc2md.convert(source, execution=Execution(workers=1))
    count = [0]

    def counted(call):
        def step(*args, **kwargs):
            value = call(*args, **kwargs)
            count[0] += 1
            if count[0] == kill_after:
                os._exit(9)  # like SIGKILL: no cleanup, no finally blocks
            return value
        return step
    os.link, os.rename = counted(os.link), counted(os.rename)
    export._rename_noreplace = counted(export._rename_noreplace)
    published = export.publish_volumes(source, target, result.body, split, overwrite=True,
                                       manifest=read_manifest(target.parent))
    record_exports(target.parent, published["digests"])
""")


def publish(source, target, split, kill_after=0):
    code = subprocess.run([sys.executable, "-c", PUBLISH, str(source), str(target), str(split), str(kill_after)],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    return code.returncode, code.stderr


def generation(path):
    text = path.read_text()
    return "new" if "Revised visit note" in text else "old" if "Original visit note" in text else "?"


def volumes_on_disk(folder, stem="record"):
    return sorted(p for p in folder.iterdir() if re.fullmatch(rf"{stem}\.vol\d+\.md", p.name))


def assert_never_mixed(folder):
    """The reader's view: complete means one generation, every listed volume present and unmodified."""
    index = folder / "record.index.md"
    state = verify_volume_set(index)
    if state["state"] == "complete":
        listed = [folder / name for name in state["volumes"]]
        assert {generation(p) for p in listed} in ({"old"}, {"new"}), state
        assert len(listed) == state["count"]
        return state
    # Anything else must be marked so a person opening the index sees it too.
    if index.exists():
        assert "INCOMPLETE" in index.read_text()
    return state


@pytest.mark.parametrize("kill_after", range(1, 13))
def test_interrupted_overwrite_never_leaves_a_mixed_set_marked_complete(tmp_path, kill_after):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 7, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")
    assert [generation(p) for p in volumes_on_disk(out)] == ["old"] * 4
    assert verify_volume_set(out / "record.index.md")["state"] == "complete"

    note_pdf(source, 7, "Revised")  # same name, same Bates labels, new text on every page
    code, _ = publish(source, out / "record.md", 2, kill_after)
    assert code == 9
    state = assert_never_mixed(out)
    if 2 < kill_after < 10:  # the reviewer's case: killed after a volume was replaced
        assert state["state"] != "complete"

    # A rerun with --overwrite finishes the interrupted publish.
    assert publish(source, out / "record.md", 2) == (0, "")
    state = verify_volume_set(out / "record.index.md")
    assert state["state"] == "complete" and not state["problems"]
    assert [generation(p) for p in volumes_on_disk(out)] == ["new"] * 4
    assert "ok 7, blank 0, failed 0" in (out / "record.index.md").read_text()
    assert not [p for p in out.iterdir() if p.name.startswith(".doc2md-stage-")]  # swept


def test_readers_detect_a_replaced_or_missing_volume(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 5, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")
    index = out / "record.index.md"
    assert verify_volume_set(index)["state"] == "complete"
    assert verify_volume_set(out / "record.vol02.md")["state"] == "complete"  # a volume finds its index
    (out / "record.vol02.md").write_text("edited\n")
    state = verify_volume_set(index)
    assert state["state"] == "incomplete" and "record.vol02.md" in " ".join(state["problems"])
    assert verify_volume_set(out / "record.vol02.md")["state"] == "incomplete"
    (out / "record.vol03.md").unlink()
    assert "record.vol03.md" in " ".join(verify_volume_set(index)["problems"])
    index.write_text(index.read_text().replace("ok 5", "ok 6"))  # an edited index proves nothing
    assert verify_volume_set(index)["state"] == "unverified"
    index.unlink()
    assert verify_volume_set(out / "record.vol01.md") == {
        "state": "unverified", "count": 0, "volumes": [], "problems": ["record.index.md: index missing"]}
    assert verify_volume_set(out / "notes.md")["state"] == "none"


def test_resplit_removes_only_unmodified_stale_volumes(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 9, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")
    assert len(volumes_on_disk(out)) == 5
    assert publish(source, out / "record.md", 4) == (0, "")  # five volumes become three
    assert [p.name for p in volumes_on_disk(out)] == ["record.vol01.md", "record.vol02.md", "record.vol03.md"]
    assert verify_volume_set(out / "record.index.md")["count"] == 3

    assert publish(source, out / "record.md", 2) == (0, "")  # back to five
    (out / "record.vol05.md").write_text("my notes\n")       # the user edits a volume
    assert publish(source, out / "record.md", 3) == (0, "")  # three volumes
    names = [p.name for p in volumes_on_disk(out)]
    assert "record.vol04.md" not in names                     # unmodified export: removed
    assert (out / "record.vol05.md").read_text() == "my notes\n"  # edited: kept
    assert verify_volume_set(out / "record.index.md")["state"] == "complete"


def test_volume_set_refuses_user_files_and_links(tmp_path):
    import doc2md
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    result = doc2md.convert(source, execution=doc2md.Execution(workers=1))
    (out / "record.vol02.md").write_text("mine\n")
    with pytest.raises(FileExistsError):
        publish_volumes(source, out / "record.md", result.body, 2)
    with pytest.raises(FileExistsError):  # not an export: never replaced, even with overwrite
        publish_volumes(source, out / "record.md", result.body, 2, overwrite=True, manifest=read_manifest(out))
    assert (out / "record.vol02.md").read_text() == "mine\n"
    assert sorted(p.name for p in out.iterdir()) == ["record.vol02.md"]  # nothing half-published
    (out / "record.vol02.md").unlink()
    (out / "record.index.md").symlink_to(tmp_path / "elsewhere.md")
    with pytest.raises(FileExistsError):
        publish_volumes(source, out / "record.md", result.body, 2, overwrite=True, manifest=read_manifest(out))
    assert not (tmp_path / "elsewhere.md").exists()
    (out / "record.index.md").unlink()

    # Partial results get one consistent numbered name for the whole set.
    first = publish_volumes(source, out / "record.partial.md", result.body, 2, unique=True)
    second = publish_volumes(source, out / "record.partial.md", result.body, 2, unique=True)
    assert first["index"].name == "record.partial.index.md"
    assert second["index"].name == "record.partial (2).index.md"
    assert [p.name for p in second["volumes"]] == ["record.partial (2).vol01.md", "record.partial (2).vol02.md"]
    assert verify_volume_set(second["index"])["state"] == "complete"
    record_exports(out, second["digests"])
    assert json.loads((out / ".doc2md-exports.json").read_text())["doc2md_exports"] == 1
    result.release()


def test_publish_without_overwrite_never_removes_stale_volumes(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 9, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")   # five volumes, all in the manifest
    for name in ("record.index.md", "record.vol01.md", "record.vol02.md", "record.vol03.md"):
        (out / name).unlink()
    import doc2md
    result = doc2md.convert(source, execution=doc2md.Execution(workers=1))
    publish_volumes(source, out / "record.md", result.body, 4, manifest=read_manifest(out))  # no overwrite
    result.release()
    names = sorted(p.name for p in volumes_on_disk(out))
    assert names == ["record.vol01.md", "record.vol02.md", "record.vol03.md", "record.vol04.md",
                     "record.vol05.md"]   # vol04 and vol05 of the old set were left alone
    assert verify_volume_set(out / "record.index.md")["count"] == 3
    assert verify_volume_set(out / "record.vol05.md")["state"] == "incomplete"  # not part of this set


# -- concurrent publishers, cleanup and the destination lock (PR #12 re-review) ---------------

STEP = textwrap.dedent("""
    import os, sys, time
    from pathlib import Path
    import doc2md
    from doc2md import Execution
    from doc2md.batch import read_manifest, record_exports
    from doc2md import export

    source, target, split = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
    overwrite, hook, sync = sys.argv[4] == "1", sys.argv[5], Path(sys.argv[6])
    result = doc2md.convert(source, execution=Execution(workers=1))

    def pause():
        (sync / "paused").touch()
        while not (sync / "go").exists():
            time.sleep(0.02)

    def after(name, actions):
        real, calls = getattr(export, name), [0]
        def hooked(*args, **kwargs):
            value = real(*args, **kwargs)
            calls[0] += 1
            if calls[0] in actions:
                actions[calls[0]]()
            return value
        setattr(export, name, hooked)

    if hook == "staged":      # paused after staging volume 1, before the destination lock
        after("_write_stage", {1: pause})
    elif hook == "marker":    # paused holding the lock after the INCOMPLETE marker; killed after volume 1
        after("_place", {1: pause, 2: lambda: os._exit(9)})
    elif hook == "edit-aside":  # the user saves an edit to volume 1 just before its move aside; killed after it
        real_rename = os.rename
        def rename(src, dst, *a, **k):
            if Path(src).name == "record.vol01.md" and ".replaced-" in str(dst):
                with open(src, "a") as stream:
                    stream.write("MY HAND EDIT\\n")
                real_rename(src, dst, *a, **k)
                os._exit(9)
            return real_rename(src, dst, *a, **k)
        os.rename = rename
    published = export.publish_volumes(source, target, result.body, split, overwrite=overwrite,
                                       manifest=read_manifest(target.parent))
    record_exports(target.parent, published["digests"])
""")


def start(source, target, split, overwrite, hook, sync):
    return subprocess.Popen([sys.executable, "-c", STEP, str(source), str(target), str(split),
                             "1" if overwrite else "0", hook, str(sync)],
                            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def wait_for(predicate, timeout=60):
    import time
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def words(folder, stem="record"):
    found = set()
    for path in volumes_on_disk(folder, stem):
        text = path.read_text()
        found |= {w for w in ("Original", "Revised", "Other") if f"{w} visit note" in text}
    return found


def test_exclusive_publisher_that_staged_first_never_overwrites_a_set_published_meanwhile(tmp_path):
    """(a) A stages, B publishes a different record at the same unused destination, A continues:
    A must fail and leave B's set intact. Neither asked to overwrite."""
    out, sync = tmp_path / "out", tmp_path / "sync"
    out.mkdir(), sync.mkdir()
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    first = note_pdf(tmp_path / "a" / "record.pdf", 7, "Original")
    second = note_pdf(tmp_path / "b" / "record.pdf", 7, "Other")
    a = start(first, out / "record.md", 2, False, "staged", sync)
    wait_for(lambda: (sync / "paused").exists() or a.poll() is not None)
    assert a.poll() is None, a.stderr.read()
    b = start(second, out / "record.md", 2, False, "none", sync)
    assert b.wait(120) == 0, b.stderr.read()
    assert verify_volume_set(out / "record.index.md")["state"] == "complete"
    assert words(out) == {"Other"}
    (sync / "go").touch()
    assert a.wait(120) == 1
    assert "FileExistsError" in a.stderr.read()
    state = verify_volume_set(out / "record.index.md")
    assert state["state"] == "complete" and state["count"] == 4
    assert words(out) == {"Other"}                       # B's set, untouched
    assert not [p for p in out.iterdir() if p.name.startswith((".doc2md-stage-", ".doc2md-publish"))]


def test_overwriting_publisher_waits_for_the_lock_and_a_killed_holder_never_leaves_a_clean_mixed_set(tmp_path):
    """(b) A installs the INCOMPLETE marker for revised text, B republishes the original with
    overwrite, A is killed after replacing volume 1. The index never reports a clean mixed set."""
    out, sync = tmp_path / "out", tmp_path / "sync"
    out.mkdir(), sync.mkdir()
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    original = note_pdf(tmp_path / "b" / "record.pdf", 7, "Original")
    assert publish(original, out / "record.md", 2) == (0, "")
    revised = note_pdf(tmp_path / "a" / "record.pdf", 7, "Revised")

    a = start(revised, out / "record.md", 2, True, "marker", sync)
    wait_for(lambda: (sync / "paused").exists() or a.poll() is not None)
    assert a.poll() is None, a.stderr.read()
    assert "INCOMPLETE" in (out / "record.index.md").read_text()
    b = start(original, out / "record.md", 2, True, "none", sync)
    # B stages, then waits for the destination lock A holds.
    wait_for(lambda: len([p for p in out.iterdir() if p.name.startswith(".doc2md-stage-")]) >= 2
             or b.poll() is not None)
    import time
    time.sleep(1.0)
    assert b.poll() is None, b.stderr.read()     # still waiting: never publishing past A
    (sync / "go").touch()
    assert a.wait(60) == 9                       # killed right after replacing volume 1
    assert b.wait(120) == 0, b.stderr.read()     # broke the dead holder's lock, then published
    state = assert_never_mixed(out)
    assert state["state"] == "complete" and not state["problems"]
    assert words(out) == {"Original"}
    assert "ok 7, blank 0, failed 0" in (out / "record.index.md").read_text()
    assert not (out / ".doc2md-publish.lock").exists()


def test_unrelated_export_named_like_a_volume_survives_a_split_overwrite(tmp_path):
    """Only members of the predecessor set (from its index) are removed, never a file the
    folder manifest merely lists."""
    import doc2md
    from doc2md.export import publish_output
    out = tmp_path / "out"
    out.mkdir()
    notes = tmp_path / "record.vol05.txt"
    notes.write_text("A standalone synthetic note, not part of any set.\n")
    record = __import__("doc2md.export", fromlist=["ExportRecord"]).ExportRecord()
    publish_output(notes, out / "record.vol05.md", doc2md.convert(notes).markdown, record=record)
    record_exports(out, {"record.vol05.md": record.digest})
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")   # two volumes, --overwrite, no prior index
    assert "standalone synthetic note" in (out / "record.vol05.md").read_text()
    assert verify_volume_set(out / "record.index.md")["state"] == "complete"


def test_index_edited_after_it_was_validated_is_never_overwritten(tmp_path, monkeypatch):
    import doc2md
    from doc2md import export
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")
    index = out / "record.index.md"
    real = export.read_volume_set

    def read_then_edit(path):
        found = real(path)
        if Path(path) == index:
            with open(index, "a") as stream:   # saved in place: same file, new bytes
                stream.write("My review notes.\n")
        return found
    monkeypatch.setattr(export, "read_volume_set", read_then_edit)
    result = doc2md.convert(source, execution=doc2md.Execution(workers=1))
    with pytest.raises(FileExistsError):
        export.publish_volumes(source, out / "record.md", result.body, 2, overwrite=True,
                               manifest=read_manifest(out))
    result.release()
    assert index.read_text().endswith("My review notes.\n")


def test_unverified_moved_aside_file_is_kept_and_reported(tmp_path, caplog):
    out, sync = tmp_path / "out", tmp_path / "sync"
    out.mkdir(), sync.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")
    note_pdf(source, 4, "Revised")
    killed = start(source, out / "record.md", 2, True, "edit-aside", sync)
    assert killed.wait(120) == 9, killed.stderr.read()
    stages = [p for p in out.iterdir() if p.name.startswith(".doc2md-stage-")]
    assert any("MY HAND EDIT" in f.read_text() for s in stages for f in s.iterdir() if f.name != ".lock")

    import doc2md
    other = note_pdf(tmp_path / "other.pdf", 2, "Other")
    result = doc2md.convert(other, execution=doc2md.Execution(workers=1))
    published = publish_volumes(other, out / "other.md", result.body, 1)   # an unrelated publish sweeps
    result.release()
    kept = [p for p in out.iterdir() if p.is_file() and "MY HAND EDIT" in p.read_text()]
    assert len(kept) == 1 and kept[0] in published["recovered"]
    assert not [p for p in out.iterdir() if p.name.startswith(".doc2md-stage-")]

    # publish_output reports what it recovers too.
    kept[0].unlink()
    assert publish(source, out / "record.md", 2) == (0, "")   # a clean revised set again
    note_pdf(source, 4, "Original")
    killed = start(source, out / "record.md", 2, True, "edit-aside", sync)
    assert killed.wait(120) == 9
    from doc2md.export import publish_output
    notes = tmp_path / "n.txt"
    notes.write_text("x")
    with caplog.at_level("WARNING", logger="doc2md.export"):
        publish_output(notes, out / "n.md", "synthetic\n")
    assert "interrupted publish" in caplog.text
    assert [p for p in out.iterdir() if p.is_file() and "MY HAND EDIT" in p.read_text()]


def test_cleanup_never_touches_folders_or_files_doc2md_cannot_identify(tmp_path):
    from doc2md.export import publish_output
    out = tmp_path / "out"
    backup = out / ".doc2md-stage-backup"
    backup.mkdir(parents=True)
    (backup / ".lock").write_text("")                      # unlocked, like a stale stage's
    (backup / "canary.md").write_text("keep me\n")
    lookalike = out / (".doc2md-stage-" + "0" * 32)          # right name shape, not doc2md's lock
    lookalike.mkdir()
    (lookalike / ".lock").write_text('{"stage": "' + "1" * 32 + '"}')
    (lookalike / ".new-x.md").write_text("keep me too\n")
    (out / ".lock").write_text("")
    source = tmp_path / "a.txt"
    source.write_text("x")
    publish_output(source, out / "a.md", "synthetic\n")
    publish_output(source, out / "a.md", "synthetic 2\n", overwrite=True)
    assert (backup / "canary.md").read_text() == "keep me\n" and (backup / ".lock").exists()
    assert (lookalike / ".new-x.md").exists() and (lookalike / ".lock").exists()
    assert (out / ".lock").exists()


def _dead_pid():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def test_publish_lock_from_a_dead_process_is_broken_and_a_foreign_one_is_not(tmp_path, monkeypatch):
    import socket
    from doc2md import export
    out = tmp_path / "out"
    out.mkdir()
    lock = out / export.PUBLISH_LOCK
    lock.write_text(json.dumps({"pid": _dead_pid(), "host": socket.gethostname(), "started": 1.0}))
    export.publish_output(tmp_path / "x.txt", out / "a.md", "synthetic\n")
    assert (out / "a.md").exists() and not lock.exists()

    lock.write_text(json.dumps({"pid": 1, "host": "another-mac.local", "started": 1.0}))
    monkeypatch.setattr(export, "PUBLISH_LOCK_TIMEOUT", 0.3)
    with pytest.raises(BlockingIOError) as error:
        export.publish_output(tmp_path / "x.txt", out / "b.md", "synthetic\n")
    assert error.value.filename == str(lock) and lock.exists() and not (out / "b.md").exists()


def test_publish_lock_holds_where_flock_is_unavailable(tmp_path, monkeypatch):
    """exFAT and some SMB servers: flock fails or lies. Exclusive creation and the owner
    record still serialize publishers, and a live owner's lock is never broken."""
    import errno
    import threading
    import time
    from doc2md import export

    def no_flock(fd, op):
        raise OSError(errno.ENOTSUP, "flock unsupported")
    monkeypatch.setattr(export.fcntl, "flock", no_flock)
    out = tmp_path / "out"
    out.mkdir()
    order = []
    with export.destination_lock(out):
        worker = threading.Thread(target=lambda: order.append(
            export.publish_output(tmp_path / "x.txt", out / "a.md", "synthetic\n")))
        worker.start()
        time.sleep(0.5)
        assert worker.is_alive() and not (out / "a.md").exists()   # waits for the holder
        order.append("released")
    worker.join(30)
    assert order == ["released", out / "a.md"]

    # Another live process's lock (no flock to vouch for it) is respected.
    import psutil
    import socket
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (out / export.PUBLISH_LOCK).write_text(json.dumps(
            {"pid": sleeper.pid, "host": socket.gethostname(),
             "started": psutil.Process(sleeper.pid).create_time()}))
        monkeypatch.setattr(export, "PUBLISH_LOCK_TIMEOUT", 0.5)
        with pytest.raises(BlockingIOError):
            export.publish_output(tmp_path / "x.txt", out / "b.md", "synthetic\n")
    finally:
        sleeper.kill()
        sleeper.wait()
    export.publish_output(tmp_path / "x.txt", out / "b.md", "synthetic\n")   # owner gone: broken
    assert (out / "b.md").exists()


# -- MCP read_markdown: the state describes the bytes returned -------------------------------

def _mcp(tmp_path, monkeypatch):
    from doc2md.security import EgressPolicy, Limits, PathPolicy, private_dir
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(tmp_path))
    private = private_dir(tmp_path / "private")
    return PathPolicy(private, Limits(), [tmp_path]), EgressPolicy(private)


def _read(policy, egress, path):
    from doc2md import mcp_documents
    return mcp_documents.examine(policy, egress, "read_markdown", {"path": str(path), "offset": 0,
                                                                   "max_chars": 1 << 20})


def test_mcp_never_calls_a_truncated_snapshot_complete(tmp_path, monkeypatch):
    from doc2md import mcp_documents
    policy, egress = _mcp(tmp_path, monkeypatch)
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 6, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")
    volume = out / "record.vol01.md"
    original = volume.read_bytes()
    assert _read(policy, egress, volume)["volume_set"]["state"] == "complete"

    volume.write_bytes(original[:len(original) // 2])   # read mid-write...
    real = mcp_documents.window

    def then_restored(*args):
        data = real(*args)
        volume.write_bytes(original)                     # ...and finished before the check
        return data
    monkeypatch.setattr(mcp_documents, "window", then_restored)
    data = _read(policy, egress, volume)
    assert len(data["text"]) < len(original)            # the truncated text was returned
    assert data["volume_set"]["state"] == "unverified"
    assert "read it again" in data["volume_set"]["problems"][0]


def test_mcp_never_pairs_old_text_with_a_new_generation(tmp_path, monkeypatch):
    from doc2md import mcp_documents
    policy, egress = _mcp(tmp_path, monkeypatch)
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 6, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")
    note_pdf(source, 6, "Revised")
    real = mcp_documents.window
    replaced = []

    def replaced_meanwhile(*args):
        data = real(*args)
        if not replaced:
            replaced.append(publish(source, out / "record.md", 2))   # a concurrent replacement
        return data
    monkeypatch.setattr(mcp_documents, "window", replaced_meanwhile)
    for name in ("record.vol02.md", "record.index.md"):       # a volume read and an index read
        replaced.clear()
        note_pdf(source, 6, "Original" if name == "record.index.md" else "Revised")
        data = _read(policy, egress, out / name)
        assert replaced == [(0, "")]
        assert data["volume_set"]["state"] == "unverified", (name, data["volume_set"])

    # The index changing while the volumes are hashed is caught too.
    from doc2md import export
    monkeypatch.setattr(mcp_documents, "window", real)
    real_hash, swapped = export._file_sha256, []

    def swap_during_check(path):
        if not swapped:
            note_pdf(source, 6, "Revised")
            swapped.append(publish(source, out / "record.md", 2))
        return real_hash(path)
    monkeypatch.setattr(export, "_file_sha256", swap_during_check)
    data = _read(policy, egress, out / "record.vol01.md")
    assert swapped == [(0, "")] and data["volume_set"]["state"] == "unverified"
    monkeypatch.setattr(export, "_file_sha256", real_hash)
    assert _read(policy, egress, out / "record.vol01.md")["volume_set"]["state"] == "complete"


def test_manifest_digest_is_never_used_as_a_path(tmp_path):
    """A forged manifest value must not steer where the old file is moved."""
    from doc2md.export import ExportRecord, file_identity, publish_output
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.md").write_text("mine\n")
    source = tmp_path / "a.txt"
    source.write_text("x")
    with pytest.raises(FileExistsError):
        publish_output(source, out / "a.md", "new\n", overwrite=True, expected=file_identity(out / "a.md"),
                       record=ExportRecord("../../escaped"))
    assert (out / "a.md").read_text() == "mine\n" and not (tmp_path / "escaped-a.md").exists()
    assert not list(tmp_path.glob("**/*escaped*"))


def test_unique_set_moves_to_the_next_name_if_a_file_appears_mid_publish(tmp_path, monkeypatch):
    import doc2md
    from doc2md import export
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    result = doc2md.convert(source, execution=doc2md.Execution(workers=1))
    real, calls = export._place, [0]

    def foreign_file_appears(staged, path, *args):
        calls[0] += 1
        if calls[0] == 3:   # marker and volume 1 placed; another program writes volume 2's name
            Path(path).write_text("someone else's file\n")
        return real(staged, path, *args)
    monkeypatch.setattr(export, "_place", foreign_file_appears)
    published = export.publish_volumes(source, out / "record.partial.md", result.body, 2, unique=True)
    result.release()
    assert published["index"].name == "record.partial (2).index.md"
    assert verify_volume_set(published["index"])["state"] == "complete"
    assert (out / "record.partial.vol02.md").read_text() == "someone else's file\n"
    assert sorted(p.name for p in out.iterdir() if p.name.startswith("record.partial.")) == [
        "record.partial.vol02.md"]   # what this call had created under the first name was withdrawn
