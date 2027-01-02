"""Tests for Phase 6b Windows launcher, native WebView2 window, installer, and Show in Explorer."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

TELEMETRY_VARS = (
    "ORT_DISABLE_TELEMETRY",
    "HF_HUB_OFFLINE",
    "HF_HUB_DISABLE_TELEMETRY",
    "HF_HUB_DISABLE_UPDATE_CHECK",
    "TRANSFORMERS_OFFLINE",
    "DO_NOT_TRACK",
    "OTEL_SDK_DISABLED",
)


def test_windows_launchers_set_telemetry_off_and_never_allow_cloud():
    cmd = (ROOT / "Doc2MD.cmd").read_text(encoding="utf-8")
    ps1 = (ROOT / "start_windows.ps1").read_text(encoding="utf-8")
    launcher_src = (ROOT / "src" / "doc2md" / "launcher.py").read_text(encoding="utf-8")

    for var in TELEMETRY_VARS:
        assert f'{var}=' in cmd, f"Missing {var} in Doc2MD.cmd"
        assert f"$env:{var}" in ps1, f"Missing {var} in start_windows.ps1"
        assert f'_os.environ["{var}"]' in launcher_src, f"Missing {var} in launcher.py"

    # Neither launcher may ever set DOC2MD_ALLOW_CLOUD.
    assert "DOC2MD_ALLOW_CLOUD=" not in cmd
    assert not re.search(r"\$env:DOC2MD_ALLOW_CLOUD\s*=", ps1)
    assert "DOC2MD_ALLOW_CLOUD" not in launcher_src


def test_windows_installer_invariants():
    iss = (ROOT / "windows" / "Doc-2-Markdown.iss").read_text(encoding="utf-8")
    build_ps1 = (ROOT / "windows" / "build_windows_installer.ps1").read_text(encoding="utf-8")

    # Per-user, no admin rights.
    assert "PrivilegesRequired=lowest" in iss
    assert r"DefaultDirName={localappdata}\Programs\{#MyAppName}" in iss

    # Binding constraint: installer must NEVER pre-create or delete %LOCALAPPDATA%\Doc-2-Markdown.
    assert "[Dirs]" not in iss
    non_comment_lines = [line.strip() for line in iss.splitlines() if line.strip() and not line.strip().startswith(";")]
    for line in non_comment_lines:
        assert r"{localappdata}\Doc-2-Markdown" not in line, f"Forbidden private data dir reference: {line}"
        assert r"{localappdata}\{#MyAppName}" not in line, f"Forbidden private data dir reference: {line}"

    # Checks WebView2 (official GUID) and Tesseract, offers official URLs, no silent downloads.
    assert "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" in iss
    assert "https://go.microsoft.com/fwlink/p/?LinkId=2124703" in iss
    assert "https://github.com/UB-Mannheim/tesseract/wiki" in iss
    assert "WebView2Check.Checked := False" in iss
    assert "TesseractCheck.Checked := False" in iss
    assert "PythonCheck.Checked := False" in iss
    assert "not WizardSilent()" in iss
    assert "-SetupModels" in iss and "unchecked skipifsilent" in iss

    # Uninstaller cleans program folder only, never user data or exports.
    assert "[UninstallDelete]" in iss
    assert 'Name: "{app}"' in iss

    # Build script enforces allowlist and refuses reparse points.
    assert "Assert-NotReparsePoint" in build_ps1
    assert ".doc2md-installed" in build_ps1


def test_start_windows_refuses_venv_inside_private_data_dir():
    ps1 = (ROOT / "start_windows.ps1").read_text(encoding="utf-8")
    assert "Refusing to place virtual environment inside doc2md's private data folder" in ps1
    assert 'Join-Path $env:LOCALAPPDATA "Doc-2-Markdown"' in ps1


def test_launcher_windows_webview2_native_window(monkeypatch):
    from doc2md import launcher

    events = []
    fake_webview = types.ModuleType("webview")
    fake_webview.settings = {"ALLOW_DOWNLOADS": False}
    fake_webview.create_window = lambda title, url, **kw: events.append(("create_window", url, kw))
    fake_webview.start = lambda **kw: events.append(("start", dict(fake_webview.settings), kw))

    class FakeServer:
        def serve_forever(self):
            pass

        def shutdown(self):
            events.append(("shutdown",))

    monkeypatch.setattr(launcher.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(launcher, "has_pywebview", lambda: True)
    monkeypatch.setattr(launcher, "has_webview2", lambda: True)
    monkeypatch.setattr(launcher, "_load_flask_app", lambda _d: object())
    monkeypatch.setattr(launcher, "_wait_ready", lambda _u: True)
    monkeypatch.setattr("werkzeug.serving.make_server", lambda host, port, *_a, **_kw: (
        events.append(("bind", host, port)) or FakeServer()
    ))

    rc = launcher.run_app(port=None, browser=False, no_open=False)
    assert rc == 0
    assert any(e[0] == "bind" and e[1] == "127.0.0.1" for e in events)
    start_events = [e for e in events if e[0] == "start"]
    assert len(start_events) == 1
    assert start_events[0][1]["ALLOW_DOWNLOADS"] is True
    assert start_events[0][2]["gui"] == "edgechromium"
    assert start_events[0][2]["debug"] is False


@pytest.mark.parametrize("reason", ["missing_webview2", "start_raises", "browser_flag"])
def test_launcher_windows_falls_back_to_default_browser(monkeypatch, reason):
    from doc2md import launcher

    opened_urls = []
    webview_called = []
    fake_webview = types.ModuleType("webview")
    fake_webview.settings = {}
    fake_webview.create_window = lambda *a, **kw: webview_called.append("create")

    def failing_start(**kw):
        webview_called.append(("start", kw))
        raise RuntimeError("WebView2 failed to initialize")

    fake_webview.start = failing_start

    class FakeServer:
        def serve_forever(self):
            pass

        def shutdown(self):
            pass

    def fake_open(url):
        import signal
        opened_urls.append(url)
        signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(launcher.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(launcher, "has_pywebview", lambda: True)
    monkeypatch.setattr(launcher, "has_webview2", lambda: reason != "missing_webview2")
    monkeypatch.setattr(launcher, "_load_flask_app", lambda _d: object())
    monkeypatch.setattr(launcher, "_wait_ready", lambda _u: True)
    monkeypatch.setattr(launcher.webbrowser, "open", fake_open)
    monkeypatch.setattr("werkzeug.serving.make_server", lambda *_a, **_kw: FakeServer())

    rc = launcher.run_app(port=None, browser=(reason == "browser_flag"), no_open=False)
    assert rc == 0
    assert len(opened_urls) == 1 and opened_urls[0].startswith("http://127.0.0.1:")
    if reason in ("missing_webview2", "browser_flag"):
        assert webview_called == []
    else:
        assert webview_called[0] == "create"


def test_webview2_registry_detection(monkeypatch):
    from doc2md import launcher

    monkeypatch.setattr(launcher.sys, "platform", "win32")

    class FakeKey:
        def __init__(self, val):
            self.val = val

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    fake_winreg = types.ModuleType("winreg")
    fake_winreg.HKEY_LOCAL_MACHINE = 1
    fake_winreg.HKEY_CURRENT_USER = 2

    state = {"pv": "132.0.2957.115"}

    def fake_open_key(hive, subkey):
        if state["pv"] is None:
            raise FileNotFoundError(subkey)
        return FakeKey(state["pv"])

    fake_winreg.OpenKey = fake_open_key
    fake_winreg.QueryValueEx = lambda key, name: (key.val, 1)
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

    assert launcher.webview2_version() == "132.0.2957.115"
    assert launcher.has_webview2() is True

    state["pv"] = "0.0.0.0"
    assert launcher.webview2_version() is None
    assert launcher.has_webview2() is False

    state["pv"] = None
    assert launcher.webview2_version() is None
    assert launcher.has_webview2() is False


@pytest.mark.skipif(os.name != "nt", reason="Windows staging build script runs on Windows")
def test_windows_installer_staging_manifest(tmp_path):
    stage = tmp_path / "stage"
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    assert pwsh
    res = subprocess.run(
        [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(ROOT / "windows" / "build_windows_installer.ps1"),
         "-StageOnly", "-StageOutputDir", str(stage)],
        capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stderr
    files = {str(p.relative_to(stage)).replace("\\", "/") for p in stage.rglob("*") if p.is_file()}
    assert "Doc2MD.cmd" in files
    assert "start_windows.ps1" in files
    assert "app.py" in files
    assert ".doc2md-installed" in files
    assert "windows/check_prereqs.ps1" in files
    assert "frontend/index.html" in files
    assert "frontend/favicon.svg" in files
    assert "src/doc2md/__init__.py" in files
    assert not any(f.endswith((".pyc", ".pdf", ".log")) for f in files)
    assert not any(f.startswith(("tests/", "jobs/", "logs/", "docling-slots/", "page-slots/")) for f in files)


def test_show_in_explorer_comma_path_retries_on_sta_thread(monkeypatch, tmp_path):
    """Show in Explorer must recover if the Flask worker thread already uses MTA (e.g. under WebView2)."""
    import threading
    import app

    target = tmp_path / "Smith,John.md"
    target.write_text("synthetic", encoding="utf-8")

    class FakeComError(Exception):
        pass

    caller_tid = threading.get_ident()
    seen_tids = []
    coinit_calls = []

    fake_pythoncom = types.ModuleType("pythoncom")
    fake_pythoncom.com_error = FakeComError

    def fake_coinit():
        tid = threading.get_ident()
        coinit_calls.append(tid)
        if tid == caller_tid:
            raise FakeComError(-2147417850, "Cannot change thread mode after it is set.")

    fake_pythoncom.CoInitialize = fake_coinit
    fake_pythoncom.CoUninitialize = lambda: None

    fake_shell = types.ModuleType("win32com.shell.shell")
    fake_shell.SHILCreateFromPath = lambda p, flags: (["dir", "item"], 0)
    fake_shell.SHOpenFolderAndSelectItems = lambda folder, items, flags: seen_tids.append(
        (threading.get_ident(), folder, items)
    )

    fake_win32com_shell = types.ModuleType("win32com.shell")
    fake_win32com_shell.shell = fake_shell
    fake_win32com = types.ModuleType("win32com")
    fake_win32com.shell = fake_win32com_shell

    monkeypatch.setitem(sys.modules, "pythoncom", fake_pythoncom)
    monkeypatch.setitem(sys.modules, "win32com", fake_win32com)
    monkeypatch.setitem(sys.modules, "win32com.shell", fake_win32com_shell)

    app._show_in_explorer(target)
    assert len(seen_tids) == 1
    assert seen_tids[0][0] != caller_tid
    assert len(coinit_calls) == 2

