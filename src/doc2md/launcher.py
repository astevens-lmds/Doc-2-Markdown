"""One-click local app launcher for ``doc2md app``.

Starts the loopback-only Flask server and opens either a native macOS window
via ``pywebview`` (BSD-3-Clause, WKWebView, local-only) or the default browser.
"""
from __future__ import annotations

import os as _os
# Local-only: keep ONNX Runtime and Hugging Face telemetry/network off before any import.
_os.environ["ORT_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_OFFLINE"] = "1"
_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"

import importlib.util
import signal
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

DEFAULT_PORT = 5005


def find_app_dir() -> Path:
    """Locate the directory containing ``app.py`` and ``frontend/``."""
    candidates = []
    env_dir = _os.environ.get("DOC2MD_APP_DIR")
    if env_dir:
        candidates.append(Path(env_dir).expanduser())
    # Source checkout or editable install: src/doc2md/launcher.py -> repo root.
    candidates.append(Path(__file__).resolve().parents[2])
    candidates.append(Path.cwd())
    for folder in candidates:
        if (folder / "app.py").is_file() and (folder / "frontend" / "index.html").is_file():
            return folder.resolve()
    raise FileNotFoundError(
        "Could not locate app.py and frontend/. Run 'doc2md app' from the Doc-2-Markdown "
        "folder or set DOC2MD_APP_DIR."
    )


def pick_port(preferred: int | None = None) -> int:
    """Return ``preferred`` if free on 127.0.0.1, else pick an ephemeral loopback port."""
    if preferred is not None and preferred > 0:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", preferred))
                return sock.getsockname()[1]
            except OSError:
                pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _load_flask_app(app_dir: Path):
    """Import ``app.py`` from ``app_dir`` with repo shims on sys.path."""
    app_dir_str = str(app_dir)
    if app_dir_str not in sys.path:
        sys.path.insert(0, app_dir_str)
    spec = importlib.util.spec_from_file_location("doc2md_web_app", app_dir / "app.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {app_dir / 'app.py'}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.app


def _wait_ready(url: str, timeout: float = 20.0) -> bool:
    """Poll the loopback status endpoint directly (bypassing any OS proxies)."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(f"{url}/api/status", timeout=1.0) as resp:
                if resp.status == 200 and b'"online"' in resp.read():
                    return True
        except Exception:
            pass
        time.sleep(0.1)
    return False


def has_pywebview() -> bool:
    return importlib.util.find_spec("webview") is not None


def run_app(*, port: int | None = None, browser: bool = False, no_open: bool = False) -> int:
    """Start the local web server on 127.0.0.1 and open the UI window."""
    try:
        from werkzeug.serving import make_server
    except ImportError:
        print(
            "doc2md: Flask is required for the local app. Install with: pip install 'lmds-doc2md[app]'",
            file=sys.stderr,
        )
        return 1

    try:
        app_dir = find_app_dir()
    except FileNotFoundError as exc:
        print(f"doc2md: {exc}", file=sys.stderr)
        return 1

    explicit_port = port is not None
    requested = port if port is not None else int(_os.environ.get("DOC2MD_PORT", str(DEFAULT_PORT)))
    if explicit_port:
        chosen = requested
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", chosen))
            except OSError:
                print(f"doc2md: Port {chosen} is already in use. Choose another port with --port.", file=sys.stderr)
                return 1
    else:
        chosen = pick_port(requested)

    flask_app = _load_flask_app(app_dir)
    server = make_server("127.0.0.1", chosen, flask_app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    url = f"http://127.0.0.1:{chosen}"
    if not _wait_ready(url):
        server.shutdown()
        print("doc2md: Timed out waiting for the local server to start.", file=sys.stderr)
        return 1

    print(f"Doc-2-Markdown running locally at {url} (local only — nothing leaves this computer)", file=sys.stderr)

    stop_event = threading.Event()

    def _stop(*_args):
        stop_event.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)

    try:
        if not no_open and not browser and has_pywebview():
            import webview
            # Enable native save dialogs for blob/attachment downloads in WKWebView.
            # Downloads still go exclusively through the token-protected, digest-verified endpoints.
            webview.settings["ALLOW_DOWNLOADS"] = True
            webview.create_window(
                "Doc-2-Markdown",
                url,
                width=1200,
                height=820,
                min_size=(860, 620),
            )
            webview.start(debug=False)
            return 0
        if not no_open:
            webbrowser.open(url)
        while not stop_event.is_set():
            stop_event.wait(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    return 0
