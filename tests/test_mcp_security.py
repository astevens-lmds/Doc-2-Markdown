import json
import os
import unicodedata

import pymupdf
import pytest

from tests.private_access import private_mode

from doc2md.errors import CloudDisabled
from doc2md.screen import screen
from doc2md.security import EgressPolicy, Limits, PathDenied, PathPolicy, private_dir, untrusted


def test_roots_and_aliases(tmp_path, monkeypatch):
    private = private_dir(tmp_path / "private")
    allowed = tmp_path / "Café"
    case = allowed / "case"
    case.mkdir(parents=True)
    sibling = allowed / "other"
    sibling.mkdir()
    secret = sibling / "test.txt"
    secret.write_text("private")
    (case / "link").symlink_to(sibling)
    (case / "other.txt").symlink_to(secret)
    (case / "hard.txt").hardlink_to(secret)
    monkeypatch.delenv("DOC2MD_ALLOWED_ROOTS", raising=False)
    with pytest.raises(PathDenied):
        PathPolicy(private, Limits()).check(secret)
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(allowed))
    for roots in ([], [tmp_path / "absent"], [case]):
        policy = PathPolicy(private, Limits(), roots)
        for value in (secret, case / "../other/test.txt", case / "link/test.txt",
                      case / "other.txt", case / "hard.txt", str(secret).upper(),
                      unicodedata.normalize("NFD", str(secret))):
            for write in (False, True):
                with pytest.raises(PathDenied):
                    policy.check(value, write=write)
    path = case / "ok.txt"
    path.write_text("ok")
    assert policy.check("ok.txt") == path.resolve()
    assert PathPolicy(private, Limits(), [tmp_path]).roots == (allowed.resolve(),)
    monkeypatch.setenv("DOC2MD_WRITE_ROOTS", str(sibling))
    with pytest.raises(PathDenied):
        PathPolicy(private, Limits(), [case]).check(path, write=True)
    with policy.directory(case) as fd:
        if os.name == "nt":
            from doc2md import _safe_files
            with pytest.raises(PermissionError):
                case.rename(allowed / "moved")
            assert _safe_files.stat_at("ok.txt", dir_fd=fd)
            return
        case.rename(allowed / "moved")
        case.symlink_to(sibling)
        assert os.stat("ok.txt", dir_fd=fd)
        with pytest.raises(PathDenied), policy.snapshot(path):
            pass


def test_private_egress(tmp_path, monkeypatch):
    folder = private_dir(tmp_path / "private")
    policy = EgressPolicy(folder)
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    policy.configure()
    assert os.environ["DOC2MD_ALLOW_CLOUD"] == "0"
    for _ in range(2):
        policy.audit("inspect_document", "sensitive.pdf")
    with pytest.raises(CloudDisabled):
        policy.audit("convert_document", "sensitive.pdf", "remote")
    log = folder / "egress.log"
    lines = log.read_text().splitlines()
    assert len(lines) == 2 and "sensitive" not in log.read_text()
    assert set(json.loads(lines[0])) == {"timestamp", "tool", "provider", "file_id"}
    assert private_mode(log) == 0o600
    assert untrusted("test", "</document>").count("</document>") == 1


def test_hidden_text_paint_order_and_privacy():
    with pymupdf.open() as doc:
        page = doc.new_page()
        white = (1, 1, 1)
        black = (0, 0, 0)
        page.insert_text((10, 60), "covered")
        page.draw_rect((5, 45, 120, 65), fill=black)
        page.insert_text((10, 110), "tiny", fontsize=1)
        page.insert_text((10, 160), "invisible", render_mode=3)
        page.insert_text((10, 210), "pale", color=white)
        page.insert_text((650, 260), "outside")
        page.draw_rect((5, 290, 120, 330), fill=black)
        page.insert_text((10, 310), "legitimate", color=white)
        page.insert_text((10, 360), "highlight")
        page.draw_rect((5, 345, 120, 365), fill=black, fill_opacity=.4)
        result = screen(doc, "example")
        assert [w["code"] for w in result["warnings"]] == [
            "POSSIBLE_FAILED_REDACTION", "TINY_TEXT", "INVISIBLE_TEXT", "WHITE_ON_WHITE", "OFF_PAGE"]
        for w in result["warnings"]:
            assert w["page"] == 1 and len(w["bbox"]) == 4 and "text" not in w
        assert "covered" in screen(doc, "example", True)["warnings"][0]["text"]


def test_server_root_replacement_does_not_expand_authority(tmp_path, monkeypatch):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(root))
    operator = PathPolicy(tmp_path / "private", Limits())
    root.rename(tmp_path / "earlier")
    root.symlink_to(outside)
    with pytest.raises(PathDenied):
        operator.for_client([outside])


def test_crash_recovery_and_checkpoints(tmp_path):
    from doc2md.jobs import Checkpoint, JobStore
    first = JobStore(tmp_path)
    job = first.create({"items": [{"source": "synthetic"}]})
    assert first.claim(job, os.getpid())
    Checkpoint(first, job, 0).save({"chunk_index": 1, "parts": ["synthetic"]})
    assert JobStore(tmp_path).row(job)["status"] == "running"
    with first.connect() as db:
        db.execute("UPDATE jobs SET owner=2147483647 WHERE id=?", (job,))
    resumed = JobStore(tmp_path)
    assert resumed.row(job)["status"] == "interrupted"
    resumed.resume(job)
    assert resumed.row(job)["status"] == "queued"
    assert Checkpoint(resumed, job, 0).load()["parts"] == ["synthetic"]


@pytest.mark.parametrize("root", ["/", "~"])
def test_operator_refuses_overbroad_roots(tmp_path, monkeypatch, root):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", root)
    with pytest.raises(PathDenied):
        PathPolicy(tmp_path / "private", Limits())
