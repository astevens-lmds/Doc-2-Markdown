"""One-click local app launcher for ``doc2md app``.

Starts the loopback-only Flask server (127.0.0.1) and opens either a native
window via ``pywebview`` (BSD-3-Clause: WKWebView on macOS, Edge WebView2 on
Windows) or the default browser when pywebview/WebView2 is unavailable or
``--browser`` is requested.
"""
from __future__ import annotations

import os as _os
# Local-only: keep ONNX Runtime and Hugging Face telemetry/network off before any import.
_os.environ["ORT_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_OFFLINE"] = "1"
_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_DISABLE_UPDATE_CHECK"] = "1"
_os.environ["TRANSFORMERS_OFFLINE"] = "1"
_os.environ["DO_NOT_TRACK"] = "1"
_os.environ["OTEL_SDK_DISABLED"] = "true"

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


_WEBVIEW2_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_WEBVIEW2_SUBKEYS = (
    ("HKLM", rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_GUID}"),
    ("HKCU", rf"Software\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_GUID}"),
    ("HKLM", rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_GUID}"),
)
_WEBVIEW2_INIT_TIMEOUT_S = 15.0


def has_pywebview() -> bool:
    return importlib.util.find_spec("webview") is not None


def _pywebview_winforms_renderer() -> str | None:
    """Return pywebview's resolved Windows renderer ('edgechromium', 'mshtml', etc.) if available."""
    if sys.platform != "win32":
        return None
    try:
        from webview.platforms import winforms
    except Exception:
        return None
    renderer = getattr(winforms, "renderer", None)
    return str(renderer).lower() if renderer else None


def _disable_webview2_reputation_check(window) -> None:
    """Disable WebView2 SmartScreen URL reputation lookups for our 127.0.0.1 window.

    Uses the documented CoreWebView2Settings.IsReputationCheckingRequired SDK property.
    """
    try:
        native = getattr(window, "native", None)
        wv = getattr(native, "webview", None)
        core = getattr(wv, "CoreWebView2", None)
        settings = getattr(core, "Settings", None)
        if settings is not None and hasattr(settings, "IsReputationCheckingRequired"):
            settings.IsReputationCheckingRequired = False
    except Exception:
        pass


def webview2_version() -> str | None:
    """Return the installed Microsoft Edge WebView2 Runtime version on Windows, or None."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None
    hives = {
        "HKLM": winreg.HKEY_LOCAL_MACHINE,
        "HKCU": winreg.HKEY_CURRENT_USER,
    }
    for hive_name, subkey in _WEBVIEW2_SUBKEYS:
        try:
            with winreg.OpenKey(hives[hive_name], subkey) as key:
                version, _ = winreg.QueryValueEx(key, "pv")
        except OSError:
            continue
        if isinstance(version, str):
            cleaned = version.strip()
            if cleaned and cleaned != "0.0.0.0":
                return cleaned
    return None


def has_webview2() -> bool:
    """True when Edge WebView2 Runtime is installed on Windows (always True elsewhere)."""
    if sys.platform != "win32":
        return True
    return webview2_version() is not None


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
            if sys.platform == "win32":
                if not has_webview2():
                    print(
                        "doc2md: Microsoft Edge WebView2 Runtime not found; opening in your default browser.",
                        file=sys.stderr,
                    )
                else:
                    winforms_renderer = _pywebview_winforms_renderer()
                    if winforms_renderer is not None and winforms_renderer != "edgechromium":
                        print(
                            f"doc2md: Edge WebView2 backend unavailable (pywebview selected {winforms_renderer}); "
                            "opening in your default browser.",
                            file=sys.stderr,
                        )
                    else:
                        fallback_reason: str | None = None
                        try:
                            import webview
                            # Enable native save dialogs for blob/attachment downloads in Edge WebView2,
                            # and disable file:// URL access (--allow-file-access-from-files).
                            webview.settings["ALLOW_DOWNLOADS"] = True
                            webview.settings["ALLOW_FILE_URLS"] = False
                            window = webview.create_window(
                                "Doc-2-Markdown",
                                url,
                                width=1200,
                                height=820,
                                min_size=(860, 620),
                            )

                            start_kwargs: dict[str, object] = {"gui": "edgechromium", "debug": False}
                            events_obj = getattr(window, "events", None)
                            if window is not None and events_obj is not None:
                                loaded_event = threading.Event()
                                closed_event = threading.Event()
                                init_state: dict[str, str | None] = {"reason": None}

                                def _on_loaded():
                                    loaded_event.set()
                                    _disable_webview2_reputation_check(window)

                                def _on_closed():
                                    closed_event.set()

                                if hasattr(events_obj, "loaded"):
                                    events_obj.loaded += _on_loaded
                                if hasattr(events_obj, "closed"):
                                    events_obj.closed += _on_closed

                                def _watch_startup():
                                    active = getattr(webview, "renderer", None) or getattr(
                                        getattr(webview, "guilib", None), "renderer", None
                                    )
                                    if active and str(active).lower() != "edgechromium":
                                        init_state["reason"] = f"pywebview fell back to legacy renderer ({active})"
                                        try:
                                            window.destroy()
                                        except Exception:
                                            pass
                                        return

                                    # Hook async WebView2 init failure when exposed by EdgeChrome.
                                    try:
                                        native_wv = getattr(getattr(window, "native", None), "webview", None)
                                        if native_wv is not None and hasattr(
                                            native_wv, "CoreWebView2InitializationCompleted"
                                        ):
                                            def _on_init_done(_sender, args):
                                                if not getattr(args, "IsSuccess", True):
                                                    init_state["reason"] = "Edge WebView2 failed to initialize"
                                                    closed_event.set()
                                                    try:
                                                        window.destroy()
                                                    except Exception:
                                                        pass

                                            native_wv.CoreWebView2InitializationCompleted += _on_init_done
                                    except Exception:
                                        pass

                                    deadline = time.monotonic() + _WEBVIEW2_INIT_TIMEOUT_S
                                    while time.monotonic() < deadline:
                                        if loaded_event.is_set() or closed_event.is_set():
                                            return
                                        loaded_event.wait(0.1)

                                    if not loaded_event.is_set() and not closed_event.is_set():
                                        init_state["reason"] = "Edge WebView2 window did not finish loading"
                                        try:
                                            window.destroy()
                                        except Exception:
                                            pass

                                start_kwargs["func"] = _watch_startup

                            webview.start(**start_kwargs)
                            if window is not None and events_obj is not None:
                                fallback_reason = init_state["reason"]
                            if fallback_reason is None:
                                return 0
                            print(
                                f"doc2md: {fallback_reason}; opening in your default browser.",
                                file=sys.stderr,
                            )
                        except Exception as exc:
                            print(
                                f"doc2md: Native Edge WebView2 window unavailable ({type(exc).__name__}); "
                                "opening in your default browser.",
                                file=sys.stderr,
                            )
            else:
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
