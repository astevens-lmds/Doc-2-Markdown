"""Synthetic publish tests, including process death without fork."""
import errno
import os
from pathlib import Path
import subprocess
import sys

import pytest

from doc2md import _safe_files as fs, export
from tests.private_access import private_mode


class _Body:
    """A tiny paged conversion, suitable for a new process at every kill point."""

    def __init__(self, word):
        self.word = word

    def volumes(self, split_pages):
        return [1, 2]

    def iter_markdown(self, volume, count):
        yield f"{self.word} visit note {volume} of {count}\n"

    def index_markdown(self, volumes, names, split_pages):
        return self.word + "\n" + "\n".join(names)


def _publish(out, word, split):
    source, target = out / "record.pdf", out / "record.md"
    # Leave missing folders for the publisher to create. Overwrites check samefile().
    if out.is_dir():
        source.touch(exist_ok=True)
    if split:
        return export.publish_volumes(source, target, _Body(word), 1, overwrite=True)["folder"]
    return export.publish_output(source, target, word, overwrite=True)


def _check_generation(path, split):
    if not split:
        return path.read_text()
    state = export.verify_volume_set(path / "record.index.md")
    assert state["state"] == "complete" and len(state["volumes"]) == 2
    words = {(path / name).read_text().split()[0] for name in state["volumes"]}
    word, = words
    return word


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("occupied", [False, True])
def test_scanner_during_overwrite(tmp_path, monkeypatch, split, occupied):
    target = _publish(tmp_path, "Original", split)
    if fs.WINDOWS and not split:
        import win32security as ws

        def permissions():
            sd = ws.GetFileSecurity(str(target), ws.DACL_SECURITY_INFORMATION)
            assert not sd.GetSecurityDescriptorControl()[0] & ws.SE_DACL_PROTECTED
            return ws.ConvertSecurityDescriptorToStringSecurityDescriptor(
                sd, ws.SDDL_REVISION_1, ws.DACL_SECURITY_INFORMATION)

        before = permissions()
    previous = export.file_identity(target)
    install = export._install

    def busy(stage, source, dest, directory=False):
        if dest != target:
            return install(stage, source, dest, directory)
        if occupied:
            dest.write_text("another writer")
        if fs.WINDOWS:
            # A scanner holding an ordinary read handle denies FILE_SHARE_DELETE.
            with open(source / "record.vol01.md" if split else source, "rb"):
                return install(stage, source, dest, directory)
        raise PermissionError(errno.EACCES, "Busy", str(source))

    monkeypatch.setattr(export, "_install", busy)
    with pytest.raises(OSError) as caught:
        _publish(tmp_path, "Revised", split)
    assert ".doc2md-stage-" not in str(caught.value)
    backups = list(tmp_path.glob("record.volumes.replaced-*" if split else ".doc2md-replaced/*.md"))
    if occupied:
        assert target.read_text() == "another writer"
        saved, = backups
        assert str(saved) in caught.value.strerror
    else:
        assert not backups and "restored" in caught.value.strerror
        saved = target
        if fs.WINDOWS and not split:
            assert permissions() == before
    assert export.file_identity(saved) == previous
    assert _check_generation(saved, split) == "Original"


windows = pytest.mark.skipif(not fs.WINDOWS, reason="NTFS inheritance and junctions")


@windows
def test_published_acl_and_private_backups(tmp_path, monkeypatch):
    import win32security as ws

    case = tmp_path / "case"
    case.mkdir()
    # Give BUILTIN Users read access to this synthetic case, regardless of runner defaults.
    user = ws.ConvertSidToStringSid(fs._user())
    sd = ws.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:PAI(A;OICI;FA;;;{user})(A;OICI;FR;;;BU)", ws.SDDL_REVISION_1)
    ws.SetFileSecurity(str(case), ws.DACL_SECURITY_INFORMATION, sd)
    users = ws.CreateWellKnownSid(ws.WinBuiltinUsersSid, None)

    def dacl(path):
        return ws.GetFileSecurity(str(path), ws.DACL_SECURITY_INFORMATION)

    def inherited(path, *, default=None):
        sd = dacl(path)
        assert not sd.GetSecurityDescriptorControl()[0] & ws.SE_DACL_PROTECTED, path
        acl = sd.GetSecurityDescriptorDacl()
        entries = [acl.GetAce(i) for i in range(acl.GetAceCount())]
        # New directories follow CreateDirectory's default security. A parent
        # set with SetFileSecurity can pass on rights without an INHERITED_ACE
        # marker. Compare the complete DACL to a native sibling at each depth.
        if default is not None:
            def describe(descriptor):
                return ws.ConvertSecurityDescriptorToStringSecurityDescriptor(
                    descriptor, ws.SDDL_REVISION_1, ws.DACL_SECURITY_INFORMATION)
            assert describe(sd) == describe(dacl(default)), path
        required = 3 if default is not None else ws.INHERITED_ACE
        assert any(sid == users and flags & required == required and mask & 1
                   for (_, flags), mask, sid in entries), (path, entries)

    install = export._install

    def check_stage(stage, source, target, directory=False):
        if source.parent == stage.path:
            assert private_mode(stage.path) == 0o700
            assert private_mode(source) == (0o700 if directory else 0o600)
            if directory:
                assert all(private_mode(child) == 0o600 for child in source.iterdir())
        return install(stage, source, target, directory)

    monkeypatch.setattr(export, "_install", check_stage)
    out = case / "sub" / "output"
    inherited(_publish(out, "Original", False))
    default = case / "ordinary" / "output"
    default.mkdir(parents=True)
    inherited(out.parent, default=default.parent)
    inherited(out, default=default)
    inherited(_publish(out, "Revised", False))
    replaced = out / export.REPLACED_FOLDER
    backup, = replaced.iterdir()
    assert private_mode(replaced) == 0o700 and private_mode(backup) == 0o600
    folder = _publish(out, "Original", True)
    inherited(folder)
    for child in folder.iterdir():
        inherited(child)
    # Like the web app's review bundle, publishing inside a private job stays private.
    job = case / "job"
    fs.mkdir(job, 0o700)
    assert private_mode(_publish(job, "Review", False)) == 0o600
    volumes = _publish(job, "Review", True)
    assert private_mode(volumes) == 0o700
    assert all(private_mode(child) == 0o600 for child in volumes.iterdir())


def _crash_publish(out, split, kill_after):
    count = 0

    def hook(fn):
        def step(*args, **kwargs):
            nonlocal count
            result = fn(*args, **kwargs)
            if fn is not original_open or args[1] & os.O_EXCL:
                count += 1
                if count == kill_after:
                    os._exit(9)
            return result
        return step

    original_open = fs.open
    for name in ("replace", "mkdir", "rmdir", "unlink", "remove_verified", "open", "export_acl"):
        setattr(fs, name, hook(getattr(fs, name)))
    export._rename_noreplace = hook(export._rename_noreplace)
    _publish(out, "Revised", split)


@pytest.mark.parametrize("split", [False, True])
def test_native_publish_death_at_every_step(tmp_path, monkeypatch, split):
    monkeypatch.setattr(export, "ABANDONED_AGE", 0.0)
    program = """
import sys
from pathlib import Path
from tests.test_windows_publish import _crash_publish
_crash_publish(Path(sys.argv[1]), sys.argv[2] == "True", int(sys.argv[3]))
"""
    for step in range(1, 100):
        out = tmp_path / str(step)
        target = _publish(out, "Original", split)
        child = subprocess.run([sys.executable, "-c", program, str(out), str(split), str(step)], timeout=60)
        assert child.returncode in (0, 9), step
        # Windows also counts exclusive creates of the Markdown and journal
        # files. A kill before the hash is committed must leave those bytes.
        unrecorded = {}
        for stage in out.glob(".doc2md-stage-*"):
            recorded = export._load_journal(stage).get("files", {})
            for path in stage.rglob("*"):
                if (path.is_file() and path.name not in (".journal", ".lock")
                        and path.relative_to(stage).as_posix() not in recorded):
                    unrecorded[path] = path.read_bytes()
        export.publish_output(out / "other.txt", out / "other.md", "unrelated")
        stages = list(out.glob(".doc2md-stage-*"))
        assert bool(stages) == bool(unrecorded), step
        assert {p: p.read_bytes() for stage in stages for p in stage.rglob("*")
                if p.is_file() and p.name not in (".journal", ".lock")} == unrecorded, step
        saved = list(out.glob("record.volumes.replaced-*" if split else ".doc2md-replaced/*.md"))
        if target.exists():
            saved.append(target)
        generations = sorted(_check_generation(path, split) for path in saved)
        assert generations in (["Original"], ["Original", "Revised"]), step
        assert _check_generation(_publish(out, "Retry", split), split) == "Retry"
        if not child.returncode:
            assert step > 8 and generations == ["Original", "Revised"]
            break
    else:
        pytest.fail("The publish never completed")


@windows
def test_junction_request_cannot_recover_an_outside_stage(tmp_path, monkeypatch):
    from doc2md import mcp_documents
    from doc2md.security import PathDenied
    from tests.test_volume_sets import _folder_args, _policy, note_pdf

    inputs, out, outside = (tmp_path / name for name in ("in", "out", "elsewhere"))
    (inputs / "sub").mkdir(parents=True)
    note_pdf(inputs / "sub" / "a.pdf", 2, "Synthetic")
    out.mkdir()
    outside.mkdir()
    program = """
import os, sys
from doc2md import export
stage = export._Stage.create(sys.argv[1])
file = stage / ".new-a.md"
stage.keep(file, export._write_stage(file, "synthetic"))
os._exit(9)
"""
    assert subprocess.run([sys.executable, "-c", program, str(outside)], timeout=30).returncode == 9
    staged, = outside.glob(".doc2md-stage-*/.new-a.md")
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(out / "sub"), str(outside)], check=True)
    policy, _ = _policy(tmp_path, monkeypatch)
    with pytest.raises(PathDenied):
        mcp_documents.plan(policy, dict(_folder_args(inputs, out), recursive=True))
    assert staged.read_text() == "synthetic"
    export.recover(outside)
    assert not staged.exists()  # a real recovery would have removed it
