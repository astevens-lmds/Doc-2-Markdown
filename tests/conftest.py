"""Isolate application data and deny external DNS and sockets, including at collection."""
import os
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
import ipaddress
import socket
import sys
import tempfile

import pytest

_guard = pytest.MonkeyPatch()
_data = tempfile.TemporaryDirectory()
_attempts = []


def check_host(host):
    if host in (None, "localhost", b"localhost"):
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    _attempts.append(host)
    raise AssertionError("External network disabled during tests")


def guarded(method):
    def wrapper(sock, *args, **kwargs):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            check_host(args[-1][0])
        return method(sock, *args, **kwargs)
    return wrapper


def pytest_configure():
    _guard.setenv("DOC2MD_DATA_DIR", _data.name)
    # Isolate tests from host Docling models by default so legacy FakeOcr unit tests
    # stay deterministic; Docling goldens and Phase 3b tests opt into host models explicitly.
    _guard.setenv("DOC2MD_MODELS_DIR", "")
    _guard.delenv("DOC2MD_ALLOW_CLOUD", raising=False)
    lookup = socket.getaddrinfo

    def local_lookup(host, *args, **kwargs):
        check_host(host)
        return lookup(host, *args, **kwargs)
    _guard.setattr(socket, "getaddrinfo", local_lookup)
    for name in ("connect", "connect_ex", "sendto"):
        _guard.setattr(socket.socket, name, guarded(getattr(socket.socket, name)))


@pytest.fixture(autouse=True)
def offline():
    yield
    assert not _attempts, "A network attempt was caught and suppressed"


def pytest_unconfigure():
    # A Windows FileHandler denies delete sharing until explicitly closed.
    server = sys.modules.get("app")
    if server and hasattr(server, "LOG_FILE"):
        for handler in list(server.app.logger.handlers):
            if getattr(handler, "baseFilename", None) == str(server.LOG_FILE):
                server.app.logger.removeHandler(handler)
                handler.close()
    _guard.undo()
    _data.cleanup()
