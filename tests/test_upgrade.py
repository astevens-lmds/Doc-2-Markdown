"""Upgrading a v2.4.3 checkout must keep the user's jobs and settings together.

PR #9 review, blocking 1: with a wheel of doc2md installed in the same
interpreter, the shims imported the wheel, which read settings from the
platform folder while Flask restored jobs from the checkout. The 7-day default
then deleted a job the user's 23-day retention should have kept.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
JOB = "0123456789abcdef0123456789abcdef"


def make_checkout(root):
    """A synthetic 2.4.3 checkout upgraded in place to this tree's code."""
    checkout = root / "Doc-2-Markdown"
    checkout.mkdir()
    for name in ("app.py", "pdf_to_markdown.py", "batch_convert.py", "rag_module.py"):
        shutil.copy2(REPO / name, checkout / name)
    shutil.copytree(REPO / "src", checkout / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REPO / "frontend", checkout / "frontend")
    (checkout / "config.json").write_text(json.dumps({"retention_days": 23}))
    job = checkout / "jobs" / JOB
    job.mkdir(parents=True)
    (job / "output.md").write_text("synthetic converted record\n")
    old = time.time() - 12 * 86400
    os.utime(job / "output.md", (old, old))
    return checkout


def make_wheel_install(root):
    """Stand-in for a non-editable wheel: the package alone on a site path."""
    site = root / "site"
    shutil.copytree(REPO / "src" / "doc2md", site / "doc2md", ignore=shutil.ignore_patterns("__pycache__"))
    return site


def clean_env(root, site):
    env = {k: v for k, v in os.environ.items() if not k.startswith("DOC2MD_")}
    if os.name == "nt":
        # Windows has no v2 checkout default. Explicitly select the synthetic legacy data.
        env["DOC2MD_DATA_DIR"] = str(root / "Doc-2-Markdown")
    env.update(HOME=str(root / "home"), XDG_DATA_HOME=str(root / "home" / "xdg"),
               APPDATA=str(root / "home" / "appdata"), PYTHONPATH=str(site), PYTHONDONTWRITEBYTECODE="1")
    return env


def test_upgrade_with_installed_wheel_keeps_retention_and_jobs(tmp_path):
    pytest.importorskip("flask")
    checkout = make_checkout(tmp_path)
    site = make_wheel_install(tmp_path)
    code = ("import app, doc2md, doc2md.config as c, pathlib, json\n"
            "print(json.dumps({'pkg': str(pathlib.Path(doc2md.__file__).parent), 'data': str(getattr(c, 'DATA_DIR', c._DATA_DIR)),"
            " 'jobs': str(app.TEMP_DIR), 'logs': str(app.LOG_DIR), 'restored': sorted(app._JOBS)}))\n")
    result = subprocess.run([sys.executable, "-c", code], cwd=checkout, env=clean_env(tmp_path, site),
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout.strip().splitlines()[-1])
    assert seen["pkg"] == str((checkout / "src" / "doc2md").resolve())
    assert seen["data"] == str(checkout.resolve())
    assert seen["jobs"] == str(checkout.resolve() / "jobs")
    assert seen["logs"] == str(checkout.resolve() / "logs")
    assert seen["restored"] == [JOB]
    assert (checkout / "jobs" / JOB / "output.md").is_file()
    assert not (tmp_path / "home" / "Library").exists() and not (tmp_path / "home" / "xdg").exists()


def test_unreadable_settings_never_expire_jobs(tmp_path):
    pytest.importorskip("flask")
    checkout = make_checkout(tmp_path)
    (checkout / "config.json").write_text("{not json")
    code = "import app; print(sorted(app._JOBS))"
    result = subprocess.run([sys.executable, "-c", code], cwd=checkout,
                            env=clean_env(tmp_path, tmp_path / "nowhere"), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert JOB in result.stdout
    assert (checkout / "jobs" / JOB / "output.md").is_file()


def test_shim_refuses_a_conflicting_preloaded_package(tmp_path):
    checkout = make_checkout(tmp_path)
    site = make_wheel_install(tmp_path)
    code = ("import doc2md\n"  # the wheel, imported first by something else
            "try:\n"
            "    import pdf_to_markdown\n"
            "except ImportError as error:\n"
            "    print('refused:', 'different doc2md' in str(error))\n")
    result = subprocess.run([sys.executable, "-c", code], cwd=checkout, env=clean_env(tmp_path, site),
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "refused: True"


def test_importing_the_package_creates_no_data_folder(tmp_path):
    target = tmp_path / "data-not-yet"
    env = dict(os.environ, DOC2MD_DATA_DIR=str(target), PYTHONPATH=str(REPO / "src"))
    code = "import doc2md, doc2md.config, pdf_to_markdown"
    subprocess.run([sys.executable, "-c", code], cwd=REPO, env=env, check=True)
    assert not target.exists()
