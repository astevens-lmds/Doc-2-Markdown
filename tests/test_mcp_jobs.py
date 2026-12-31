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
