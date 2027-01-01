"""Synthetic restart, crash and lifecycle tests for local MCP sessions."""
import os
import subprocess
import sys

import pytest

from doc2md.jobs import JobStore


@pytest.mark.parametrize("foreign", [True, False], ids=["foreign-user", "same-user"])
def test_restart_after_pid_reuse(tmp_path, monkeypatch, foreign):
    store = JobStore(tmp_path)
    job = store.create({"items": [{"source": "synthetic"}]})
    assert store.claim(job, os.getpid())
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                          stdin=subprocess.PIPE) as unrelated:
        with store.connect() as db:
            db.execute("UPDATE jobs SET owner=? WHERE id=?", (unrelated.pid, job))
        if foreign:
            def denied(pid, signal):
                assert pid == unrelated.pid and signal == 0
                raise PermissionError()
            monkeypatch.setattr(os, "kill", denied)
        restarted = JobStore(tmp_path)
        assert restarted.row(job)["status"] == "interrupted"
        restarted.resume(job)
        assert restarted.row(job)["status"] == "queued"


def test_pre_upgrade_active_row_has_no_proof_of_ownership(tmp_path):
    store = JobStore(tmp_path)
    job = store.create({"items": []})
    with store.connect() as db:
        db.execute("ALTER TABLE jobs DROP COLUMN owner_start")
    restarted = JobStore(tmp_path)
    assert restarted.row(job)["status"] == "interrupted"
    restarted.resume(job)
    assert JobStore(tmp_path).row(job)["status"] == "queued"


def test_recovery_sweeps_only_abandoned_source_copies(tmp_path, monkeypatch):
    from doc2md.security import Limits, PathPolicy
    store = JobStore(tmp_path)
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(tmp_path))
    policy = PathPolicy(store.folder, Limits())
    source = tmp_path / "source.txt"
    source.write_text("synthetic")
    stale = store.folder / "tmp12345678"
    stale.mkdir(mode=0o700)
    (stale / source.name).write_bytes(source.read_bytes())
    (store.folder / "tmpabcdefgh").symlink_to(tmp_path)
    with policy.snapshot(source) as active:
        JobStore(tmp_path)
        assert active.read_text() == "synthetic"
        assert not stale.exists()
        assert source.read_text() == "synthetic"
    assert not active.exists()


@pytest.mark.parametrize("days,expired", [(1, True), (3, False), (0, False), ("bad", False)])
def test_job_retention_uses_settings_and_preserves_live_jobs(tmp_path, monkeypatch, days, expired):
    import time
    from doc2md import config
    from doc2md.jobs import Checkpoint
    monkeypatch.setattr(config, "load_config", lambda: {"retention_days": days})
    store = JobStore(tmp_path)
    spec = {"items": [{"source": "synthetic"}]}
    old = store.create(spec)
    store.complete(old, 0, {"status": "ok"}, "synthetic text")
    Checkpoint(store, old, 1).save({"parts": ["synthetic"]})
    store.update(old, "cancelled")
    active = store.create(spec)
    with store.connect() as db:
        db.execute("UPDATE jobs SET updated=?", (time.time() - 2 * 86400,))
    recent = store.create(spec)
    store.update(recent, "done")
    restarted = JobStore(tmp_path)
    assert set(restarted.ids()) == ({active, recent} if expired else {active, recent, old})
    with restarted.connect() as db:
        assert db.execute("SELECT count(*) FROM files WHERE job=?", (old,)).fetchone()[0] == (0 if expired else 2)


def test_restart_sweeps_scratch_left_by_a_killed_server(tmp_path):
    # PR #12 review: OCR page images of killed workers must not outlive a server restart.
    store = JobStore(tmp_path)
    job = store.create({"items": []})
    pages = store.page_store(job, 0)
    live, live_lock = pages.scratch()         # a conversion still running
    dead, dead_lock = pages.scratch()
    (dead / "tess_page.png").write_bytes(b"synthetic")
    os.close(dead_lock)                       # its owner was killed
    assert dead.is_dir()
    JobStore(tmp_path)
    assert not dead.exists() and live.is_dir()
    pages.remove_scratch(live, live_lock)
    assert not live.exists()
