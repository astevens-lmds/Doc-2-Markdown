"""Synthetic paths only. The sole SMB server used here is the runner itself."""
import os
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace

import pytest

import app
import doc2md
from doc2md import _safe_files as fs, batch, cli, export, mcp_documents, mcp_server
from doc2md.checkpoints import FileCheckpointStore
from doc2md.engine.slots import SlotPool
from doc2md.security import Limits, PathDenied, PathPolicy, private_dir
from tests.private_access import private_mode
from tests.test_api import web  # noqa: F401


windows = pytest.mark.skipif(not fs.WINDOWS, reason="Windows drive mappings and ACLs")


def test_cloud_tag_allowlist():
    info = SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
    assert fs.reparse(info)  # no tag
    for variant in range(16):
        info.st_reparse_tag = 0x9000001A | (variant << 12)
        assert not fs.reparse(info)
        info.st_reparse_tag |= 0x20000000
        assert fs.reparse(info)
    for tag in (0, 0xA0000003, 0xA000000C, 0x80000013, 0x9001001A, 0x9000001B):
        info.st_reparse_tag = tag
        assert fs.reparse(info)


@windows
def test_handle_tag_checked_without_following(tmp_path, monkeypatch):
    # Exercise the actual FileAttributeTagInfo query on a junction, then
    # substitute the tags of synthetic cloud placeholders on a normal file.
    folder = tmp_path / "folder"
    folder.mkdir()
    junction = tmp_path / "link"
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(folder)], check=True)
    with pytest.raises(PermissionError, match="junctions"):
        fs.resolved_directory(junction)
    src = folder / "record.txt"
    src.write_bytes(b"synthetic")
    native = fs.wf.GetFileInformationByHandle

    def reparse(handle):
        info = native(handle)
        return (info[0] | stat.FILE_ATTRIBUTE_REPARSE_POINT, *info[1:])

    monkeypatch.setattr(fs.wf, "GetFileInformationByHandle", reparse)
    monkeypatch.setattr(fs, "_handle_tag", lambda handle: 0x9000F01A)
    with fs.read_source(src) as stream:
        assert stream.read() == b"synthetic"
    monkeypatch.setattr(fs, "_handle_tag", lambda handle: 0xA000000C)
    with pytest.raises(PermissionError):
        fs.read_source(src)


@pytest.fixture
def subst(tmp_path):
    import win32api
    drives = win32api.GetLogicalDrives()
    letter = next(c + ":" for c in "SPQXYZ" if not drives & (1 << (ord(c) - 65)))
    subprocess.run(["subst", letter, str(tmp_path)], check=True)
    try:
        yield Path(letter + "\\")
    finally:
        subprocess.run(["subst", letter, "/d"], check=True)


@windows
@pytest.mark.parametrize("kind", ["subst", "unc"])
def test_drive_access_and_settings(kind, request, tmp_path, monkeypatch, web):
    if kind == "subst":
        drive = request.getfixturevalue("subst")
    else:
        drive = Path(r"\\localhost" + "\\" + tmp_path.drive[0] + "$", *tmp_path.parts[1:])
    local = tmp_path / "Clients"
    local.mkdir()
    root = drive / local.name
    source = root / "note.txt"
    (local / source.name).write_text("Synthetic note")
    (tmp_path / "other.txt").write_text("Other")
    with fs.pin(root) as pinned:
        assert pinned.path.samefile(local)
        if kind == "subst":
            assert pinned.path == local.resolve()
        with os.fdopen(fs.open(source.name, os.O_RDONLY, dir_fd=pinned), "rb") as stream:
            assert stream.read() == b"Synthetic note"
    result = doc2md.convert(source)
    try:
        assert "Synthetic note" in result.markdown
    finally:
        result.release()

    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(root))
    monkeypatch.setenv("DOC2MD_WRITE_ROOTS", str(root))
    policy = PathPolicy(private_dir(tmp_path / "private"), Limits()).for_client([root])
    assert policy.roots and policy.writes
    assert fs.checked_path(source).samefile(local / source.name)
    with monkeypatch.context() as patch:
        def no_realpath(*args, **kwargs):
            pytest.fail("re-resolved an already checked Windows path")
        patch.setattr(Path, "resolve", no_realpath)
        try:
            authorized = policy.check(source)
        except PathDenied as error:
            if error.__context__ is not None:
                raise error.__context__
            raise
    assert authorized.samefile(local / source.name)
    assert policy.check(root / "new.md", write=True).parent.samefile(local)
    assert policy.check(root / "new" / "sub" / "note.md", write=True).parents[2].samefile(local)
    with pytest.raises(PathDenied):
        policy.check(root / "new" / "sub" / "note.md")
    # Even a local private directory reached by its share or drive alias
    # stays off limits under a broader operator root.
    if kind == "unc":
        monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(drive))
        with pytest.raises(PathDenied):
            PathPolicy(policy.private, Limits()).check(drive / "private", directory=True)
    with pytest.raises(PathDenied):
        policy.check(drive / "other.txt")
    with pytest.raises(PathDenied):
        policy.check(root / ".." / "other.txt")
    typed = str(root) + "\\"
    response = web.post("/api/config", json={"input_roots": [typed]})
    assert response.status_code == 200, response.text
    assert web.get("/api/config").json["input_roots"] == [typed]
    assert "input_root_targets" not in response.json["config"]
    assert web.post("/api/inspect", json={"path": str(root)}).json["file_count"] == 1
    assert web.post("/api/inspect", json={"path": str(source)}).status_code == 200
    assert web.post("/api/inspect", json={"path": str(drive / "other.txt")}).status_code == 400
    assert web.post("/api/config", json={"input_roots": [root.anchor]}).status_code == 400

    # Check real locking and collision handling through both spellings.
    with export.destination_lock(root):
        with pytest.raises(BlockingIOError):
            with export.destination_lock(local, timeout=0):
                pytest.fail("acquired a live lock through an alias")
    claims = []
    check = export._placeholder_intact

    def observe(target, claimed, directory):
        claims.append(target.name)
        return check(target, claimed, directory)

    monkeypatch.setattr(export, "_placeholder_intact", observe)
    target = root / "out.md"
    export.publish_output(source, target, "First")
    assert bool(claims) == (kind == "unc")
    with pytest.raises(FileExistsError):
        export.publish_output(source, target, "Collision")
    assert (local / "out.md").read_text() == "First"
    export.publish_output(source, target, "Second", overwrite=True)
    backup, = (local / export.REPLACED_FOLDER).iterdir()
    assert backup.read_text() == "First" and private_mode(backup) == 0o600
    assert target.read_text() == "Second"


@windows
def test_remapped_subst_never_grants_new_tree(tmp_path, subst, monkeypatch, web):
    for parent in (tmp_path, tmp_path / "other"):
        (parent / "Clients").mkdir(parents=True)
        (parent / "Clients" / "case.txt").write_text(parent.name)
    root = subst / "Clients"
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(root))
    policy = PathPolicy(tmp_path / "private", Limits())
    assert web.post("/api/config", json={"input_roots": [str(root)]}).status_code == 200
    with fs.pin(root) as ref:
        subprocess.run(["subst", subst.drive, "/d"], check=True)
        subprocess.run(["subst", subst.drive, str(tmp_path / "other")], check=True)
        with os.fdopen(fs.open("case.txt", os.O_RDONLY, dir_fd=ref), "r") as stream:
            assert stream.read() == tmp_path.name
    assert policy.check(root / "case.txt").samefile(tmp_path / "Clients" / "case.txt")
    assert not app._allowed_roots(app.load_config())
    assert web.post("/api/inspect", json={"path": str(root / "case.txt")}).status_code == 400


@windows
@pytest.mark.parametrize("frontend", ["cli", "mcp"])
def test_retry_after_inheritance_failure(frontend, tmp_path, monkeypatch, capsys):
    import win32security as ws
    source = tmp_path / "input.txt"
    source.write_text("Synthetic record")
    target = tmp_path / "output.md"
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(tmp_path))
    policy = PathPolicy(private_dir(tmp_path / "private"), Limits())

    def publish(failing):
        if frontend == "cli":
            code = cli.main(["convert", str(source), "-o", str(target), "--overwrite"])
            assert code == int(failing), capsys.readouterr()
        else:
            spec = mcp_documents.plan(policy, dict(mode="local_ocr", path=str(source),
                                                  output=dict(path=str(target), overwrite=True)))
            result = SimpleNamespace(body="Synthetic record", failed_pages=[])
            if failing:
                with pytest.raises(PermissionError, match="inherit"):
                    mcp_documents._publish(policy, spec, spec["items"][0], result)
            else:
                mcp_documents._publish(policy, spec, spec["items"][0], result)

    with monkeypatch.context() as patch:
        def busy(*args, **kwargs):
            raise PermissionError("busy")
        patch.setattr(fs, "export_acl", busy)
        publish(True)
    assert private_mode(target) == 0o600
    assert export.ExportRecord(batch.read_manifest(tmp_path)[target.name]).matches(target)
    publish(False)
    descriptor = ws.GetFileSecurity(str(target), ws.DACL_SECURITY_INFORMATION)
    assert not descriptor.GetSecurityDescriptorControl()[0] & ws.SE_DACL_PROTECTED
    backup, = (tmp_path / export.REPLACED_FOLDER).iterdir()
    assert private_mode(backup) == 0o600
    target.write_text("Unrecorded edits")
    assert cli.main(["convert", str(source), "-o", str(target), "--overwrite"]) == 1
    assert target.read_text() == "Unrecorded edits"
    assert "Enable inheritance" in capsys.readouterr().err
    assert "rename it" in mcp_server.failure("OUTPUT_EXISTS").structured_content["message"]


@windows
def test_precreated_private_folders_give_recovery_steps(tmp_path):
    folder = tmp_path / "precreated"
    folder.mkdir()
    for error, operation in [(PathDenied, lambda: private_dir(folder)),
                             (PermissionError, lambda: SlotPool(folder, 1)._ensure()),
                             (ValueError, lambda: FileCheckpointStore(folder).save({}))]:
        with pytest.raises(error, match="let doc2md create"):
            operation()
    assert not list(folder.iterdir())


@windows
def test_smb_claim_cleanup_checks_identity_and_bytes_on_delete_handle(tmp_path, monkeypatch):
    claim = tmp_path / "empty.md"
    claim.touch()
    claimed = export.file_identity(claim)
    # Simulate a swap after the path-based check and before opening for deletion.
    with monkeypatch.context() as patch:
        patch.setattr(export, "_placeholder_intact", lambda *args: True)
        claim.rename(tmp_path / "previous")
        claim.touch()
        assert not export._drop_placeholder(claim, claimed, False)
        new = export.file_identity(claim)
        claim.write_bytes(b"someone else's bytes")
        assert not export._drop_placeholder(claim, new, False)
        assert claim.read_bytes() == b"someone else's bytes"
    assert export._drop_placeholder(tmp_path / "previous", claimed, False)
    assert not (tmp_path / "previous").exists()
