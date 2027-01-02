"""A split export is one folder, published by one rename; nothing is ever replaced in place.

Synthetic records only. A publish is killed (``os._exit`` in a forked child: no
cleanup, like SIGKILL) after its Nth filesystem step: every rename, exclusive
rename, exclusive create, mkdir, rmdir, unlink and journal write. Afterwards an
unrelated publish sweeps the folder. Every visible ``record.volumes*`` folder
must then be a complete set of one generation (or an empty placeholder that
was reported), the previous set must still exist, and a retry must succeed.
Each scenario runs with the native exclusive rename and with the exFAT fallback
(no exclusive rename, no hard links).
"""
import errno
import json
import os
import socket
import stat
import subprocess
import sys
import textwrap
import threading
import time
import traceback
from pathlib import Path

import pymupdf
import pytest

import doc2md
from doc2md import export
from doc2md.export import publish_output, publish_volumes, verify_volume_set

ROOT = Path(__file__).resolve().parents[1]
FORK = pytest.mark.skipif(not hasattr(os, "fork"), reason="POSIX fork fault injection. Windows uses test_process_death_during_volume_swap and test_crashed_stage_and_backup.")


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


def converted(path):
    return doc2md.convert(path, execution=doc2md.Execution(workers=1))


def generation(path):
    text = Path(path).read_text()
    found = {w for w in ("Original", "Revised", "Other") if f"{w} visit note" in text}
    assert len(found) <= 1, (path, found)
    return found.pop() if found else "?"


def sets(out, stem="record"):
    return sorted(p for p in out.iterdir() if p.name.startswith(stem + ".volumes"))   # never ._ names


def stages(out):
    return [p for p in out.iterdir() if p.name.startswith(".doc2md-stage-")]


def complete_generation(folder, stem="record"):
    """The single generation of the complete set in ``folder``; fails on anything else."""
    index = folder / f"{stem}.index.md"
    state = verify_volume_set(index)
    assert state["state"] == "complete", (folder, state)
    assert sorted(p.name for p in folder.iterdir() if not p.name.startswith("._")) == sorted(
        [index.name, *state["volumes"]])   # (exFAT adds macOS ._ metadata companions)
    words = {generation(folder / name) for name in state["volumes"]}
    assert len(words) == 1, (folder, words)
    return words.pop()


# -- killing a publish at every step -------------------------------------------------------

def _hooks(kill_after, fallback):
    """In a forked child: count filesystem steps and exit hard after the Nth."""
    count = [0]

    def step(call):
        def counted(*args, **kwargs):
            value = call(*args, **kwargs)
            count[0] += 1
            if count[0] == kill_after:
                os._exit(9)
            return value
        return counted
    for name in ("rename", "replace", "mkdir", "rmdir", "unlink"):
        setattr(os, name, step(getattr(os, name)))
    real_open = os.open

    def opened(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if flags & os.O_EXCL:
            count[0] += 1
            if count[0] == kill_after:
                os._exit(9)
        return fd
    os.open = opened
    if fallback:   # exFAT: no exclusive rename, no hard links
        export._rename_noreplace = lambda source, target: False

        def no_link(*args, **kwargs):
            raise OSError(errno.EPERM, "Operation not permitted")
        os.link = no_link
    else:
        export._rename_noreplace = step(export._rename_noreplace)


def run_killed(action, kill_after, fallback):
    """Run ``action`` in a forked child killed after step ``kill_after``; return its exit code."""
    pid = os.fork()
    if pid == 0:   # pragma: no cover (child)
        try:
            _hooks(kill_after, fallback)
            action()
        except BaseException:
            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


def unrelated_publish(out, tmp_path, reverse=False, monkeypatch=None):
    """Another conversion into the same folder: it sweeps abandoned stages first."""
    source = tmp_path / "other.txt"
    source.write_text("x")
    real = os.listdir
    if reverse:   # the sweep must not depend on directory order
        os.listdir = lambda *a: list(reversed(real(*a)))
    try:
        return publish_output(source, out / "other.md", "unrelated synthetic note\n", unique=True)
    finally:
        os.listdir = real


@FORK
@pytest.mark.parametrize("fallback", [False, True], ids=["native", "exfat-fallback"])
def test_killed_split_overwrite_never_shows_a_mixed_or_partial_set(tmp_path, fallback, monkeypatch, caplog):
    """Review 3, blocker 1 (and rounds 1-2): kill at every step around the rename aside and
    the folder rename, then an unrelated publish in both directory orders, then retry."""
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0, raising=False)   # the killed child's empty lock is stale at once
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 7, "Original")
    first = converted(source)
    publish_volumes(source, out / "record.md", first.body, 2)
    first.release()
    assert complete_generation(out / "record.volumes") == "Original"
    note_pdf(source, 7, "Revised")      # same name and Bates labels, new text on every page
    revised = converted(source)

    kill_after, finished = 1, False
    while not finished:
        code = run_killed(lambda: publish_volumes(source, out / "record.md", revised.body, 3, overwrite=True),
                          kill_after, fallback)
        assert code in (0, 9), code
        finished = code == 0
        with caplog.at_level("WARNING", logger="doc2md.export"):
            caplog.clear()
            unrelated_publish(out, tmp_path, reverse=kill_after % 2 == 0, monkeypatch=monkeypatch)
        reported = caplog.text
        assert not stages(out), (kill_after, os.listdir(out))   # swept: only doc2md's own files were in it
        found = {}
        for folder in sets(out):
            # A placeholder (killed right after mkdir) is journaled first, so the sweep removed it.
            assert [n for n in os.listdir(folder) if not n.startswith("._")], (kill_after, folder, reported)
            found.setdefault(complete_generation(folder), []).append(folder.name)
        assert len(found.get("Original", [])) == 1, (kill_after, found)   # the previous set is never lost
        assert len(found.get("Revised", [])) <= 1, (kill_after, found)
        if "Revised" in found:
            assert found["Revised"] == ["record.volumes"]
        # Put the old set back under its name for the next round.
        for folder in sets(out):
            if generation(next(folder.glob("record.vol01.md"))) == "Revised":
                for f in folder.iterdir():
                    f.unlink(missing_ok=True)   # (exFAT drops ._ companions with their file)
                folder.rmdir()
        if not (out / "record.volumes").exists():
            (out / found["Original"][0]).rename(out / "record.volumes")
        assert [p.name for p in sets(out)] == ["record.volumes"], (kill_after, sets(out))
        for p in out.glob("other*.md"):
            p.unlink()
        kill_after += 1
    assert kill_after > 4   # the scenario really had several steps
    print(f"split overwrite ({'fallback' if fallback else 'native'}): killed at {kill_after - 2} points")

    # A retry after the last kill simply publishes a fresh folder.
    published = publish_volumes(source, out / "record.md", revised.body, 3, overwrite=True)
    revised.release()
    assert published["folder"] == out / "record.volumes" and published["replaced"] is not None
    assert complete_generation(published["folder"]) == "Revised"
    assert complete_generation(published["replaced"]) == "Original"   # kept, never deleted
    assert published["replaced"].name.startswith("record.volumes.replaced-20")
    assert "ok 7, blank 0, failed 0" in published["index"].read_text()


def backups(out):
    folder = out / export.REPLACED_FOLDER
    return sorted(p for p in folder.iterdir() if not p.name.startswith("._")) if folder.exists() else []


def everything(out):
    """Every regular file under ``out`` that a person would see (not ._ metadata), with its text."""
    return {str(p.relative_to(out)): p.read_text() for p in out.rglob("*")
            if p.is_file() and not p.name.startswith("._") and ".doc2md-" not in p.name}


@FORK
@pytest.mark.parametrize("fallback", [False, True], ids=["native", "exfat-fallback"])
def test_killed_single_file_overwrite_never_exposes_a_truncated_file(tmp_path, fallback, caplog, monkeypatch):
    """Review 3, blocker 2, and review 4, blockers 1 and 2: replace a 260,000-byte export with
    250,000 bytes, kill at every step, then an unrelated publish and a retry. note.md is the old
    bytes, the new bytes or absent, never a zero-byte placeholder; the old bytes are always at
    note.md or in .doc2md-replaced/; and the retry always publishes the new bytes at note.md.
    Nothing is reset by hand between rounds: the next round overwrites with doc2md itself."""
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0, raising=False)
    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "note.txt"
    source.write_text("x")
    old, new = ("A" * 259_999) + "\n", ("B" * 249_999) + "\n"
    current = export.ExportRecord()
    publish_output(source, out / "note.md", old, record=current)
    kill_after, finished = 1, False
    while not finished:
        expected = export.file_identity(out / "note.md")
        proof = export.ExportRecord(current.digest)
        code = run_killed(lambda: publish_output(source, out / "note.md", new, overwrite=True,
                                                 expected=expected, record=proof), kill_after, fallback)
        assert code in (0, 9), code
        finished = code == 0
        unrelated_publish(out, tmp_path)
        assert not stages(out), (kill_after, os.listdir(out))
        files = everything(out)
        assert all(text in (old, new, "unrelated synthetic note\n") for text in files.values()), (kill_after, {
            k: len(v) for k, v in files.items()})
        assert files.get("note.md") in (old, new, None), kill_after
        assert old in files.values(), (kill_after, list(files))   # never lost
        # The retry, as the CLI runs it: the record of whatever doc2md export is at note.md now.
        there = files.get("note.md")
        retry = export.ExportRecord(export._file_sha256(out / "note.md") if there else None)
        assert publish_output(source, out / "note.md", new, overwrite=True,
                              expected=export.file_identity(out / "note.md"), record=retry) == out / "note.md"
        assert (out / "note.md").read_text() == new, kill_after
        # Next round: doc2md itself puts the old export back (the new one goes to the backups).
        restore = export.ExportRecord(retry.digest)
        publish_output(source, out / "note.md", old, overwrite=True,
                       expected=export.file_identity(out / "note.md"), record=restore)
        current = restore
        for p in out.glob("other*.md"):
            p.unlink()
        kill_after += 1
    assert kill_after > 3
    assert not [p for p in out.rglob("*") if p.is_file() and p.stat().st_size == 0]   # no placeholder left
    print(f"single-file overwrite ({'fallback' if fallback else 'native'}): killed at {kill_after - 2} points")


SINGLE_WRITE_KILL = textwrap.dedent("""
    import builtins, os, sys
    from pathlib import Path
    from doc2md import export

    out, source = Path(sys.argv[1]), Path(sys.argv[2])
    old_digest = sys.argv[3]
    # exFAT: no exclusive rename, no hard links.
    export._rename_noreplace = lambda s, t: False
    def no_link(*a, **k):
        raise OSError(1, "Operation not permitted")
    os.link = no_link
    real_open = builtins.open
    class Killing:
        def __init__(self, stream):
            self.stream, self.written = stream, 0
        def write(self, data):
            n = self.stream.write(data[:65536 - self.written] if self.written + len(data) > 65536 else data)
            self.written += n
            if self.written >= 65536:
                self.stream.flush()
                os.fsync(self.stream.fileno())
                os._exit(9)    # killed after 65,536 bytes reached the disk
            return n
        def __getattr__(self, name):
            return getattr(self.stream, name)
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return self.stream.__exit__(*exc)
    def watched(file, mode="r", *args, **kwargs):
        stream = real_open(file, mode, *args, **kwargs)
        name = str(file)
        if any(m in mode for m in "wxa") and ".doc2md-stage-" not in name and name.endswith("note.md"):
            return Killing(stream)   # bytes written under the final name
        return stream
    builtins.open = watched
    target = out / "note.md"
    export.publish_output(source, target, "B" * 249_999 + "\\n", overwrite=True,
                          expected=export.file_identity(target), record=export.ExportRecord(old_digest))
""")


@pytest.mark.skipif(os.name == "nt", reason="POSIX placeholder fallback only. Windows always uses exclusive rename.")
def test_exfat_copy_never_writes_bytes_under_the_final_name(tmp_path):
    """Review 3, blocker 2 as reproduced: on exFAT the fallback copied into note.md, a kill left
    a 65,536-byte file, and the next publish deleted the saved original."""
    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "note.txt"
    source.write_text("x")
    old = ("A" * 259_999) + "\n"
    record = export.ExportRecord()
    publish_output(source, out / "note.md", old, record=record)
    done = subprocess.run([sys.executable, "-c", SINGLE_WRITE_KILL, str(out), str(source), record.digest],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr    # nothing was ever written under the final name
    unrelated_publish(out, tmp_path)
    assert (out / "note.md").read_text() == "B" * 249_999 + "\n"
    assert not stages(out)


@FORK
def test_retry_after_a_kill_during_volume_staging_on_exfat_publishes_a_fresh_folder(tmp_path):
    """Review 3, blocker 2: a kill while volume 1 was being copied left a short volume that a
    retry reused checkpoints for and then refused forever. Bytes are only ever written in the
    private stage now; the retry publishes a fresh folder."""
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 9, "Original")
    result = converted(source)
    real_write = export._write_stage

    def killed_mid_volume(path, content):
        if Path(path).name == "record.vol01.md":
            with open(path, "wb") as stream:
                stream.write(b"[[PAGE_START: 1]]\n" + b"x" * 4096)
                stream.flush()
                os.fsync(stream.fileno())
            os._exit(9)
        return real_write(path, content)

    pid = os.fork()
    if pid == 0:   # pragma: no cover (child)
        export._rename_noreplace = lambda s, t: False
        export._write_stage = killed_mid_volume
        publish_volumes(source, out / "record.md", result.body, 2)
        os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    assert not sets(out)                       # nothing visible: the short volume is private
    assert len(stages(out)) == 1

    monkey = export._rename_noreplace
    export._rename_noreplace = lambda s, t: False
    try:
        published = publish_volumes(source, out / "record.md", result.body, 2)   # the retry
    finally:
        export._rename_noreplace = monkey
    result.release()
    assert published["folder"] == out / "record.volumes"
    assert complete_generation(published["folder"]) == "Original"
    # Review 4, blocker 3: the short volume was never journaled with a digest, so it is not
    # provably doc2md's finished file. It stays in the stage, which is reported once and kept.
    [stage] = stages(out)
    assert stage in published["recovered"]
    assert (stage / "set" / "record.vol01.md").read_bytes().startswith(b"[[PAGE_START: 1]]\nxxxx")
    again = publish_volumes(source, out / "record.md", converted(source).body, 2)
    assert stage not in again["recovered"] and stages(out) == [stage]   # reported once, not retried


# -- recovery and rollback never destroy intervening edits (review 3, blocker 3) ----------

def test_a_refused_install_leaves_the_previous_export_in_the_backup_folder(tmp_path, monkeypatch):
    """Review 4, blocker 1b: nothing is ever put back over a name. If the output name is taken
    between the move aside and the install, the new file is refused and the previous export
    stays, reported, in .doc2md-replaced/; the other writer's file is untouched."""
    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "a.txt"
    source.write_text("x")
    record = export.ExportRecord()
    publish_output(source, out / "record.vol01.md", "my synthetic export\n" * 100, record=record)
    if os.name != "nt":
        monkeypatch.setattr(export, "_rename_noreplace", lambda s, t: False)   # exFAT
    real_install = export._install

    def occupied(stage, src, target, directory=False):
        if Path(target).name == "record.vol01.md" and Path(src).name.startswith(".new-"):
            Path(target).write_text("someone else's file\n")
        return real_install(stage, src, target, directory)
    monkeypatch.setattr(export, "_install", occupied)
    proof = export.ExportRecord(record.digest)
    with pytest.raises(FileExistsError) as error:
        publish_output(source, out / "record.vol01.md", "new synthetic volume\n", overwrite=True,
                       expected=export.file_identity(out / "record.vol01.md"), record=proof)
    assert (out / "record.vol01.md").read_text() == "someone else's file\n"
    assert sorted(p.name for p in out.glob("record.vol01*")) == ["record.vol01.md"]   # nothing put back
    assert proof.backup.read_text() == "my synthetic export\n" * 100 and str(proof.backup) in str(error.value)


def test_edit_through_an_open_descriptor_after_any_check_is_kept(tmp_path, monkeypatch):
    """Review 4, blocker 2: an editor holding the export open appended right after doc2md's last
    hash of it; the predecessor was then unlinked and the edit lost. Here the edit lands right
    after the k-th hash of the original, for every k the publish reaches. It must always survive:
    at note.md (the overwrite was refused) or in the reported backup (the same inode, moved)."""
    source = tmp_path / "a.txt"
    source.write_text("x")
    real_digest, moved = export.hashlib.file_digest, []
    for k in range(1, 8):
        out = tmp_path / f"out{k}"
        out.mkdir()
        record = export.ExportRecord()
        publish_output(source, out / "note.md", "synthetic original\n", record=record)
        inode = os.stat(out / "note.md").st_ino
        editor, seen = open(out / "note.md", "a"), [0]

        def then_edit(stream, *args, **kwargs):
            digest = real_digest(stream, *args, **kwargs)
            if os.fstat(stream.fileno()).st_ino == inode:
                seen[0] += 1
                if seen[0] == k:
                    editor.write("MY EDIT\n")
                    editor.flush()
                    os.fsync(editor.fileno())
            return digest
        monkeypatch.setattr(export.hashlib, "file_digest", then_edit)
        proof = export.ExportRecord(record.digest)
        try:
            publish_output(source, out / "note.md", "synthetic replacement\n", overwrite=True,
                           expected=export.file_identity(out / "note.md"), record=proof)
            replaced = True
        except FileExistsError:
            replaced = False
        except PermissionError:
            assert os.name == "nt"  # editor denied delete sharing
            replaced = False
        monkeypatch.setattr(export.hashlib, "file_digest", real_digest)
        editor.close()
        if seen[0] < k:
            break   # the publish never hashed the original this many times
        texts = everything(out)
        assert "synthetic original\nMY EDIT\n" in texts.values(), (k, texts)   # never lost
        if replaced:
            moved.append((out, proof, inode))
    assert k > 2 and (moved or os.name == "nt")   # the check under the lock was reached, and an overwrite went through
    for out, proof, inode in moved:
        assert (out / "note.md").read_text() == "synthetic replacement\n"
        assert proof.backup.stat().st_ino == inode and "MY EDIT" in proof.backup.read_text()


def test_edit_saved_before_the_old_set_is_moved_aside_is_kept(tmp_path):
    """(c) Rollback moved an edited volume to a disposable name and cleanup erased it. Volumes
    are never moved individually now: an edit made at any point ends up in a kept folder."""
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    first = converted(source)
    publish_volumes(source, out / "record.md", first.body, 2)
    first.release()
    note_pdf(source, 4, "Revised")
    revised = converted(source)
    real_install = export._install

    def edit_then_install(stage, src, target, directory=False):
        if Path(src).name == "record.volumes":   # verified a moment ago; edited just before the move
            with open(Path(src) / "record.vol01.md", "a") as stream:
                stream.write("MY HAND EDIT\n")
        return real_install(stage, src, target, directory)
    export._install = edit_then_install
    try:
        published = publish_volumes(source, out / "record.md", revised.body, 2, overwrite=True)
    finally:
        export._install = real_install
    revised.release()
    assert complete_generation(published["folder"]) == "Revised"
    aside = published["replaced"]
    assert (aside / "record.vol01.md").read_text().endswith("MY HAND EDIT\n")   # kept, in the old set
    assert verify_volume_set(aside / "record.index.md")["state"] == "incomplete"  # and marked edited


def test_edited_set_is_never_replaced_and_the_new_set_takes_the_next_name(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 5, "Original")
    result = converted(source)
    publish_volumes(source, out / "record.md", result.body, 2)
    (out / "record.volumes" / "record.vol02.md").write_text("my notes\n")
    published = publish_volumes(source, out / "record.md", result.body, 2, overwrite=True)
    assert published["folder"] == out / "record.volumes (2)" and published["replaced"] is None
    assert "record.vol02.md" in published["refused"]
    assert (out / "record.volumes" / "record.vol02.md").read_text() == "my notes\n"
    assert complete_generation(published["folder"]) == "Original"

    # A user file inside an otherwise intact set also keeps it from being replaced.
    (out / "fresh").mkdir()
    clean = publish_volumes(source, out / "fresh" / "record.md", result.body, 2)
    (clean["folder"] / "my notes.txt").write_text("keep\n")
    again = publish_volumes(source, out / "fresh" / "record.md", result.body, 2, overwrite=True)
    assert "my notes.txt" in again["refused"] and again["folder"].name == "record.volumes (2)"
    result.release()


def test_links_and_files_at_the_folder_name_are_never_followed_or_replaced(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    result = converted(source)
    (out / "record.volumes").symlink_to(elsewhere)
    published = publish_volumes(source, out / "record.md", result.body, 2, overwrite=True)
    assert published["folder"] == out / "record.volumes (2)" and "not a folder" in published["refused"]
    assert not list(elsewhere.iterdir()) and (out / "record.volumes").is_symlink()
    (out / "record.volumes (3)").write_text("a file, not a set\n")
    later = publish_volumes(source, out / "record.md", result.body, 2)
    assert later["folder"] == out / "record.volumes (4)"
    assert (out / "record.volumes (3)").read_text() == "a file, not a set\n"
    result.release()


def test_partial_sets_take_one_consistent_numbered_folder(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    result = converted(source)
    first = publish_volumes(source, out / "record.partial.md", result.body, 2)
    second = publish_volumes(source, out / "record.partial.md", result.body, 2)
    assert first["folder"].name == "record.partial.volumes"
    assert second["folder"].name == "record.partial.volumes (2)"
    assert [p.name for p in second["volumes"]] == ["record.partial.vol01.md", "record.partial.vol02.md"]
    assert verify_volume_set(second["index"])["state"] == "complete"
    assert sorted(second["digests"]) == ["record.partial.volumes (2)/record.partial.index.md",
                                         "record.partial.volumes (2)/record.partial.vol01.md",
                                         "record.partial.volumes (2)/record.partial.vol02.md"]
    result.release()


def test_readers_detect_a_replaced_or_missing_volume(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 5, "Original")
    result = converted(source)
    folder = publish_volumes(source, out / "record.md", result.body, 2)["folder"]
    result.release()
    index = folder / "record.index.md"
    assert verify_volume_set(index)["state"] == "complete"
    assert verify_volume_set(folder / "record.vol02.md")["state"] == "complete"  # a volume finds its index
    (folder / "record.vol02.md").write_text("edited\n")
    state = verify_volume_set(index)
    assert state["state"] == "incomplete" and "record.vol02.md" in " ".join(state["problems"])
    assert verify_volume_set(folder / "record.vol02.md")["state"] == "incomplete"
    (folder / "record.vol03.md").unlink()
    assert "record.vol03.md" in " ".join(verify_volume_set(index)["problems"])
    index.write_text(index.read_text().replace("ok 5", "ok 6"))  # an edited index proves nothing
    assert verify_volume_set(index)["state"] == "unverified"
    index.unlink()
    assert verify_volume_set(folder / "record.vol01.md") == {
        "state": "unverified", "count": 0, "volumes": [], "problems": ["record.index.md: index missing"]}
    assert verify_volume_set(out / "notes.md")["state"] == "none"


# -- concurrent publishers -------------------------------------------------------------------

CONCURRENT = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    import doc2md
    from doc2md import export
    source, target, overwrite, go = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3] == "1", Path(sys.argv[4])
    result = doc2md.convert(source, execution=doc2md.Execution(workers=1))
    while not go.exists():
        time.sleep(0.005)
    published = export.publish_volumes(source, target, result.body, 2, overwrite=overwrite)
    print(published["folder"].name + "|" + (published["replaced"].name if published["replaced"] else "-"))
""")


@pytest.mark.parametrize("overwrite", [False, True], ids=["exclusive", "overwrite"])
def test_concurrent_publishers_each_get_a_complete_folder(tmp_path, overwrite):
    out, go = tmp_path / "out", tmp_path / "go"
    out.mkdir()
    sources = []
    for word in ("Original", "Revised", "Other"):
        (tmp_path / word).mkdir()
        sources.append(note_pdf(tmp_path / word / "record.pdf", 7, word))
    if overwrite:
        seed = converted(sources[0])
        publish_volumes(sources[0], out / "record.md", seed.body, 2)
        seed.release()
    runs = [subprocess.Popen([sys.executable, "-c", CONCURRENT, str(s), str(out / "record.md"),
                              "1" if overwrite else "0", str(go)], cwd=ROOT, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True) for s in sources]
    time.sleep(3)
    go.touch()
    results = []
    for run in runs:
        stdout, stderr = run.communicate(timeout=180)
        assert run.returncode == 0, stderr
        results.append(stdout.strip().splitlines()[-1].split("|"))
    found = sorted(complete_generation(f) for f in sets(out))
    if overwrite:   # the seed plus three sets; every replaced set kept beside the current one
        assert found == ["Original", "Original", "Other", "Revised"]
        assert sum(1 for _, replaced in results if replaced != "-") == 3
        assert all(folder == "record.volumes" for folder, _ in results)
    else:
        assert found == ["Original", "Other", "Revised"]
        assert sorted(folder for folder, _ in results) == [
            "record.volumes", "record.volumes (2)", "record.volumes (3)"]
    assert not stages(out) and not (out / export.PUBLISH_LOCK).exists()


# -- stage cleanup ---------------------------------------------------------------------------

def test_cleanup_never_touches_folders_or_files_doc2md_cannot_identify(tmp_path):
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


@FORK
def test_dead_stage_with_unknown_files_is_kept(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    result = converted(source)
    real_write = export._write_stage
    pid = os.fork()
    if pid == 0:   # pragma: no cover (child)
        def stop(path, content):
            if Path(path).name == "record.index.md":
                os._exit(9)
            return real_write(path, content)
        export._write_stage = stop
        publish_volumes(source, out / "record.md", result.body, 2)
        os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    [stage] = stages(out)
    (stage / "set" / "not-ours.md").write_text("a file doc2md never wrote\n")
    published = publish_volumes(source, out / "record.md", result.body, 2)
    result.release()
    assert (stage / "set" / "not-ours.md").exists()          # not only doc2md's files: kept
    assert not (stage / "set" / "record.vol01.md").exists()  # journaled with its digest: removed
    assert stage in published["recovered"]
    assert complete_generation(published["folder"]) == "Original"


def test_appledouble_lock_companions_are_removed_after_publish(tmp_path, monkeypatch):
    """exFAT stores metadata in ``._name`` files: a stage left holding only ``.lock`` and
    ``._.lock`` must still be removed after a successful publish."""
    out = tmp_path / "out"
    out.mkdir()
    real = export._create_lock_file

    def with_companion(path, owner):
        fd = real(path, owner)
        if Path(path).name == ".lock":
            Path(path).with_name("._.lock").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 4092)
        return fd
    monkeypatch.setattr(export, "_create_lock_file", with_companion)
    source = tmp_path / "a.txt"
    source.write_text("x")
    publish_output(source, out / "a.md", "synthetic\n")
    if os.name == "nt":
        # Windows never writes AppleDouble files. Preserve the unjournaled arrival.
        [stage] = stages(out)
        assert (stage / "._.lock").read_bytes().startswith(b"\x00\x05\x16\x07")
        assert (out / "a.md").read_text() == "synthetic\n"
    else:
        assert sorted(n for n in os.listdir(out) if not n.startswith("._")) == ["a.md"]


# -- the destination lock ----------------------------------------------------------------------

def _dead_pid():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def test_publish_lock_from_a_dead_process_is_broken_and_a_foreign_one_is_not(tmp_path, monkeypatch):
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


def _plant(path, kind, tmp_path):
    if os.name == "nt" and kind in ("fifo", "socket"):
        pytest.skip("POSIX special file. NTFS reparse cases run separately.")
    if kind == "fifo":
        try:
            os.mkfifo(path)
        except OSError as error:   # exFAT, for one, has no FIFOs
            pytest.skip(f"no FIFOs here: {error}")
    elif kind == "symlink":
        target = tmp_path / "lock-target.json"
        target.write_text("")
        path.symlink_to(target)
    elif kind == "dangling":
        path.symlink_to(tmp_path / "nowhere")
    elif kind == "directory":
        path.mkdir()
    elif kind == "socket":
        server = socket.socket(socket.AF_UNIX)
        here = os.getcwd()
        os.chdir(path.parent)   # AF_UNIX paths are short; bind relative to the folder
        try:
            server.bind(path.name)
        except OSError as error:
            server.close()
            pytest.skip(f"no sockets here: {error}")
        finally:
            os.chdir(here)
        return server
    old = time.time() - 3600   # aged well past the 60 s abandoned-lock threshold
    if os.name == "nt":
        # Set the age of the link itself. os.utime lacks no-follow support here.
        import datetime
        import win32file as wf
        handle = wf.CreateFile(str(path), 0x100, 7, None, wf.OPEN_EXISTING,
                               wf.FILE_FLAG_OPEN_REPARSE_POINT | wf.FILE_FLAG_BACKUP_SEMANTICS, None)
        try:
            wf.SetFileTime(handle, None, None, datetime.datetime.fromtimestamp(old, datetime.timezone.utc))
        finally:
            handle.Close()
    else:
        os.utime(path, (old, old), follow_symlinks=False)


KIND_WORDS = {"fifo": "FIFO", "symlink": "symbolic link", "dangling": "symbolic link",
              "directory": "folder", "socket": "socket"}


@pytest.mark.parametrize("which", ["lock", "breaker"])
@pytest.mark.parametrize("kind", list(KIND_WORDS))
def test_non_regular_lock_paths_are_never_read_followed_or_removed(tmp_path, monkeypatch, kind, which):
    """Review 3, blocker 5: an aged FIFO at the lock path took the abandoned-lock branch and was
    unlinked. Any non-regular lock or breaker path stops publication with an error naming it."""
    out = tmp_path / "out"
    out.mkdir()
    lock = out / export.PUBLISH_LOCK
    path = lock if which == "lock" else lock.with_name(lock.name + ".break")
    if which == "breaker":   # a stale lock, so the breaker path is used
        lock.write_text(json.dumps({"pid": _dead_pid(), "host": socket.gethostname(), "started": 1.0}))
    server = _plant(path, kind, tmp_path)
    monkeypatch.setattr(export, "PUBLISH_LOCK_TIMEOUT", 0.5)
    source = tmp_path / "x.txt"
    source.write_text("x")
    try:
        with pytest.raises(OSError) as error:
            publish_output(source, out / "a.md", "synthetic\n")
        assert isinstance(error.value, export.LockPathError), error.value
        assert error.value.filename == str(path)
        assert KIND_WORDS[kind] in str(error.value)
        assert os.path.lexists(path)                       # untouched
        assert not (out / "a.md").exists()
        if kind == "symlink":
            assert (tmp_path / "lock-target.json").read_text() == ""
    finally:
        if server is not None:
            server.close()


def test_publish_lock_holds_where_flock_is_unavailable(tmp_path, monkeypatch):
    """exFAT and some SMB servers: flock fails or lies. Exclusive creation and the owner
    record still serialize publishers, and a live owner's lock is never broken."""
    def no_flock(fd, op):
        raise OSError(errno.ENOTSUP, "flock unsupported")
    if os.name == "nt":
        monkeypatch.setattr(export.fs, "lock", lambda *a, **kw: no_flock(None, None))
    else:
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

    import psutil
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


@pytest.mark.skipif(os.name == "nt", reason="Windows never creates POSIX fallback placeholders")
def test_placeholder_is_removed_only_while_it_is_ours_and_empty(tmp_path, monkeypatch):
    """exFAT fallback: the name is claimed with an O_EXCL zero-byte placeholder, recorded in the
    journal. Something written into it meanwhile is never replaced or removed."""
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(export, "_rename_noreplace", lambda s, t: False)
    source = tmp_path / "x.txt"
    source.write_text("x")
    real, written = export._placeholder_intact, []

    def written_into(target, claimed, directory):
        if Path(target).name == "a.md" and not written:
            written.append(target)
            with open(target, "a") as stream:   # another program writes into the claimed name
                stream.write("their text\n")
        return real(target, claimed, directory)
    monkeypatch.setattr(export, "_placeholder_intact", written_into)
    published = publish_output(source, out / "a.md", "synthetic\n", unique=True)
    assert published == out / "a (2).md"
    assert (out / "a.md").read_text() == "their text\n"
    assert (out / "a (2).md").read_text() == "synthetic\n"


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


def _set(tmp_path, word, pages=6, overwrite=False):
    source = note_pdf(tmp_path / "record.pdf", pages, word)
    result = converted(source)
    try:
        return publish_volumes(source, tmp_path / "out" / "record.md", result.body, 2, overwrite=overwrite)
    finally:
        result.release()


def test_mcp_never_calls_a_truncated_snapshot_complete(tmp_path, monkeypatch):
    from doc2md import mcp_documents
    policy, egress = _mcp(tmp_path, monkeypatch)
    folder = _set(tmp_path, "Original")["folder"]
    volume = folder / "record.vol01.md"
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
    assert len(data["text"]) < len(original)
    assert data["volume_set"]["state"] == "unverified"
    assert "read it again" in data["volume_set"]["problems"][0]


def test_mcp_never_pairs_old_text_with_a_new_generation(tmp_path, monkeypatch):
    from doc2md import mcp_documents
    policy, egress = _mcp(tmp_path, monkeypatch)
    folder = _set(tmp_path, "Original")["folder"]
    real = mcp_documents.window
    replaced, words = [], iter(["Revised", "Original"])

    def replaced_meanwhile(*args):
        data = real(*args)
        if not replaced:   # a concurrent overwrite: the set is renamed aside, a new one renamed in
            replaced.append(_set(tmp_path, next(words), overwrite=True)["replaced"])
        return data
    monkeypatch.setattr(mcp_documents, "window", replaced_meanwhile)
    for name in ("record.vol02.md", "record.index.md"):
        replaced.clear()
        data = _read(policy, egress, folder / name)
        assert replaced and replaced[0] is not None
        assert data["volume_set"]["state"] == "unverified", (name, data["volume_set"])

    monkeypatch.setattr(mcp_documents, "window", real)
    real_hash, swapped = export._file_sha256, []

    def swap_during_check(path):
        if not swapped:
            swapped.append("publishing")
            swapped[0] = _set(tmp_path, "Other", overwrite=True)["replaced"]
        return real_hash(path)
    monkeypatch.setattr(export, "_file_sha256", swap_during_check)
    data = _read(policy, egress, folder / "record.vol01.md")
    assert swapped and swapped[0] not in (None, "publishing") and data["volume_set"]["state"] == "unverified"
    monkeypatch.setattr(export, "_file_sha256", real_hash)
    assert _read(policy, egress, folder / "record.vol01.md")["volume_set"]["state"] == "complete"


def test_manifest_digest_is_never_used_as_a_path(tmp_path):
    """A forged manifest value must not steer where the old file is moved."""
    from doc2md.export import ExportRecord, file_identity
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.md").write_text("mine\n")
    source = tmp_path / "a.txt"
    source.write_text("x")
    with pytest.raises(FileExistsError):
        publish_output(source, out / "a.md", "new\n", overwrite=True, expected=file_identity(out / "a.md"),
                       record=ExportRecord("../../escaped"))
    assert (out / "a.md").read_text() == "mine\n"
    assert not list(tmp_path.glob("**/*escaped*"))
    assert sorted(n for n in os.listdir(out) if not n.startswith("._")) == ["a.md"]


def test_a_regular_file_is_published_with_one_link_and_its_staged_digest(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "a.txt"
    source.write_text("x")
    record = export.ExportRecord()
    publish_output(source, out / "a.md", "synthetic\n", record=record)
    info = os.lstat(out / "a.md")
    assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    assert export._file_sha256(out / "a.md") == record.digest


# -- PR #12 review 4 -----------------------------------------------------------------------

def _killed_after_placeholder(action, name):
    """Run ``action`` in a forked child on the exFAT fallback; SIGKILL-like exit right after the
    exclusive create of the placeholder at ``name`` (before anything else is recorded)."""
    pid = os.fork()
    if pid == 0:   # pragma: no cover (child)
        try:
            export._rename_noreplace = lambda s, t: False
            real_open, real_mkdir = os.open, os.mkdir

            def opened(path, flags, *args, **kwargs):
                fd = real_open(path, flags, *args, **kwargs)
                if flags & os.O_EXCL and Path(path).name == name:
                    os._exit(9)
                return fd

            def made(path, *args, **kwargs):
                real_mkdir(path, *args, **kwargs)
                if Path(path).name == name:
                    os._exit(9)
            os.open, os.mkdir = opened, made
            action()
        except BaseException:
            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


@FORK
@pytest.mark.parametrize("overwrite", [False, True], ids=["new", "overwrite"])
def test_retry_after_a_kill_right_after_the_placeholder_create_publishes_at_the_name(tmp_path, overwrite,
                                                                                    monkeypatch):
    """Review 4, blocker 1 (kill after create): the zero-byte placeholder at note.md was kept,
    and the retry refused the ordinary name. The intent is journaled before the create now, so
    the retry's own recovery removes the still-empty placeholder and publishes at note.md."""
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0, raising=False)
    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "note.txt"
    source.write_text("x")
    record = export.ExportRecord()
    if overwrite:
        publish_output(source, out / "note.md", "synthetic original\n", record=record)
    expected = export.file_identity(out / "note.md")
    code = _killed_after_placeholder(lambda: publish_output(
        source, out / "note.md", "synthetic new\n", overwrite=overwrite, expected=expected,
        record=export.ExportRecord(record.digest)), "note.md")
    assert code == 9
    assert (out / "note.md").stat().st_size == 0   # the placeholder the kill left
    # The retry as the CLI runs it: identity and manifest record taken before the conversion.
    expected = export.file_identity(out / "note.md")
    retry = export.ExportRecord(record.digest)
    assert publish_output(source, out / "note.md", "synthetic new\n", overwrite=overwrite,
                          expected=expected, record=retry) == out / "note.md"
    assert (out / "note.md").read_text() == "synthetic new\n"
    assert not stages(out)
    if overwrite:
        assert [p.read_text() for p in backups(out)] == ["synthetic original\n"]


@FORK
def test_a_placeholder_someone_wrote_into_is_left_and_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0, raising=False)
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    result = converted(source)
    assert _killed_after_placeholder(lambda: publish_volumes(source, out / "record.md", result.body, 2),
                                     "record.volumes") == 9
    (out / "record.volumes" / "mine.md").write_text("a file someone put in the claimed folder\n")
    published = publish_volumes(source, out / "record.md", result.body, 2)
    result.release()
    assert (out / "record.volumes" / "mine.md").exists()
    assert out / "record.volumes" in published["recovered"]   # reported (the CLI and MCP show it)
    assert published["folder"] == out / "record.volumes (2)"


@FORK
def test_sweep_deletes_only_journaled_files_that_still_have_their_bytes(tmp_path, monkeypatch, caplog):
    """Review 4, blocker 3: a sweep deleted an edited volume, an index the producer never wrote,
    and an unrelated .new-* file from an abandoned stage. Only files whose digest the journal
    recorded, with those bytes, are deleted; the stage stays, reported once."""
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0, raising=False)
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 6, "Original")
    result = converted(source)
    real_write = export._write_stage
    pid = os.fork()
    if pid == 0:   # pragma: no cover (child)
        def stop(path, content):
            if Path(path).name == "record.index.md":
                os._exit(9)   # killed with vol01..vol03 written and journaled, no index
            return real_write(path, content)
        export._write_stage = stop
        publish_volumes(source, out / "record.md", result.body, 2)
        os._exit(0)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    [stage] = stages(out)
    with open(stage / "set" / "record.vol01.md", "a") as stream:
        stream.write("MY EDIT\n")
    (stage / "set" / "record.index.md").write_text("an index a person wrote\n")
    (stage / ".new-my-notes.md").write_text("my notes\n")
    (stage / "notes.md").write_text("plain notes\n")
    with caplog.at_level("WARNING", logger="doc2md.export"):
        unrelated_publish(out, tmp_path)
    assert (stage / "set" / "record.vol01.md").read_text().endswith("MY EDIT\n")
    assert (stage / "set" / "record.index.md").read_text() == "an index a person wrote\n"
    assert (stage / ".new-my-notes.md").read_text() == "my notes\n"
    assert (stage / "notes.md").read_text() == "plain notes\n"
    assert not (stage / "set" / "record.vol02.md").exists()   # unchanged and journaled: removed
    assert str(stage) in caplog.text
    caplog.clear()
    with caplog.at_level("WARNING", logger="doc2md.export"):
        published = publish_volumes(source, out / "record.md", result.body, 2)
    result.release()
    assert str(stage) not in caplog.text and stage not in published["recovered"]   # reported once
    assert complete_generation(published["folder"]) == "Original"


def test_names_without_room_for_backups_fail_clearly(tmp_path):
    """Review 4 follow-up: a long stem published but its dated backup exceeded NAME_MAX."""
    out = tmp_path / "out"
    out.mkdir()
    source = tmp_path / "a.txt"
    source.write_text("x")
    longest = out / ("n" * (255 - 40 - 3) + ".md")
    with pytest.raises(ValueError, match="too long"):
        publish_output(source, out / ("n" * (255 - 40 - 2) + ".md"), "synthetic\n")
    record = export.ExportRecord()
    publish_output(source, longest, "synthetic\n", record=record)
    proof = export.ExportRecord(record.digest)
    publish_output(source, longest, "synthetic 2\n", overwrite=True, expected=export.file_identity(longest),
                   record=proof)
    assert proof.backup.read_text() == "synthetic\n"
    result = converted(note_pdf(tmp_path / "r.pdf", 2, "Original"))
    with pytest.raises(ValueError, match="too long"):
        publish_volumes(source, out / ("v" * 210 + ".md"), result.body, 1)
    result.release()
    assert sorted(p.name for p in out.iterdir() if not p.name.startswith("._")) == [
        ".doc2md-replaced", longest.name]


# -- PR #12 review 5 -----------------------------------------------------------------------
# A folder retry after a publish killed right after claiming its output name (the exFAT
# fallback's empty placeholder) must produce every expected file. The skip-existing
# decision used to run before recovery, so CLI batch and MCP folder jobs skipped that
# source and reported success with its output missing.
from doc2md import cli  # noqa: E402


def _killed_placeholder(inputs, out, name):
    """Leave what a publish killed right after its exclusive create of ``out/name`` leaves."""
    source = inputs / (Path(name).stem + ".pdf")
    assert _killed_after_placeholder(
        lambda: publish_output(source, out / name, "synthetic\n"), name) == 9
    assert (out / name).stat().st_size == 0


def _inputs(tmp_path, count):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    for stem in "ab"[:count]:
        note_pdf(inputs / f"{stem}.pdf", 2, f"Record {stem}")
    out = tmp_path / "outputs"
    out.mkdir()
    return inputs, out


@FORK
@pytest.mark.parametrize("count", [1, 2])
def test_batch_retry_after_a_killed_placeholder_produces_every_output(tmp_path, monkeypatch, capsys, count):
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0, raising=False)
    inputs, out = _inputs(tmp_path, count)
    _killed_placeholder(inputs, out, "a.md")
    unrelated = out / "notes.md"
    unrelated.write_bytes(b"")   # an empty file doc2md never claimed stays untouched
    code = cli.main(["batch", str(inputs), "-o", str(out)])
    text = capsys.readouterr().out
    assert code == 0
    assert "Skipping existing output" not in text
    for stem in "ab"[:count]:
        assert f"Record {stem}" in (out / f"{stem}.md").read_text()
    assert unrelated.exists() and unrelated.stat().st_size == 0


@FORK
def test_batch_dry_run_stays_read_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0, raising=False)
    inputs, out = _inputs(tmp_path, 1)
    _killed_placeholder(inputs, out, "a.md")
    before = sorted(os.listdir(out))
    assert cli.main(["batch", str(inputs), "-o", str(out), "--dry-run"]) == 0
    assert sorted(os.listdir(out)) == before


def _policy(tmp_path, monkeypatch):
    from doc2md.security import EgressPolicy, Limits, PathPolicy, private_dir
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(tmp_path))
    private = private_dir(tmp_path / "private")
    return PathPolicy(private, Limits(), [tmp_path]), EgressPolicy(private)


def _folder_args(inputs, out):
    return dict(mode="local_ocr", folder=str(inputs), output_dir=str(out), recursive=False,
                extensions=[], overwrite=False, skip_existing=True, max_files=100)


@FORK
@pytest.mark.parametrize("count", [1, 2])
def test_mcp_folder_plan_recovers_the_placeholder_before_skipping(tmp_path, monkeypatch, count):
    from doc2md import mcp_documents
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0, raising=False)
    inputs, out = _inputs(tmp_path, count)
    _killed_placeholder(inputs, out, "a.md")
    policy, _ = _policy(tmp_path, monkeypatch)
    spec = mcp_documents.plan(policy, _folder_args(inputs, out))
    assert [bool(item.get("skip")) for item in spec["items"]] == [False] * count
    assert not (out / "a.md").exists()


@pytest.mark.parametrize("present", [False, True], ids=["output-gone", "output-present"])
def test_job_rechecks_a_planned_skip_when_it_runs(tmp_path, monkeypatch, present):
    """A skip decided at planning time (or in an earlier run of a resumed job) is rechecked:
    a missing output is produced, not reported as skipped."""
    from doc2md import jobs, mcp_documents
    policy, egress = _policy(tmp_path, monkeypatch)
    inputs, out = _inputs(tmp_path, 1)
    target = out / "a.md"
    target.write_text("earlier export\n")
    spec = mcp_documents.plan(policy, _folder_args(inputs, out))
    assert spec["items"][0]["skip"]
    if not present:
        target.unlink()
    calls = []

    def fake_convert(policy, egress, spec, item, token, progress, checkpoint):
        calls.append(item)
        return {"status": "ok"}, None
    monkeypatch.setattr(mcp_documents, "convert_one", fake_convert)
    store = jobs.JobStore(tmp_path / "store")
    job = store.create(spec)
    jobs._run(store, job, policy, egress, os.getpid())
    results = store.results(job)
    if present:
        assert not calls and results[0]["status"] == "skipped"
    else:
        assert len(calls) == 1 and not calls[0]["skip"] and results[0]["status"] == "ok"


# -- PR #12 review 6 -----------------------------------------------------------------------

def _fake_convert(calls):
    def convert_one(policy, egress, spec, item, token, progress, checkpoint):
        calls.append(item)
        target = Path(item["target"])
        target.write_text("synthetic output\n")
        return {"status": "ok", "output_path": str(target), "volumes": []}, None
    return convert_one


@pytest.mark.parametrize("recorded", ["skipped", "ok"])
def test_resume_regenerates_outputs_a_recorded_result_no_longer_has(tmp_path, monkeypatch, recorded):
    """Review 6, blocker 1: resume reused every recorded non-error result, so a job reported
    done while a skipped or converted file's output was missing."""
    from doc2md import jobs, mcp_documents
    policy, egress = _policy(tmp_path, monkeypatch)
    inputs, out = _inputs(tmp_path, 2)
    spec = mcp_documents.plan(policy, _folder_args(inputs, out))
    store = jobs.JobStore(tmp_path / "store")
    job = store.create(spec)
    a = out / "a.md"
    store.complete(job, 0, {"status": recorded, "output_path": str(a) if recorded == "ok" else None,
                            "volumes": []}, None)
    calls = []
    monkeypatch.setattr(mcp_documents, "convert_one", _fake_convert(calls))
    jobs._run(store, job, policy, egress, os.getpid())
    assert sorted(Path(c["target"]).name for c in calls) == ["a.md", "b.md"]
    assert a.read_text() == "synthetic output\n"
    assert store.row(job)["status"] == "done"


def test_resume_keeps_a_recorded_result_whose_output_is_there(tmp_path, monkeypatch):
    from doc2md import jobs, mcp_documents
    policy, egress = _policy(tmp_path, monkeypatch)
    inputs, out = _inputs(tmp_path, 1)
    spec = mcp_documents.plan(policy, _folder_args(inputs, out))
    store = jobs.JobStore(tmp_path / "store")
    job = store.create(spec)
    (out / "a.md").write_text("earlier\n")
    store.complete(job, 0, {"status": "ok", "output_path": str(out / "a.md"), "volumes": []}, None)
    calls = []
    monkeypatch.setattr(mcp_documents, "convert_one", _fake_convert(calls))
    jobs._run(store, job, policy, egress, os.getpid())
    assert not calls and (out / "a.md").read_text() == "earlier\n"


@FORK
def test_rejected_folder_request_never_recovers_outside_the_destination(tmp_path, monkeypatch):
    """Review 6, blocker 2: recovery ran before destination containment, so a request later
    refused with PATH_NOT_ALLOWED cleaned an abandoned stage behind an out/sub symlink."""
    from doc2md import mcp_documents
    from doc2md.security import PathDenied
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0, raising=False)
    inputs = tmp_path / "in"
    (inputs / "sub").mkdir(parents=True)
    note_pdf(inputs / "sub" / "a.pdf", 2, "Record a")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _killed_placeholder(inputs / "sub", elsewhere, "a.md")
    before = sorted(os.listdir(elsewhere))
    out = tmp_path / "out"
    out.mkdir()
    (out / "sub").symlink_to(elsewhere, target_is_directory=True)
    policy, _ = _policy(tmp_path, monkeypatch)
    with pytest.raises(PathDenied):
        mcp_documents.plan(policy, dict(_folder_args(inputs, out), recursive=True))
    assert sorted(os.listdir(elsewhere)) == before


@FORK
def test_resume_recovers_an_interrupted_overwrite_before_trusting_a_recorded_result(tmp_path, monkeypatch):
    """Review 7: a later overwrite killed right after claiming a.md left an empty placeholder
    there (the original safe in the backup folder). Resuming the first job trusted its
    recorded ok for a.md, then publishing b.md swept the placeholder: done, a.md missing."""
    from doc2md import jobs, mcp_documents
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0, raising=False)
    policy, egress = _policy(tmp_path, monkeypatch)
    inputs, out = _inputs(tmp_path, 2)
    spec = mcp_documents.plan(policy, _folder_args(inputs, out))
    store = jobs.JobStore(tmp_path / "store")
    job = store.create(spec)
    a = out / "a.md"
    record = export.ExportRecord()
    publish_output(inputs / "a.pdf", a, "first run output\n", record=record)
    store.complete(job, 0, {"status": "ok", "output_path": str(a), "volumes": []}, None)
    expected = export.file_identity(a)
    assert _killed_after_placeholder(lambda: publish_output(
        inputs / "a.pdf", a, "second run output\n", overwrite=True, expected=expected,
        record=export.ExportRecord(record.digest)), "a.md") == 9
    assert a.stat().st_size == 0
    calls = []
    monkeypatch.setattr(mcp_documents, "convert_one", _fake_convert(calls))
    jobs._run(store, job, policy, egress, os.getpid())
    assert sorted(Path(c["target"]).name for c in calls) == ["a.md", "b.md"]
    assert a.read_text() == "synthetic output\n"
    assert [p.read_text() for p in backups(out)] == ["first run output\n"]


@pytest.mark.parametrize("after_install", [False, True])
def test_process_death_during_volume_swap(tmp_path, after_install):
    """Exercise both sides of the NTFS directory rename without relying on fork."""
    original = _set(tmp_path, "Original")
    out = original["folder"].parent
    script = """
import os, sys
from pathlib import Path
from tests.test_volume_sets import _set, export
install = export._install
def crash(stage, source, target, directory=False):
    install(stage, source, target, directory)
    if directory and (Path(source).name == "set") == (sys.argv[2] == "True"):
        os._exit(9)
export._install = crash
_set(Path(sys.argv[1]), "Revised", overwrite=True)
"""
    env = dict(os.environ, TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path))
    child = subprocess.run([sys.executable, "-c", script, str(tmp_path), str(after_install)],
                           env=env, timeout=90)
    assert child.returncode == 9
    assert not export.recover(out)
    assert not stages(out)
    expected = ["Original", "Revised"] if after_install else ["Original"]
    assert sorted(complete_generation(folder) for folder in sets(out)) == expected
    fresh = _set(tmp_path, "Other", overwrite=True)
    assert complete_generation(fresh["folder"]) == "Other"
    assert sorted(complete_generation(folder) for folder in sets(out)) == sorted([*expected, "Other"])
