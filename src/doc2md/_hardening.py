"""Process hardening shared by MCP job workers and page-window workers.

Every process that touches document bytes on doc2md's behalf runs with:
local-only network (an audit hook refuses any non-loopback connect or DNS
lookup), a private umask, telemetry kill switches, single-threaded Tesseract
and no stdout. A parent-death watchdog makes orphaned workers exit.
"""
from __future__ import annotations

import ipaddress
import logging
import multiprocessing
import os
import sys
import threading

LOCAL_ENV = {
    "ORT_DISABLE_TELEMETRY": "1",
    "HF_HUB_OFFLINE": "1",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "HF_HUB_DISABLE_UPDATE_CHECK": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "DO_NOT_TRACK": "1",
    "OTEL_SDK_DISABLED": "true",
}


def local_onnx():
    """Load ORT only on demand, disabling Windows ETW before any session exists."""
    os.environ["ORT_DISABLE_TELEMETRY"] = "1"
    try:
        import onnxruntime as ort
    except ModuleNotFoundError as error:
        if error.name != "onnxruntime":
            raise
        return None
    if os.name == "nt":
        ort.disable_telemetry_events()
    return ort


def before_onnx_import():
    """Windows also needs ORT's API switch before importing a library using ORT."""
    if os.name == "nt":
        local_onnx()


def local_network(event, args):
    """Audit hook: only loopback sockets and lookups."""
    if event in ("socket.connect", "socket.sendto", "socket.getaddrinfo", "socket.gethostbyname"):
        address = args[0] if event.startswith("socket.get") else args[-1]
        if isinstance(address, tuple):
            address = address[0]
        try:
            if ipaddress.ip_address(address).is_loopback:
                return
        except ValueError:
            pass
        raise PermissionError("External network disabled")


def _watch_parent():
    parent = multiprocessing.parent_process()
    if parent is None:
        return
    parent.join()
    os._exit(1)


def harden_worker(*, quiet: bool, single_thread_ocr: bool = True) -> None:
    """Apply worker hardening. ``quiet`` also discards stderr (MCP: native
    libraries can print document fragments)."""
    os.environ.update(LOCAL_ENV)
    if single_thread_ocr:
        # Parallel Tesseract processes must not each start a full OpenMP pool.
        os.environ["OMP_THREAD_LIMIT"] = "1"
        os.environ["KMP_WARNINGS"] = "0"
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        if quiet:
            os.dup2(sink.fileno(), 2)
    if quiet:
        logging.disable(logging.CRITICAL)
    os.umask(0o077)
    sys.addaudithook(local_network)
    threading.Thread(target=_watch_parent, daemon=True).start()
