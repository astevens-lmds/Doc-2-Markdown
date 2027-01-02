import os as _os
# Local-only: ONNX Runtime (pulled in by PyMuPDF layout and ChromaDB) enables
# Microsoft 1DS telemetry by default on macOS. It must be off before any import
# that can load onnxruntime. Set unconditionally; do not let callers re-enable it.
_os.environ["ORT_DISABLE_TELEMETRY"] = "1"
# Hugging Face Hub (sentence-transformers, rag-local) makes registry and telemetry
# requests even with local_files_only=True. Models must already be on disk.
_os.environ["HF_HUB_OFFLINE"] = "1"
_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_DISABLE_UPDATE_CHECK"] = "1"
_os.environ["TRANSFORMERS_OFFLINE"] = "1"
_os.environ["DO_NOT_TRACK"] = "1"
_os.environ["OTEL_SDK_DISABLED"] = "true"

from flask import Flask, request, jsonify, send_file, send_from_directory, render_template
from collections import deque
import importlib.util
import io
import ipaddress
import math
import re
import secrets
import stat
import subprocess
import sys
import zipfile
from urllib.parse import urlsplit
import os
import json
import shutil
import hashlib
import logging
import tempfile
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from werkzeug.utils import secure_filename
from pdf_to_markdown import (
    ClientFactory, DocumentConverter, JOBS_DIR, LOGS_DIR, ProviderError, PROVIDERS, check_dependencies,
    cloud_allowed, cloud_model, ensure_data_dir, load_config, load_usage, local_url, provider_json,
    provider_models, save_config,
)
import doc2md
from doc2md import _safe_files as fs
from doc2md.api import SUPPORTED_EXTENSIONS as _SUPPORTED_EXTENSIONS
from doc2md.results import outcome, ranges

app = Flask(__name__, static_folder=None, template_folder="frontend")
SESSION_TOKEN = secrets.token_urlsafe(32)
CONFIG_LOCK = threading.Lock()
# Jobs, logs and settings share one data root (doc2md.config.DATA_DIR).
TEMP_DIR = ensure_data_dir(JOBS_DIR)


def _local_host(host):
    try:
        if not re.fullmatch(r"(?:localhost|[0-9.]+|\[::1\])(?::[0-9]+)?", host, re.I):
            return False
        authority = urlsplit("//" + host)
        return authority.port != 0 and (authority.hostname == "localhost" or
                                        ipaddress.ip_address(authority.hostname).is_loopback)
    except ValueError:
        return False


@app.before_request
def protect_request():
    host = request.environ.get("HTTP_HOST", "")
    origin = request.headers.get("Origin")
    if not _local_host(host) or (origin is not None and origin != f"{request.scheme}://{host}"):
        return jsonify(error="Loopback and same origin required"), 403
    if request.method not in {"GET", "HEAD"} or (
            request.path.startswith("/api/") and request.path != "/api/status"):
        token = request.headers.get("X-Session-Token", "")
        if not secrets.compare_digest(token.encode(), SESSION_TOKEN.encode()):
            return jsonify(error="Reload this page to start a new session"), 403


@app.after_request
def local_headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
        "object-src 'none'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    return response


# Persistent log file. Lives next to the rest of the user data so it
# survives across app launches and is visible whether you ran from
# /Applications, a DMG mount, or a source checkout.
LOG_DIR = ensure_data_dir(LOGS_DIR)
LOG_FILE = LOG_DIR / "events.log"


def _configure_logging():
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler = RotatingFileHandler(
        LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    # The browser log is restricted to application events. Flask tracebacks
    # may contain absolute paths or data supplied by the caller.
    file_handler.addFilter(lambda record: not record.exc_info)
    file_handler.setFormatter(fmt)
    file_handler.setLevel(logging.INFO)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(fmt)
    stream_handler.setLevel(logging.INFO)

    for h in list(app.logger.handlers):
        app.logger.removeHandler(h)
        if isinstance(h, RotatingFileHandler):
            h.close()
    app.logger.addHandler(file_handler)
    app.logger.addHandler(stream_handler)
    app.logger.setLevel(logging.INFO)
    app.logger.propagate = False


# Page workers are spawned processes: they re-import this file as
# __mp_main__. Only the real server configures logging and restores jobs.
_SERVER = __name__ != "__mp_main__"
if _SERVER:
    _configure_logging()
    app.logger.info("Doc-2-Markdown starting")

# Initialize document converter
converter = DocumentConverter()

def _has_ocr_models():
    return importlib.util.find_spec("doc2md.models") is not None


@app.get("/")
@app.get("/index.html")
def index():
    return render_template("index.html", session_token=SESSION_TOKEN, version=doc2md.__version__)


@app.get("/app.js")
@app.get("/index.css")
@app.get("/favicon.svg")
def assets():
    return send_from_directory(app.template_folder, request.path[1:])


@app.get("/favicon.ico")
def favicon_ico():
    return send_from_directory(app.template_folder, "favicon.svg", mimetype="image/svg+xml")


def _memory_info():
    from doc2md.engine.slots import default_workers, detected_memory_gb
    gb = detected_memory_gb()
    limits = _limits()
    workers = min(limits.max_page_workers, default_workers())
    docling_workers = min(limits.max_page_workers, default_workers(docling=True))
    low_mem_machine = gb is not None and gb <= 16.5
    return {
        "system_memory_gb": round(gb, 1) if gb is not None else None,
        "low_memory_machine": low_mem_machine,
        "default_workers": workers,
        "docling_workers": docling_workers,
    }


@app.get("/api/status")
def get_status():
    mem = _memory_info()
    return jsonify(
        status="online",
        version=doc2md.__version__,
        missing_dependencies=check_dependencies(),
        supported_extensions=sorted(_input_suffixes()),
        output_formats=["markdown", "txt", "docx"],
        system_memory_gb=mem["system_memory_gb"],
        low_memory_machine=mem["low_memory_machine"],
        default_workers=mem["default_workers"],
        docling_workers=mem["docling_workers"],
        features={
            "page_range": True,
            "rerun_page": RERUN_ENABLED,
            "hidden_text_screen": True,
            "ocr_models": _has_ocr_models(),
            "reveal_in_finder": sys.platform == "darwin",
            "show_in_explorer": sys.platform == "win32",
        },
    )


@app.get("/api/about")
def get_about():
    return jsonify(
        name="Doc-2-Markdown",
        version=doc2md.__version__,
        local_only=True,
        statement="Local only — nothing leaves this PC." if fs.WINDOWS else "Local only — nothing leaves this Mac.",
        licences=[
            {"name": "Doc-2-Markdown", "licence": "MIT", "note": "Internal firm document converter."},
            {"name": "PyMuPDF / pymupdf4llm", "licence": "AGPL-3.0",
             "note": "Approved for internal firm use. Distribution outside the firm requires counsel review or a commercial licence."},
            {"name": "Flask", "licence": "BSD-3-Clause", "note": "Local loopback web server."},
            {"name": "pywebview (optional)", "licence": "BSD-3-Clause",
             "note": "Optional native window on macOS (WKWebView) and Windows (Edge WebView2)."},
            {"name": "Tesseract OCR", "licence": "Apache-2.0", "note": "Local optical character recognition."},
        ],
    )


def _public_config(config):
    fields = ("active_provider", "default_model", "local_base_url", "local_model", "local_vision",
              "local_acknowledged", "retention_days", "input_roots")
    public = {key: config[key] for key in fields}
    public["api_keys"] = {p: bool(config["api_keys"].get(p, "").strip())
                          for p in PROVIDERS if p != "local"}
    return public


def _available(provider):
    return provider == "local" or (cloud_allowed() and provider in PROVIDERS)


@app.route("/api/config", methods=["GET", "POST"])
def config_api():
    with CONFIG_LOCK:
        config = load_config()
        if request.method != "POST":
            return jsonify(_public_config(config))
        changes = request.get_json(silent=True)
        if not isinstance(changes, dict) or changes.keys() - _public_config(config).keys():
            return jsonify(error="Unsupported settings"), 400
        keys = changes.pop("api_keys", {})
        if not isinstance(keys, dict) or any(
                p == "local" or not _available(p) or not isinstance(k, str) for p, k in keys.items()):
            return jsonify(error="Invalid provider key"), 400
        types = {"local_vision": bool, "local_acknowledged": bool, "retention_days": int,
                 "input_roots": list}
        if any(type(v) is not types.get(k, str) for k, v in changes.items()):
            return jsonify(error="Invalid settings"), 400
        if "input_roots" in changes:
            try:
                if len(changes["input_roots"]) > MAX_INPUT_ROOTS:
                    raise ValueError
                changes["input_roots"] = list(dict.fromkeys(
                    _input_root(value) for value in changes["input_roots"]))
            except (ValueError, OSError, RuntimeError):
                return jsonify(error="Each allowed folder must be an existing absolute folder, "
                                     "not / or your home folder"), 400
        days = changes.get("retention_days", config["retention_days"])
        if type(days) is not int or not 1 <= days <= 365:
            return jsonify(error="Retention must be between 1 and 365 days"), 400
        old_endpoint = config["local_base_url"]
        config.update(changes)
        config["api_keys"].update({p: k.strip() for p, k in keys.items()})
        config.pop("openrouter_api_key", None)
        provider = config["active_provider"]
        if not _available(provider):
            return jsonify(error="Provider unavailable"), 400
        try:
            config["local_base_url"] = local_url(config["local_base_url"])
        except (ValueError, OSError):
            return jsonify(error="Enter a loopback HTTP endpoint"), 400
        if config["local_base_url"] != old_endpoint and "local_acknowledged" not in changes:
            config["local_acknowledged"] = False
        config["local_model"] = config["local_model"].strip()
        if provider == "local":
            if "default_model" in changes and "local_model" not in changes:
                config["local_model"] = config["default_model"].strip()
            config["default_model"] = config["local_model"]
        elif config["default_model"] not in _models_for_provider(provider, config):
            return jsonify(error="Choose a model for the selected provider"), 400
        if cloud_model(config["local_model"]):
            return jsonify(error="Cloud models are disabled. Enter an installed local model ID."), 400
        save_config(config)
        return jsonify(status="success", config=_public_config(config))


@app.route('/api/usage', methods=['GET'])
def usage_api():
    return jsonify(load_usage())

def _hash_stream(stream, chunk_size=1 << 20):
    """Stream-hash an uploaded file and rewind it for later use."""
    h = hashlib.sha256()
    stream.seek(0)
    while True:
        buf = stream.read(chunk_size)
        if not buf:
            break
        h.update(buf)
    stream.seek(0)
    return h.hexdigest()


# ---- Local path input --------------------------------------------------
# Large records are converted where they sit instead of being uploaded
# through the browser. Only files under folders the user allowed in
# Settings qualify; the file is cloned (APFS) or copied into the private
# job folder, and that copy is what is converted and kept for resume.
INPUT_SUFFIXES = set(_SUPPORTED_EXTENSIONS)
MAX_INPUT_ROOTS = 20
MAX_FOLDER_FILES = 200
OUTPUT_FORMATS = {
    "markdown": (".md", "text/markdown"),
    "txt": (".txt", "text/plain"),
    "docx": (".docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
}
REVIEW_SOURCE_NAME = ".review-source.pdf"
PAGE_MARKER_RE = re.compile(r"(?m)^\[\[PAGE_START:\s*(\d+)(?:\s*\|[^\]]*)?\]\]\s*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PAGE_WARNING_RE = re.compile(r"^Page\s+(\d+):")
_MISSING_MODELS_WARNING_RE = re.compile(
    r"^Docling models are not installed;\s*pages?\s+([0-9,\s–-]+?)\s+fell back to local OCR\."
)
RECORD_VERSION = 2
LEGACY_RERUN_REASON = "This job was made by an older version; convert again to enable re-run."


def _input_suffixes():
    return set(INPUT_SUFFIXES) | set(_SUPPORTED_EXTENSIONS)


class InputDenied(Exception):
    """A local path that is not a regular file under an allowed folder."""


def _outside_windows_roots(path, roots):
    # Check the spelling before any stat or resolve that could contact a UNC server.
    if not fs.WINDOWS:
        return False
    if not any(path.is_relative_to(root) for root in roots):
        return True
    try:
        fs.validate(path)
    except (OSError, ValueError):
        return True
    return False


def _input_root(value):
    """Validate one allowed folder and return its resolved form."""
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError("Invalid folder")
    path = Path(value if fs.WINDOWS else value.strip()).expanduser()
    if not path.is_absolute():
        raise ValueError("Folder must be absolute")
    resolved = fs.validate(path).resolve(strict=True)
    home = Path.home()
    if (not resolved.is_dir() or resolved == resolved.parent
            or (home.is_dir() and resolved.samefile(home))):
        raise ValueError("Folder too broad")
    return str(resolved)


def _allowed_roots(config):
    """Configured roots that still resolve to themselves (no swapped-in links)."""
    roots = []
    for value in config.get("input_roots") or []:
        try:
            if _input_root(value) == value:
                roots.append(Path(value))
        except (ValueError, OSError, RuntimeError):
            continue
    return roots


def _limits():
    from doc2md.security import Limits
    return Limits.from_env()


def _stage_local_input(value, roots, destination, max_bytes):
    """Clone or copy an allowed local file to ``destination`` (0600, new file).

    The path is resolved once for containment, then opened again by walking
    from the allowed folder with O_NOFOLLOW, so a link swapped in after the
    check is refused rather than followed. FIFOs and devices are refused
    without blocking, as are hard-linked files.
    """
    from doc2md import _clone
    if not isinstance(value, str) or not value or "\0" in value:
        raise InputDenied()
    path = Path(value).expanduser()
    if not path.is_absolute() or _outside_windows_roots(path, roots) or fs.linked(path):
        raise InputDenied()
    try:
        path = fs.validate(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise InputDenied() from None
    root = next((r for r in roots if path.is_relative_to(r) and path != r), None)
    if root is None or path.suffix.lower() not in _input_suffixes():
        raise InputDenied()
    flags = os.O_RDONLY | fs.NOFOLLOW
    parent = fs.open(root, flags | fs.DIRECTORY)
    try:
        for part in path.relative_to(root).parts[:-1]:
            child = fs.open(part, flags | fs.DIRECTORY, dir_fd=parent)
            fs.close(parent)
            parent = child
        fd = fs.open(path.name, flags | fs.NONBLOCK, dir_fd=parent)
    except OSError:
        raise InputDenied() from None
    finally:
        fs.close(parent)
    with os.fdopen(fd, "rb") as source:
        info = fs.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise InputDenied()
        if info.st_size > max_bytes:
            raise ValueError("File is larger than the size limit")
        if _clone.clone_fd(fd, destination):
            fs.chmod(destination, 0o600, follow_symlinks=False)
            if os.lstat(destination).st_size > max_bytes:
                raise ValueError("File is larger than the size limit")
            return
        descriptor = fs.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | fs.NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as out:
            size = 0
            while block := source.read(1 << 20):
                size += len(block)
                if size > max_bytes:
                    raise ValueError("File is larger than the size limit")
                out.write(block)


# Async job state. /api/convert kicks off a background thread and returns
# immediately so the browser can poll /api/convert/status/<job_id> for live
# progress updates. The conversion's progress_callback writes (current,
# total, message) into _JOBS[job_id] under _JOBS_LOCK.
_JOBS = {}
_JOBS_LOCK = threading.Lock()


ACTIVE = {"queued", "running"}
JOB_FIELDS = {"record_version", "record_sha256", "status", "filename", "input_name", "updated_at",
              "started_at", "elapsed_s", "model", "provider", "percent", "current", "total",
              "message", "cost_info", "warnings", "page_warnings", "failed_pages",
              "failure_notice_pages", "error", "resumable", "pages", "accounting",
              "trust_summary", "repeated_margins", "bates_state", "page_counts", "volumes",
              "estimate", "artifacts", "download_name", "volumes_name", "unverified",
              "output_format", "page_range", "page_details", "page_map", "source_sha256",
              "screen_findings", "has_source_preview", "needs_review_count", "preset",
              "low_memory", "recovery_pending"}
_RECORD_DIGEST_FIELDS = (
    "record_version",
    "status",
    "filename",
    "input_name",
    "download_name",
    "volumes_name",
    "output_format",
    "artifacts",
    "source_sha256",
    "page_map",
    "page_details",
    "failed_pages",
    "failure_notice_pages",
    "page_counts",
    "accounting",
    "trust_summary",
    "repeated_margins",
    "bates_state",
    "page_range",
    "pages",
    "volumes",
    "warnings",
    "page_warnings",
    "cost_info",
    "screen_findings",
    "needs_review_count",
    "preset",
    "low_memory",
    "provider",
    "model",
)
# Cancel tokens of running/queued jobs. A page job ("pages" in its state) keeps its
# input copy and page checkpoints until it succeeds, so it can be resumed.
_CANCELS = {}
# Job IDs currently executing a single-page re-run and their cancel tokens (protected by _JOBS_LOCK).
_RERUN_ACTIVE = set()
_RERUN_CANCELS = {}
# Bounded FIFO dispatcher: at most one web conversion runs at a time, and its
# PDF page workers draw on the shared machine-wide slot pool (CLI, MCP, web).
_JOB_QUEUE = deque()
_QUEUE_LOCK = threading.Lock()
_ACTIVE_JOB_ID = None
_OCR_DOWNLOAD = {"running": False, "status": "idle", "message": "", "error": None}
_OCR_DOWNLOAD_LOCK = threading.Lock()


def _valid_job_id(job_id):
    return isinstance(job_id, str) and bool(re.fullmatch(r"[a-f0-9]{32}", job_id))


def _valid_input_basename(name):
    """True iff ``name`` is a plain basename (no separators, NUL, leading dot/.., or absolute path).

    Internal double dots such as ``Exhibit..A.pdf`` are permitted.
    """
    if not isinstance(name, str) or not name or "\0" in name or (fs.WINDOWS and not fs.valid_windows_name(name)):
        return False
    if "/" in name or "\\" in name or name in (".", "..") or name.startswith("."):
        return False
    p = Path(name)
    if p.name != name or p.is_absolute() or len(p.parts) != 1:
        return False
    return True


def _parse_page_range_spec(spec):
    """Parse collapsed page ranges such as ``'2'`` or ``'1–3, 5'`` into sorted ints."""
    out = []
    for part in str(spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "–" in part or "-" in part:
            pieces = re.split(r"[–-]", part, maxsplit=1)
            if len(pieces) == 2 and pieces[0].strip().isdigit() and pieces[1].strip().isdigit():
                a, b = int(pieces[0].strip()), int(pieces[1].strip())
                if 1 <= a <= b and b - a <= 100_000:
                    out.extend(range(a, b + 1))
        elif part.isdigit():
            n = int(part)
            if n >= 1:
                out.append(n)
    return sorted(set(out))


def _partition_warnings(warnings_list):
    """Split a flat warning list into ``{"general": [...], "pages": {"1": [...]}, "missing_model_pages": [...]}``."""
    general = []
    pages = {}
    missing_model_pages = set()
    for w in warnings_list or ():
        if not isinstance(w, str):
            continue
        mm = _MISSING_MODELS_WARNING_RE.match(w)
        if mm:
            missing_model_pages.update(_parse_page_range_spec(mm.group(1)))
            continue
        m = _PAGE_WARNING_RE.match(w)
        if m:
            key = str(int(m.group(1)))
            pages.setdefault(key, []).append(w)
        else:
            if w not in general:
                general.append(w)
    return {
        "general": general,
        "pages": pages,
        "missing_model_pages": sorted(missing_model_pages),
    }


def _extract_warnings_breakdown(result):
    """Extract per-page, document-level, and missing-model fallback warnings from a conversion result."""
    body = getattr(result, "body", None)
    if body is not None and hasattr(body, "page_warnings") and hasattr(body, "window_warnings"):
        general = []
        missing_model_pages = {
            int(n) for n in (getattr(body, "missing_model_pages", None) or ())
            if type(n) is int and n >= 1
        }
        for w in (body.window_warnings or ()):
            if not isinstance(w, str):
                continue
            mm = _MISSING_MODELS_WARNING_RE.match(w)
            if mm:
                if not missing_model_pages:
                    missing_model_pages.update(_parse_page_range_spec(mm.group(1)))
                continue
            if w not in general:
                general.append(w)
        pages = {}
        for num, items in (body.page_warnings or {}).items():
            cleaned = [w for w in (items or ()) if isinstance(w, str)]
            if cleaned:
                pages[str(int(num))] = cleaned
        return {
            "general": general,
            "pages": pages,
            "missing_model_pages": sorted(missing_model_pages),
        }
    return _partition_warnings(getattr(result, "warnings", ()) or ())


def _rebuild_warnings(page_warnings_map, total_pages=0):
    """Rebuild a deterministic flat warning summary from ``page_warnings_map``."""
    from doc2md.engine.assemble import format_missing_models_warning

    if not isinstance(page_warnings_map, dict):
        return []
    out = []
    raw_mm = page_warnings_map.get("missing_model_pages")
    mm_pages = sorted({
        int(n) for n in (raw_mm or ())
        if type(n) is int and n >= 1
    }) if isinstance(raw_mm, (list, tuple)) else []
    if mm_pages:
        mm_warning = format_missing_models_warning(mm_pages)
        if mm_warning:
            out.append(mm_warning)
    general = [
        w for w in (page_warnings_map.get("general") or ())
        if isinstance(w, str) and not _MISSING_MODELS_WARNING_RE.match(w)
    ]
    for w in dict.fromkeys(general):
        if w not in out:
            out.append(w)
    pages = page_warnings_map.get("pages") if isinstance(page_warnings_map.get("pages"), dict) else {}
    seen_keys = set()
    for n in range(1, max(0, int(total_pages)) + 1):
        key = str(n)
        seen_keys.add(key)
        for w in pages.get(key) or ():
            if isinstance(w, str):
                out.append(w)
    extra = []
    for k in pages:
        if k not in seen_keys and isinstance(k, str) and k.isdigit():
            extra.append(int(k))
    for n in sorted(extra):
        for w in pages.get(str(n)) or ():
            if isinstance(w, str):
                out.append(w)
    return out


def _reject_nonfinite_constant(val):
    raise ValueError(f"Non-finite JSON constant: {val}")


def _sanitize_json_value(obj):
    """Replace non-finite floats (NaN/Infinity) with None so JSON responses are always valid."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_value(v) for v in obj]
    return obj


def _compute_record_digest(state):
    """Canonical SHA-256 over every result-describing field in ``job.json``.

    Covers ``page_details`` (including any extra Phase 3c fields such as
    ``lost_chars``, ``lost_ratio``, ``bates``), ``page_map`` (and its presence),
    failed/blank/notice lists, counts, ``page_range``, warnings, ``source_sha256``,
    ``input_name``, ``download_name``, ``status``, and ``artifacts``. Excludes only
    volatile fields (timestamps, live progress, UI/recovery state).
    """
    payload = {
        "has_page_map": ("page_map" in state and state.get("page_map") is not None),
    }
    for key in _RECORD_DIGEST_FIELDS:
        if key in state:
            payload[key] = state[key]
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _output_matches_digest(directory, expected):
    """True iff live ``output.md`` is a regular single-link file matching ``expected``."""
    if not isinstance(expected, str) or not _SHA256_RE.match(expected):
        return False
    opened = _open_artifact(directory, "output.md")
    if opened is None:
        return False
    with opened:
        return _hash_stream(opened) == expected


def _source_matches_digest(directory, expected):
    """True iff ``REVIEW_SOURCE_NAME`` is a regular single-link file matching ``expected``."""
    if not isinstance(expected, str) or not _SHA256_RE.match(expected):
        return False
    opened = _open_artifact(directory, REVIEW_SOURCE_NAME)
    if opened is None:
        return False
    with opened:
        return _hash_stream(opened) == expected


def _has_verified_source_preview(directory, state):
    """True iff the job is valid and its retained review PDF verifies against ``source_sha256``."""
    if not isinstance(state, dict):
        return False
    if state.get("record_invalid") or state.get("status") not in ("done", "partial"):
        return False
    expected_source_sha = state.get("source_sha256")
    if not isinstance(expected_source_sha, str) or not _SHA256_RE.match(expected_source_sha):
        return False
    return _source_matches_digest(directory, expected_source_sha)


def _screen_pdf(path, source_id, cancel=None):
    """Run heuristic hidden-text / failed-redaction screening without storing snippets."""
    from doc2md.screen import screen as run_screen
    import pymupdf
    try:
        with pymupdf.open(str(path)) as doc:
            if doc.is_encrypted:
                return None
            raw = run_screen(doc, source_id, include_text=False, limit=100, cancel=cancel)
    except Exception:
        return None
    warnings = [{"code": w["code"], "page": w["page"]} for w in raw.get("warnings", [])]
    summary = {}
    for item in warnings:
        pages = summary.setdefault(item["code"], [])
        if item["page"] not in pages:
            pages.append(item["page"])
    for pages in summary.values():
        pages.sort()
    return {
        "warnings": warnings,
        "summary": summary,
        "warning_count": len(warnings),
        "info_count": len(raw.get("info", [])),
        "truncated": bool(raw.get("truncated")),
    }


def _count_page_chars_from_map(output_md_path, page_map):
    """Compute per-page non-whitespace line char counts directly from ``page_map`` byte spans."""
    from doc2md.engine.assemble import validate_page_map
    entries = validate_page_map(page_map)
    if not entries:
        return None
    counts = {}
    try:
        with open(output_md_path, "rb") as stream:
            for entry in entries:
                stream.seek(entry["start"])
                raw = stream.read(entry["end"] - entry["start"])
                text = raw.decode("utf-8", errors="replace")
                counts[entry["page"]] = sum(len(line.strip()) for line in text.splitlines())
    except OSError:
        return None
    return counts


def _count_page_chars(output_md_path):
    """Fallback char counter for whole-document conversions without a page map.

    Excludes the inter-page ``---`` separator immediately preceding the next
    ``[[PAGE_START: N]]`` marker so middle blank pages count 0 characters.
    """
    counts = {}
    current_page = None
    pending_sep_chars = 0
    try:
        with open(output_md_path, "r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                stripped = line.strip()
                match = PAGE_MARKER_RE.match(line.rstrip("\r\n"))
                if match:
                    pending_sep_chars = 0
                    current_page = int(match.group(1))
                    counts.setdefault(current_page, 0)
                elif current_page is not None:
                    if not stripped:
                        continue
                    if stripped == "---":
                        if pending_sep_chars:
                            counts[current_page] += pending_sep_chars
                        pending_sep_chars = 3
                    else:
                        if pending_sep_chars:
                            counts[current_page] += pending_sep_chars
                            pending_sep_chars = 0
                        counts[current_page] += len(stripped)
            if current_page is not None and pending_sep_chars:
                counts[current_page] += pending_sep_chars
    except OSError:
        return {}
    return counts


def _expected_text_blank_pages(pdf_path, blank_page_nums):
    """Return the subset of ``blank_page_nums`` whose PDF page has images, drawings, or text."""
    if not blank_page_nums or pdf_path is None:
        return set()
    import pymupdf
    expected = set()
    try:
        with pymupdf.open(str(pdf_path)) as doc:
            for num in blank_page_nums:
                if 1 <= num <= len(doc):
                    page = doc[num - 1]
                    if page.get_images() or page.get_text().strip() or page.get_drawings():
                        expected.add(num)
    except Exception:
        return set(blank_page_nums)
    return expected


_UI_REASON_RE = re.compile(
    r"^(?:Blank page \(text expected\)|Low text \(\d+ chars\)|Possible failed redaction|Hidden text flagged)$"
)


def _initial_bates_state(page_details):
    """Build per-page Bates baseline (originally accepted label and unresolved state) from page_details."""
    state = {}
    for d in page_details or ():
        num = d.get("number")
        if type(num) is not int or num < 1:
            continue
        bates_list = d.get("bates") if isinstance(d.get("bates"), list) else []
        accepted = bates_list[0] if bates_list and isinstance(bates_list[0], str) else None
        codes = d.get("reason_codes") if isinstance(d.get("reason_codes"), list) else []
        unresolved = "unconfirmed_bates" in codes
        if accepted is not None or unresolved:
            reasons = d.get("reasons") if isinstance(d.get("reasons"), list) else []
            reason = next((r for r in reasons if isinstance(r, str) and "bates" in r.lower()), None)
            state[str(num)] = {
                "accepted": accepted,
                "unresolved": bool(unresolved),
                "reason": reason if unresolved else None,
            }
    return state


def _page_report_from_detail(prev):
    """Rebuild a ``PageReport`` from a stored ``page_details`` entry, keeping all Phase 3c audit fields.

    Tolerates older ``job.json`` records that predate Phase 3c fields (defaulting missing
    fields to their ``PageReport`` defaults) and strips UI-derived reasons that
    ``_build_page_details`` recomputes from the page's current stats and screening findings.
    """
    from dataclasses import fields as dataclass_fields
    from doc2md.results import PageReport

    kwargs = {}
    for f in dataclass_fields(PageReport):
        if f.name not in prev:
            continue
        val = prev[f.name]
        if f.name == "reasons":
            val = [r for r in (val or ()) if isinstance(r, str) and not _UI_REASON_RE.match(r)]
        elif f.name in ("bates", "reason_codes"):
            val = list(val) if isinstance(val, list) else []
        elif f.name in ("fallback", "needs_review"):
            val = bool(val)
        kwargs[f.name] = val
    return PageReport(**kwargs)


def _build_page_details(pages, output_md_path, screen_findings=None, *,
                        source_pdf_path=None, expected_text_pages=None, page_map=None):
    """Compact per-page metadata for side-by-side review and 3b triage/fallback display.

    Engine audit findings are combined with the following review checks:
      1. ``failed``: extraction or OCR failed.
      2. ``blank`` with text expected: a blank result on a page that had images/drawings/text
         in the source PDF or a non-blank triage classification (truly empty separator pages
         are not flagged).
      3. ``low_text``: an ``ok`` page with < 15 chars, or (in text-dense documents with
         median >= 120 chars/page) < min(40, 15% of median). Short-text scans are not all flagged.
      4. ``fallback``: fallback OCR was used on the page.
      5. ``redaction`` / hidden text: page appears in ``screen_findings``.
    Ordinary OCR pages without these issues are NOT flagged.
    """
    screen_by_page = {}
    for w in (screen_findings or {}).get("warnings", []):
        screen_by_page.setdefault(w["page"], []).append(w["code"])
    char_counts = None
    if page_map is not None and output_md_path.is_file():
        char_counts = _count_page_chars_from_map(output_md_path, page_map)
    if char_counts is None:
        char_counts = _count_page_chars(output_md_path) if output_md_path.is_file() else {}
    ok_chars = sorted(
        char_counts.get(p.number, 0)
        for p in pages
        if p.status == "ok" and char_counts.get(p.number, 0) > 0
    )
    median_chars = ok_chars[len(ok_chars) // 2] if ok_chars else 0
    if expected_text_pages is None:
        blank_nums = {p.number for p in pages if p.status == "blank"}
        expected_text_pages = _expected_text_blank_pages(source_pdf_path, blank_nums)
    else:
        expected_text_pages = set(expected_text_pages)

    details = []
    for p in pages:
        num = p.number
        status = p.status
        chars = char_counts.get(num, 0)
        triage = getattr(p, "triage", None)
        engine = getattr(p, "engine", None)
        fallback = bool(getattr(p, "fallback", False))
        low_text = (
            status == "ok"
            and (
                chars < 15
                or (median_chars >= 120 and chars < min(40, int(median_chars * 0.15)))
            )
        )
        blank_expected = (
            status == "blank"
            and (
                num in expected_text_pages
                or (triage is not None and triage not in ("blank", "empty"))
            )
        )
        audit = p.review() if hasattr(p, "review") else {}
        reasons = list(audit.get("reasons", []))
        if status == "failed":
            reasons.append("OCR or extraction failed")
        elif blank_expected:
            reasons.append("Blank page (text expected)")
        elif low_text:
            reasons.append(f"Low text ({chars} chars)")
        if fallback:
            reasons.append("Used fallback OCR")
        if num in screen_by_page:
            if "POSSIBLE_FAILED_REDACTION" in screen_by_page[num]:
                reasons.append("Possible failed redaction")
            else:
                reasons.append("Hidden text flagged")
        entry = {
            "number": num,
            "status": status,
            "chars": chars,
            **audit,
            "low_text": low_text,
            "needs_review": bool(reasons),
            "reasons": list(dict.fromkeys(reasons)),
        }
        if triage is not None:
            entry["triage"] = triage
        if engine is not None:
            entry["engine"] = engine
        if fallback:
            entry["fallback"] = True
        if num in screen_by_page:
            entry["screen_codes"] = sorted(set(screen_by_page[num]))
        details.append(entry)
    return details


def _unique_output_filename_locked(stem):
    """Allocate a unique ``<stem>.md`` / ``<stem> (2).md`` name while holding ``_JOBS_LOCK``."""
    base = stem or "document"
    used = {
        Path(j.get("filename") or "").name.casefold()
        for j in _JOBS.values()
        if j.get("filename")
    }
    candidate = f"{base}.md"
    n = 2
    while candidate.casefold() in used:
        candidate = f"{base} ({n}).md"
        n += 1
    return candidate


def _sweep_job_temp_files(directory):
    """Remove leftover private staging/rerun entries inside one job folder, catching errors per entry."""
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            name = entry.name
            if fs.linked(entry):
                continue
            if name.startswith((".rerun-", ".stage-")):
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
        except OSError as exc:
            app.logger.warning(
                "Unable to remove temporary job entry (%s/%s: %s)",
                directory.name, entry.name, type(exc).__name__,
            )


def _reconcile_staged_output(directory, state):
    """Recover ``output.md`` from ``output.next.md`` (forward) or ``output.prev.md`` (rollback)
    if a crash happened during an atomic page re-run commit.

    Recovery files are kept until the live ``output.md`` matches the persisted
    digest so a temporary replacement error can never destroy the only matching
    copy. Returns ``True`` if live ``output.md`` matches the saved digest (or no
    output digest is recorded), ``False`` if recovery is still pending.
    """
    artifacts = state.get("artifacts")
    expected = artifacts.get("output.md") if isinstance(artifacts, dict) else None
    if not isinstance(expected, str):
        return True
    current_ok = _output_matches_digest(directory, expected)
    if not current_ok:
        for candidate in ("output.next.md", "output.prev.md"):
            cand_stream = _open_artifact(directory, candidate)
            if cand_stream is None:
                continue
            with cand_stream:
                matches = (_hash_stream(cand_stream) == expected)
            if matches:
                try:
                    fs.replace(directory / candidate, directory / "output.md")
                except OSError:
                    app.logger.warning("Unable to promote staged output during recovery; keeping recovery file")
                else:
                    current_ok = _output_matches_digest(directory, expected)
                    if current_ok:
                        break
    if not current_ok:
        return False
    for leftover in ("output.next.md", "output.prev.md"):
        path = directory / leftover
        try:
            if not fs.linked(path) and path.is_file():
                path.unlink(missing_ok=True)
        except OSError:
            pass
    return True


def _keep_review_source(input_path, job_dir):
    """Move a completed PDF's private input copy to ``.review-source.pdf`` (0600).

    On a transient rename failure, keeps the private input copy in place so
    startup recovery (``_finish_review_source_move``) can retry the move.
    """
    if input_path is None or input_path.suffix.lower() != ".pdf":
        return False
    target = job_dir / REVIEW_SOURCE_NAME
    try:
        info = input_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
        fs.replace(input_path, target)
    except OSError:
        app.logger.warning("Unable to move review source PDF; keeping matching input for retry on restart")
        return False
    try:
        fs.chmod(target, 0o600, follow_symlinks=False)
    except OSError:
        app.logger.warning("Unable to set permissions on review source PDF")
    return True


def _finish_review_source_move(directory, state):
    """Finish an interrupted initial-publish move of the input PDF to ``.review-source.pdf``.

    If ``.review-source.pdf`` is absent and the leftover input matches ``source_sha256``,
    verify and rename it atomically instead of deleting it; if rename fails, keep the
    matching input so a later restart can retry. Otherwise clean up any leftover input copy.
    """
    source = _job_input(directory, state)
    if source is None:
        return
    review_exists = _open_artifact(directory, REVIEW_SOURCE_NAME)
    if review_exists is not None:
        review_exists.close()
        try:
            source.unlink(missing_ok=True)
        except OSError:
            app.logger.warning("Unable to remove leftover input copy after review source move")
        return
    expected_source_sha = state.get("source_sha256")
    if (
        source.suffix.lower() == ".pdf"
        and isinstance(expected_source_sha, str)
        and _SHA256_RE.match(expected_source_sha)
    ):
        opened = _open_artifact(directory, source.name)
        if opened is not None:
            with opened:
                matches = (_hash_stream(opened) == expected_source_sha)
            if matches:
                _keep_review_source(source, directory)
                return
    try:
        source.unlink(missing_ok=True)
    except OSError:
        app.logger.warning("Unable to remove unmatched leftover input copy")


def _save_job(state):
    """Persist ``job.json`` atomically.

    The successful ``os.replace`` of ``job.json`` is the commit point: any later
    staging-directory cleanup failure is logged and never fails a committed write.
    """
    directory = TEMP_DIR / state["job_id"]
    record = {key: state[key] for key in JOB_FIELDS if key in state}
    encoded = json.dumps(record, allow_nan=False)
    stage = fs.mkdtemp(dir=directory, prefix=".stage-")
    try:
        index = Path(stage) / "job.json"
        with os.fdopen(fs.open(index, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(encoded.encode("utf-8"))
        fs.replace(index, directory / "job.json")
    finally:
        try:
            shutil.rmtree(stage)
        except OSError as exc:
            app.logger.warning(
                "Unable to remove staging directory after job save (%s: %s)",
                state["job_id"], type(exc).__name__,
            )


def _cleanup_recovery_files_if_synced(job_dir, names=("output.next.md", "output.prev.md")):
    """Remove staged rerun recovery files ONLY after confirming live ``output.md``
    matches the digest currently persisted in ``job.json`` on disk.

    Returns ``True`` iff live ``output.md`` matches the persisted digest.
    All unlinks are best-effort and logged.
    """
    disk_record = _load_disk_job_record(job_dir)
    artifacts = disk_record.get("artifacts") if isinstance(disk_record, dict) else None
    saved_digest = artifacts.get("output.md") if isinstance(artifacts, dict) else None
    if not isinstance(saved_digest, str) or not _output_matches_digest(job_dir, saved_digest):
        return False
    for name in names:
        path = job_dir / name
        try:
            if not fs.linked(path) and path.is_file():
                path.unlink(missing_ok=True)
        except OSError as exc:
            app.logger.warning(
                "Unable to remove recovery file %s (%s: %s)",
                name, job_dir.name, type(exc).__name__,
            )
    return True


_COMMIT_EVIDENCE_KEYS = (
    "artifacts", "record_sha256", "page_record_sha256",
    "page_map", "page_details", "download_name", "failure_notice_pages",
)


def _is_confirmed_unfinished(raw_record):
    """True iff a page job has an unfinished status and zero evidence of a prior commit."""
    if not isinstance(raw_record, dict) or not isinstance(raw_record.get("pages"), dict):
        return False
    status = raw_record.get("status")
    if not isinstance(status, str) or status not in ("queued", "running", "error"):
        return False
    return all(raw_record.get(k) is None for k in _COMMIT_EVIDENCE_KEYS)


def _is_legacy_record(raw_record):
    """True iff ``raw_record`` predates v2 unified record checksums (e.g. 5f9a3b9 or 1123545)."""
    if not isinstance(raw_record, dict):
        return False
    return (
        "record_version" not in raw_record
        and "record_sha256" not in raw_record
        and "page_record_sha256" not in raw_record
        and "failure_notice_pages" not in raw_record
    )


def _mark_readonly_mismatch(state, *, verified_output, reason=None):
    """Transition an invalid/damaged/mismatched record into safe read-only state (never Done)."""
    if not _valid_input_basename(state.get("input_name")):
        state["input_name"] = None
    raw_failed = state.get("failed_pages")
    safe_failed = (
        [n for n in raw_failed if type(n) is int and n >= 1]
        if isinstance(raw_failed, list) else []
    )
    stem = Path(state["filename"]).stem
    if verified_output:
        default_msg = (
            "This job's record could not be verified, so re-run is disabled. "
            "You can still review or download the verified document, or convert the file again."
        )
        dl_name = stem + ".partial.md"
    else:
        default_msg = "This job's record or saved output could not be verified. Convert the file again."
        dl_name = None
    msg = reason or default_msg
    state.update(
        status="error",
        resumable=False,
        volumes=[],
        failed_pages=safe_failed,
        record_invalid=True,
        read_only=True,
        read_only_reason=msg,
        verified_output_available=bool(verified_output),
        has_source_preview=False,
        download_name=dl_name,
        volumes_name=None,
        unverified=False,
        error=msg,
    )
    state.pop("recovery_pending", None)


def _restore_one_job(directory, files):
    """Restore a single job directory in isolation. Never deletes committed outputs."""
    raw_record = None
    recorded = False
    if "job.json" in files:
        try:
            parsed = json.loads(
                files["job.json"].read_text(encoding="utf-8"),
                parse_constant=_reject_nonfinite_constant,
            )
            if isinstance(parsed, dict):
                raw_record = parsed
                recorded = True
        except (ValueError, UnicodeDecodeError):
            pass
        if not recorded:
            app.logger.warning("Damaged job record; its output is not trusted")

    state = {k: raw_record[k] for k in JOB_FIELDS if k in raw_record} if recorded else {}
    state["job_id"] = directory.name
    if (
        not isinstance(state.get("updated_at"), (int, float))
        or isinstance(state.get("updated_at"), bool)
        or not math.isfinite(state["updated_at"])
    ):
        state["updated_at"] = directory.stat().st_mtime
    raw_fn = state.get("filename")
    if not isinstance(raw_fn, str) or not raw_fn or "\0" in raw_fn or Path(raw_fn).name != raw_fn:
        state["filename"] = f"recovered-{directory.name[:8]}.md"

    # 1. Confirmed unfinished page job (never committed): safe to discard pre-commit outputs.
    if recorded and _is_confirmed_unfinished(raw_record):
        for name in ("output.md", "volumes.zip"):
            (directory / name).unlink(missing_ok=True)
        kept = _job_input(directory, state) is not None
        status = state.get("status")
        if status == "error":
            state["resumable"] = bool(state.get("resumable")) and kept
            if not isinstance(state.get("error"), str):
                state["error"] = "Conversion failed. Convert the file again."
        else:
            state.update(
                status="error",
                resumable=kept,
                volumes=[],
                error="Conversion interrupted. " + ("Resume to continue." if kept else "Convert the file again."),
            )
        state["has_source_preview"] = False
        return state

    # 2. Record has an output digest: reconcile staged recovery, verify digest, and validate version-aware.
    artifacts = state.get("artifacts")
    output_digest = (
        artifacts.get("output.md")
        if isinstance(artifacts, dict) and isinstance(artifacts.get("output.md"), str)
        and _SHA256_RE.match(artifacts["output.md"])
        else None
    )
    if recorded and output_digest is not None:
        if not _reconcile_staged_output(directory, state):
            state.update(
                status="error",
                resumable=False,
                volumes=[],
                recovery_pending=True,
                verified_output_available=False,
                has_source_preview=False,
                error="The saved output could not be recovered yet. Restart to retry or convert the file again.",
            )
            return state

        output_ok = _output_matches_digest(directory, output_digest)
        if not _artifacts_intact(directory, state):
            if output_ok:
                _mark_readonly_mismatch(
                    state,
                    verified_output=True,
                    reason="A saved archive is missing or changed, so this job is read-only. "
                           "You can still review or download the verified Markdown, or convert the file again.",
                )
            else:
                state.update(
                    status="error",
                    resumable=False,
                    volumes=[],
                    verified_output_available=False,
                    has_source_preview=False,
                    error="The saved output is missing or changed. Convert the file again.",
                )
            return state

        # Output artifact digest(s) match on disk. Perform version-aware record validation.
        if _is_legacy_record(raw_record):
            legacy_ok, _ = _validate_legacy_record(directory, state)
            if legacy_ok:
                state["legacy_record"] = True
                state["read_only"] = True
                state["read_only_reason"] = LEGACY_RERUN_REASON
                state["verified_output_available"] = True
                state["has_source_preview"] = False  # Legacy records have no verified source_sha256.
                state.pop("recovery_pending", None)
                if isinstance(state.get("pages"), dict):
                    shutil.rmtree(directory / "pages", ignore_errors=True)
                return state
            _mark_readonly_mismatch(state, verified_output=True)
            return state

        valid_ok, _ = _validate_job_record(directory, state)
        if valid_ok:
            _finish_review_source_move(directory, state)
            if isinstance(state.get("pages"), dict):
                shutil.rmtree(directory / "pages", ignore_errors=True)
            state["has_source_preview"] = _has_verified_source_preview(directory, state)
            state["verified_output_available"] = True
            state.pop("recovery_pending", None)
            return state

        _mark_readonly_mismatch(state, verified_output=True)
        return state

    # 3. Malformed record with broken artifacts field or non-string status (no matching digest): offer nothing.
    if recorded and (
        "artifacts" in raw_record
        or not isinstance(raw_record.get("status"), str)
    ):
        _mark_readonly_mismatch(state, verified_output=False)
        return state

    # 4. Missing/damaged JSON or pre-digest record with output.md present: review-only unverified .partial.md.
    if "output.md" in files:
        state.update(
            status="error",
            unverified=True,
            resumable=False,
            volumes=[],
            artifacts=None,
            has_source_preview=False,
            verified_output_available=False,
            download_name=Path(state["filename"]).stem + ".partial.md",
            volumes_name=None,
            error="This job's record does not show that it finished with this output, so "
                  "its output could not be verified. Download it for review only, or "
                  "convert the file again.",
        )
        return state

    # 5. Interrupted non-page job without output.md.
    state.update(
        status="error",
        resumable="checkpoint.json" in files,
        has_source_preview=False,
        verified_output_available=False,
    )
    if not isinstance(state.get("error"), str) or not state["error"]:
        state["error"] = "Conversion interrupted. Re-upload to retry."
    return state


def restore_jobs():
    """Rebuild the in-memory index at startup, including pre-index outputs.

    Expiry uses the retention the user saved. If the settings cannot be read,
    nothing is deleted this time: a wrong default must never expire jobs.
    Each job directory is parsed in isolation so one malformed record never
    blocks startup or affects other jobs.
    """
    try:
        days = load_config()["retention_days"]
        if type(days) is not int or not 1 <= days <= 365:
            raise ValueError("Invalid job retention setting")
        cutoff = time.time() - days * 86400
    except ValueError:
        app.logger.warning("Settings unreadable; jobs kept until retention can be checked")
        cutoff = None
    for pattern in (".inspect-*", ".rerun-*"):
        try:
            stale_entries = list(TEMP_DIR.glob(pattern))
        except OSError:
            stale_entries = []
        for stale in stale_entries:
            try:
                if stale.is_dir() and not fs.linked(stale):
                    shutil.rmtree(stale, ignore_errors=True)
            except OSError:
                pass
    for directory in TEMP_DIR.iterdir():
        try:
            if (fs.linked(directory) or not directory.is_dir()
                    or not re.fullmatch("[a-f0-9]{32}", directory.name)):
                continue
        except OSError:
            continue
        _sweep_job_temp_files(directory)
        try:
            files = {name: directory / name for name in ("job.json", "checkpoint.json", "output.md")
                     if not fs.linked(directory / name) and (directory / name).is_file()}
            if not files:
                continue
            if cutoff is not None and max(p.stat().st_mtime for p in files.values()) < cutoff:
                shutil.rmtree(directory)
                continue
            _JOBS[directory.name] = _restore_one_job(directory, files)
        except Exception:
            app.logger.warning("Unable to restore or expire a job (%s)", directory.name)
            try:
                mtime = directory.stat().st_mtime
            except OSError:
                mtime = time.time()
            fallback = {
                "job_id": directory.name,
                "filename": f"recovered-{directory.name[:8]}.md",
                "updated_at": mtime,
            }
            _mark_readonly_mismatch(fallback, verified_output=False)
            _JOBS[directory.name] = fallback


def _artifacts_intact(directory, state):
    """True if every artifact in the job record matches its recorded SHA-256."""
    artifacts = state.get("artifacts")
    if not isinstance(artifacts, dict) or "output.md" not in artifacts:
        return False
    for name, digest in artifacts.items():
        if name not in ("output.md", "volumes.zip"):
            return False
        if not isinstance(digest, str) or not _SHA256_RE.match(digest):
            return False
        opened = _open_artifact(directory, name)
        if opened is None:
            return False
        with opened:
            if _hash_stream(opened) != digest:
                return False
    return True


def _open_artifact(directory, name):
    """Open a job artifact: a regular, single-link file in the real job folder, never a link."""
    if fs.linked(directory) or directory.resolve().parent != TEMP_DIR.resolve():
        return None
    try:
        fd = fs.open(directory / name, os.O_RDONLY | fs.NOFOLLOW | fs.NONBLOCK)
    except OSError:
        return None
    info = fs.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        fs.close(fd)
        return None
    return os.fdopen(fd, "rb")


def _set_job(job_id, durable=False, unique_filename_stem=None, after_save=None, review_source=None, **patch):
    """Update a job. ``durable``: the job record must reach disk (else OSError).

    When ``durable=True``, the in-memory state is updated only after ``job.json``
    commits to disk (and optional ``after_save`` / ``review_source`` completes),
    so a failed commit never leaves stale commit fields in memory and pollers
    never observe ``done`` before the review source PDF is in place.
    """
    with _JOBS_LOCK:
        if unique_filename_stem is not None:
            patch["filename"] = _unique_output_filename_locked(unique_filename_stem)
        existing = _JOBS.get(job_id)
        candidate = dict(existing) if existing is not None else {"job_id": job_id}
        candidate.update(patch)
        candidate["updated_at"] = time.time()
        if candidate.get("status") not in ("done", "partial"):
            candidate.pop("record_sha256", None)
        if candidate.get("status") != "running":
            try:
                _save_job(candidate)
            except OSError:
                app.logger.warning("Unable to save job history")
                if durable:
                    raise
                candidate.setdefault("warnings", []).append("Could not save job history.")
            else:
                if after_save is not None:
                    try:
                        after_save()
                    except Exception as exc:
                        app.logger.warning(
                            "Post-commit hook failed (job=%s, type=%s)",
                            job_id, type(exc).__name__,
                        )
                if review_source is not None:
                    try:
                        moved = _keep_review_source(review_source, TEMP_DIR / job_id)
                    except Exception as exc:
                        app.logger.warning(
                            "Post-commit review source move failed (job=%s, type=%s)",
                            job_id, type(exc).__name__,
                        )
                        moved = False
                    if not moved and candidate.get("has_source_preview"):
                        candidate["has_source_preview"] = False
                        try:
                            _save_job(candidate)
                        except OSError:
                            app.logger.warning(
                                "Unable to persist preview status after move failure (job=%s)",
                                job_id,
                            )
        _JOBS[job_id] = candidate


def _get_job(job_id):
    with _JOBS_LOCK:
        state = _JOBS.get(job_id)
        return dict(state) if state else None


def _run_conversion(job_id, input_path, output_path,
                    job_dir, config, use_ai_flag, use_ocr_flag,
                    provider, api_key, vision_model, override_model):
    """Run conversion in a background thread, streaming progress to _JOBS."""
    committed = False
    has_preview = input_path.suffix.lower() == ".pdf"
    try:
        use_vision = use_ai_flag and use_ocr_flag

        def progress_callback(current, total, message):
            pct = int((current / total) * 100) if total else 0
            _set_job(job_id,
                     status='running',
                     current=current,
                     total=total,
                     percent=max(0, min(100, pct)),
                     message=message or '')

        kwargs = {
            'use_ai': use_ai_flag,
            'use_ocr': use_ocr_flag,
            'use_vision': use_vision,
            'checkpoint_dir': str(job_dir),
            'progress_callback': progress_callback,
        }
        token = _CANCELS.get(job_id)
        if token is not None:
            kwargs['check_cancel'] = lambda: token.cancelled

        if use_ai_flag:
            client = ClientFactory.get_client(provider, api_key, config["local_base_url"])
            client.models = _models_for_provider(provider, config)
            kwargs.update(ai_client=client, ai_model=override_model, vision_model=vision_model,
                          custom_prompt=config.get("custom_prompt") or None)

        _set_job(job_id, status="running", message="Starting conversion...")
        started = time.monotonic()
        screen_findings = _screen_pdf(input_path, job_id, token) if input_path.suffix.lower() == ".pdf" else None

        cost_info = converter.convert_file(
            input_path=str(input_path),
            output_path=str(output_path),
            **kwargs
        )[2]

        failed = cost_info.get("failed_pages", [])
        (job_dir / "checkpoint.json").unlink(missing_ok=True)
        count = cost_info.get("page_count")
        if failed and type(count) is int and outcome(count - len(failed) - len(cost_info.get("blank_pages", [])),
                                                    len(failed)) == "failed":
            output_path.unlink(missing_ok=True)
            _set_job(job_id, status="error", percent=100, resumable=False, failed_pages=failed,
                     elapsed_s=round(time.monotonic() - started, 2),
                     error=f"No page could be converted: pages {ranges(failed)} failed. Review the original.",
                     warnings=cost_info.get("warnings", []))
            return
        with open(output_path, "rb") as stream:
            artifacts = {"output.md": _hash_stream(stream)}
        page_details = []
        if type(count) is int and count > 0:
            from doc2md.results import PageReport
            failed_set, blank_set = set(failed), set(cost_info.get("blank_pages") or ())
            reports = [PageReport(n, "failed" if n in failed_set else "blank" if n in blank_set else "ok")
                       for n in range(1, count + 1)]
            page_details = _build_page_details(
                reports, output_path, screen_findings,
                source_pdf_path=input_path if input_path.suffix.lower() == ".pdf" else None,
            )
        state = _get_job(job_id) or {}
        stem = Path(state.get("filename") or "document.md").stem + (".partial" if failed else "")
        has_preview = input_path.suffix.lower() == ".pdf"
        source_sha256 = None
        if has_preview and input_path.is_file():
            with open(input_path, "rb") as src_stream:
                source_sha256 = _hash_stream(src_stream)
        page_counts = None
        if page_details:
            page_counts = {"ok": 0, "blank": 0, "failed": 0, "skipped": 0}
            for item in page_details:
                if item["status"] in page_counts:
                    page_counts[item["status"]] += 1
        pw_map = _partition_warnings(cost_info.get("warnings", []))
        rebuilt_warnings = _rebuild_warnings(pw_map, len(page_details)) if page_details else list(cost_info.get("warnings", []))
        cost_info["warnings"] = list(rebuilt_warnings)
        needs_review_count = sum(1 for p in page_details if p.get("needs_review"))
        terminal_patch = dict(
            record_version=RECORD_VERSION,
            status="partial" if failed else "done",
            percent=100,
            message="Review failed pages" if failed else "Complete.",
            elapsed_s=round(time.monotonic() - started, 2),
            cost_info=cost_info,
            failed_pages=list(failed),
            failure_notice_pages=list(failed),
            page_counts=page_counts,
            artifacts=artifacts,
            download_name=stem + ".md",
            warnings=rebuilt_warnings,
            page_warnings=pw_map if page_details else None,
            page_details=page_details,
            screen_findings=screen_findings,
            needs_review_count=needs_review_count,
            source_sha256=source_sha256,
            has_source_preview=has_preview,
        )
        state = _get_job(job_id) or state
        digest_state = dict(state)
        digest_state.update(terminal_patch)
        terminal_patch["record_sha256"] = _compute_record_digest(digest_state)
        digest_state["record_sha256"] = terminal_patch["record_sha256"]
        if not _validate_job_record(job_dir, digest_state)[0]:
            raise RuntimeError("Job record failed pre-publish validation")
        _set_job(
            job_id,
            durable=True,
            review_source=input_path if has_preview else None,
            **terminal_patch,
        )
        committed = True
    except Exception as exc:
        if not committed:
            app.logger.error("Conversion failed (job=%s, type=%s)", job_id, type(exc).__name__)
            token = _CANCELS.get(job_id)
            if token is not None and token.cancelled:
                error = "Cancelled."
            elif isinstance(exc, ProviderError):
                error = str(exc)
            elif isinstance(exc, PermissionError) and "password-protected" in str(exc):
                error = "PDF is password-protected."
            elif isinstance(exc, PermissionError):
                error = "Access denied. Check provider and file permissions."
            else:
                error = "Conversion failed. Check the file type and installed readers."
            _set_job(job_id, status="error", error=error,
                     resumable=(job_dir / "checkpoint.json").exists())
    finally:
        _CANCELS.pop(job_id, None)
        keep_for_retry = committed and has_preview and not (job_dir / REVIEW_SOURCE_NAME).exists()
        if not keep_for_retry:
            try:
                input_path.unlink(missing_ok=True)
            except OSError:
                app.logger.warning("Unable to remove input file after conversion (job=%s)", job_id)
        if not (job_dir / "checkpoint.json").exists():
            for marker in job_dir.glob("?" * 64):
                try:
                    marker.unlink(missing_ok=True)
                except OSError:
                    pass


def _job_input(directory, state):
    """The kept input copy of a page job, if it is still a private regular file."""
    name = state.get("input_name")
    if not _valid_input_basename(name):
        return None
    path = directory / name
    try:
        info = path.lstat()
    except OSError:
        return None
    return path if stat.S_ISREG(info.st_mode) else None


def _stage_file(directory, name, write):
    """Write a private file in ``directory``, move it to ``name`` atomically; return its SHA-256."""
    fd, staged = fs.mkstemp(dir=directory, prefix=".stage-")
    try:
        with os.fdopen(fd, "wb") as stream:
            write(stream)
        with open(staged, "rb") as stream:
            digest = _hash_stream(stream)
        fs.replace(staged, directory / name)
        return digest
    except BaseException:
        Path(staged).unlink(missing_ok=True)
        raise


def _volume_zip(job_dir, source, result, split_pages, stem):
    """Publish volumes + index into the job folder and bundle them as one zip.

    Returns ``(member names, zip SHA-256)``. The set is verified against its
    index digests before it is bundled.
    """
    import zipfile
    from doc2md.export import publish_volumes, verify_volume_set
    folder = job_dir / "volumes"
    shutil.rmtree(folder, ignore_errors=True)
    fs.mkdir(folder, 0o700)
    # The same publisher as CLI and MCP: a staged, verified folder placed by one rename.
    published = publish_volumes(source, folder / (stem + ".md"), result.body, split_pages)
    if verify_volume_set(published["index"])["state"] != "complete":
        raise RuntimeError("Volume set failed verification")
    files = [published["index"], *published["volumes"]]

    def write(stream):
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path in files:
                bundle.write(path, Path(path).name)
    digest = _stage_file(job_dir, "volumes.zip", write)
    shutil.rmtree(folder, ignore_errors=True)
    return [Path(path).name for path in files], digest


def _page_error(exc, cancelled):
    """User message and whether the job can be resumed from its checkpoints."""
    from doc2md.errors import CorruptDocument, EncryptedDocument, InvalidOptions, UnsupportedFormat
    if cancelled:
        return "Cancelled. Resume to continue.", True
    if isinstance(exc, EncryptedDocument):
        return "PDF is password-protected.", False
    if isinstance(exc, (CorruptDocument, UnsupportedFormat, InvalidOptions)):
        return "The file could not be read as a PDF.", False
    if isinstance(exc, _PageLimit):
        return str(exc), False
    return "Conversion stopped. Resume to continue from the last saved pages.", True


class _PageLimit(Exception):
    pass


def _check_page_limit(path, limits):
    from doc2md.api import IMAGE_EXTENSIONS
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        from doc2md.engine.image_engine import image_frame_count
        try:
            pages = image_frame_count(path)
        except Exception:
            return
        if pages > limits.max_pages:
            raise _PageLimit(f"The image has {pages:,} pages; the limit is {limits.max_pages:,}. "
                             "Set DOC2MD_MAX_PAGES to raise it.")
        return
    import pymupdf
    try:
        with pymupdf.open(str(path)) as doc:
            pages = doc.page_count
    except Exception:
        return  # The converter reports unreadable files itself.
    if pages > limits.max_pages:
        raise _PageLimit(f"The PDF has {pages:,} pages; the limit is {limits.max_pages:,}. "
                         "Set DOC2MD_MAX_PAGES to raise it.")


def _run_pages(job_id, job_dir):
    """Convert a PDF or image through the page-window engine, resumable from checkpoints."""
    from doc2md import ConvertOptions, convert as convert_document
    from doc2md.engine import Execution, PageCheckpointStore
    from doc2md.engine.docling_engine import clear_converter_cache
    from doc2md.engine.slots import default_workers, shared_slots
    state = _get_job(job_id) or {}
    spec = state.get("pages") or {}
    token = _CANCELS[job_id]
    input_path = _job_input(job_dir, state)
    result = None
    committed = False
    is_pdf = False
    try:
        if input_path is None:
            raise _PageLimit("The saved input is missing. Convert the file again.")
        limits = _limits()
        _check_page_limit(input_path, limits)

        def progress(event):
            total, phase = event.total or 0, event.phase
            patch = {"status": "running", "message": event.message or ""}
            if total:
                patch["current"] = int(event.current)
                patch["total"] = int(total)
            if phase == "classify" and total:
                patch["percent"] = int(10 * event.current / total)
            elif phase in ("extract", "") and total:
                patch["percent"] = min(99, 10 + int(89 * event.current / total))
            if phase == "estimate":
                patch["estimate"] = event.message
            _set_job(job_id, **patch)

        budget = min(limits.max_page_workers, default_workers())
        docling_cap = min(limits.max_page_workers, default_workers(docling=True))
        if spec.get("low_memory"):
            cap = 1
            docling_cap = 1
        else:
            cap = budget
        execution = Execution(
            page_store=PageCheckpointStore(job_dir / "pages"),
            quiet_workers=True,
            max_workers=cap,
            slots=shared_slots(budget, docling_count=docling_cap),
            min_parallel_windows=1,
        )
        started = time.monotonic()
        _set_job(job_id, status="running", message="Starting conversion...", started_at=time.time())
        page_range = tuple(spec["page_range"]) if spec.get("page_range") else None
        bates_prefix = spec.get("bates_prefix") if isinstance(spec.get("bates_prefix"), str) else ""
        result = convert_document(input_path,
                                  ConvertOptions(force_ocr=bool(spec.get("use_ocr")), page_range=page_range,
                                                 keep_pleading_numbers=bool(spec.get("keep_pleading_numbers", False)),
                                                 strip_repeated_headers_footers=bool(spec.get("strip_repeated_headers_footers", False)),
                                                 bates_prefix=bates_prefix),
                                  progress=progress, cancel=token, execution=execution)
        failed = result.failed_pages
        warnings = list(result.warnings)
        if result.outcome == "failed":
            # Pages failed and none converted: a failed job, with nothing to download.
            error = result.all_failed()
            result.release()
            input_path.unlink(missing_ok=True)
            _set_job(job_id, status="error", percent=100, error=str(error), resumable=False,
                     elapsed_s=round(time.monotonic() - started, 2),
                     failed_pages=failed, warnings=warnings, accounting=result.accounting(),
                     trust_summary=result.trust_summary(), page_counts=result.page_counts(), volumes=[])
            return
        # A partial result is named .partial everywhere: download, archive, index and volumes.
        from doc2md.engine.assemble import build_page_map
        stem = Path(state["filename"]).stem + (".partial" if failed else "")
        page_map_entries = []

        def _write_md_and_map(stream):
            _, entries = result.write_markdown_with_map(stream)
            if entries:
                page_map_entries.extend(entries)

        md_digest = _stage_file(job_dir, "output.md", _write_md_and_map)
        artifacts = {"output.md": md_digest}
        page_map = build_page_map(md_digest, page_map_entries) if page_map_entries else None
        volumes = []
        if spec.get("split_pages"):
            volumes, artifacts["volumes.zip"] = _volume_zip(job_dir, input_path, result, spec["split_pages"], stem)
        is_pdf = input_path.suffix.lower() == ".pdf"
        source_sha256 = (
            result.source.sha256
            if getattr(result, "source", None) and isinstance(getattr(result.source, "sha256", None), str)
            else None
        )
        if is_pdf and (not source_sha256 or not _SHA256_RE.match(source_sha256)):
            with open(input_path, "rb") as src_stream:
                source_sha256 = _hash_stream(src_stream)
        screen_findings = _screen_pdf(input_path, job_id, token) if is_pdf else None
        page_details = _build_page_details(
            result.pages, job_dir / "output.md", screen_findings,
            source_pdf_path=input_path if is_pdf else None,
            page_map=page_map,
        )
        page_warnings_map = _extract_warnings_breakdown(result)
        warnings = _rebuild_warnings(page_warnings_map, len(result.pages))
        cost_info = {"cost": 0, "input_tokens": 0, "output_tokens": result.usage.output_tokens,
                     "estimated_tokens": True, "method": result.method, "page_count": len(result.pages),
                     "failed_pages": failed, "blank_pages": result.blank_pages, "warnings": list(warnings)}
        page_counts = result.page_counts()
        needs_review_count = sum(1 for p in page_details if p.get("needs_review"))
        terminal_patch = dict(
            record_version=RECORD_VERSION,
            status="partial" if failed else "done",
            percent=100,
            current=len(result.pages),
            total=len(result.pages),
            elapsed_s=round(time.monotonic() - started, 2),
            message="Review failed pages" if failed else "Complete.",
            cost_info=cost_info,
            failed_pages=list(failed),
            failure_notice_pages=list(failed),
            warnings=warnings,
            page_warnings=page_warnings_map,
            accounting=result.accounting(),
            trust_summary=result.trust_summary(),
            page_counts=page_counts,
            volumes=volumes,
            resumable=False,
            error=None,
            artifacts=artifacts,
            download_name=stem + ".md",
            volumes_name=stem + ".volumes.zip" if volumes else None,
            page_details=page_details,
            page_map=page_map,
            source_sha256=source_sha256,
            screen_findings=screen_findings,
            needs_review_count=needs_review_count,
            has_source_preview=is_pdf,
        )
        if spec.get("strip_repeated_headers_footers"):
            repeated_margins = {}
            for pnum, keys in sorted(getattr(result.body, "removed_margins", {}).items()):
                for key in keys:
                    repeated_margins.setdefault(key, []).append(int(pnum))
            terminal_patch["repeated_margins"] = repeated_margins
        bates_state = _initial_bates_state(page_details)
        if bates_state:
            terminal_patch["bates_state"] = bates_state
        state = _get_job(job_id) or state
        digest_state = dict(state)
        digest_state.update(terminal_patch)
        terminal_patch["record_sha256"] = _compute_record_digest(digest_state)
        digest_state["record_sha256"] = terminal_patch["record_sha256"]
        if not _validate_job_record(job_dir, digest_state, require_map_match=True)[0]:
            raise RuntimeError("Job record failed pre-publish validation")
        # Commit: the job record, with every artifact's digest, source digest,
        # whole-record checksum, and out-of-band page map, is written atomically
        # after all artifacts exist. Only then are the input copy and page
        # checkpoints removed or moved to the review source.
        _set_job(
            job_id,
            durable=True,
            review_source=input_path if is_pdf else None,
            **terminal_patch,
        )
        committed = True
    except Exception as exc:
        app.logger.error("Conversion failed (job=%s, type=%s)", job_id, type(exc).__name__)
        error, resumable = _page_error(exc, token.cancelled)
        resumable = resumable and input_path is not None and input_path.exists()
        if result is not None and hasattr(result.body, "keep"):
            result.body.keep()  # Converted but not saved: resume reuses every page.
        if not resumable:
            if input_path is not None:
                try:
                    input_path.unlink(missing_ok=True)
                except OSError:
                    pass
            shutil.rmtree(job_dir / "pages", ignore_errors=True)
        _set_job(job_id, status="error", error=error, resumable=resumable)
    finally:
        # Post-commit cleanup is strictly separate from conversion failure handling:
        # a checkpoint or leftover input unlink failure never rewrites a committed job
        # and is retried automatically on startup.
        if committed:
            if result is not None:
                try:
                    result.release()
                except Exception as cleanup_exc:
                    app.logger.warning(
                        "Post-commit checkpoint cleanup failed (job=%s, type=%s); will retry on restart",
                        job_id, type(cleanup_exc).__name__,
                    )
            if not is_pdf and input_path is not None:
                try:
                    input_path.unlink(missing_ok=True)
                except OSError as cleanup_exc:
                    app.logger.warning(
                        "Post-commit input cleanup failed (job=%s, type=%s); will retry on restart",
                        job_id, type(cleanup_exc).__name__,
                    )
        try:
            clear_converter_cache()
        finally:
            _CANCELS.pop(job_id, None)


def _run_queued_job(job_id, target, args):
    global _ACTIVE_JOB_ID
    try:
        token = _CANCELS.get(job_id)
        if token is not None and token.cancelled:
            state = _get_job(job_id) or {}
            paged = isinstance(state.get("pages"), dict)
            job_dir = TEMP_DIR / job_id
            kept = paged and _job_input(job_dir, state) is not None
            if not kept:
                inp = _job_input(job_dir, state)
                if inp is not None:
                    inp.unlink(missing_ok=True)
            _set_job(job_id, status="error",
                     error="Cancelled. Resume to continue." if kept else "Cancelled.",
                     resumable=kept)
            _CANCELS.pop(job_id, None)
            return
        target(job_id, *args)
    finally:
        with _QUEUE_LOCK:
            if _ACTIVE_JOB_ID == job_id:
                _ACTIVE_JOB_ID = None
            _pump_queue_locked()


def _pump_queue_locked():
    global _ACTIVE_JOB_ID
    while _ACTIVE_JOB_ID is None and _JOB_QUEUE:
        job_id, target, args = _JOB_QUEUE.popleft()
        token = _CANCELS.get(job_id)
        if token is not None and token.cancelled:
            state = _get_job(job_id) or {}
            paged = isinstance(state.get("pages"), dict)
            job_dir = TEMP_DIR / job_id
            kept = paged and _job_input(job_dir, state) is not None
            if not kept:
                inp = _job_input(job_dir, state)
                if inp is not None:
                    inp.unlink(missing_ok=True)
            _set_job(job_id, status="error",
                     error="Cancelled. Resume to continue." if kept else "Cancelled.",
                     resumable=kept)
            _CANCELS.pop(job_id, None)
            continue
        _ACTIVE_JOB_ID = job_id
        try:
            threading.Thread(target=_run_queued_job, daemon=True, args=(job_id, target, args)).start()
        except RuntimeError:
            _ACTIVE_JOB_ID = None
            _CANCELS.pop(job_id, None)
            raise


def _start(job_id, target, *args):
    from doc2md import CancelToken
    with _QUEUE_LOCK:
        _CANCELS[job_id] = CancelToken()
        _JOB_QUEUE.append((job_id, target, args))
        try:
            _pump_queue_locked()
        except RuntimeError:
            _CANCELS.pop(job_id, None)
            raise


@app.post("/api/convert")
def convert():
    local_path = request.form.get("path", "")
    if not fs.WINDOWS:
        local_path = local_path.strip()
    file = request.files.get("file")
    if local_path:
        name = Path(local_path).name
    elif file and file.filename:
        name = file.filename
    else:
        return jsonify(error="Select a file"), 400
    suffix = Path(name).suffix.lower()
    if suffix not in _input_suffixes():
        return jsonify(error="Unsupported format"), 400
    filename = (secure_filename(Path(name).stem) or "document") + suffix
    config = load_config()
    preset = request.form.get("preset", "").strip().lower()
    if preset and preset not in {"fast", "accurate"}:
        return jsonify(error="Unknown preset"), 400
    use_ai = request.form.get("use_ai", "false").lower() == "true"
    low_memory = request.form.get("low_memory", "false").lower() == "true"
    raw_ocr = request.form.get("use_ocr")
    use_ocr = (raw_ocr.lower() == "true") if raw_ocr is not None else (preset == "accurate" and suffix == ".pdf")
    output_format = request.form.get("output_format", "markdown").strip().lower() or "markdown"
    if output_format not in OUTPUT_FORMATS:
        return jsonify(error="Unsupported output format"), 400
    split = request.form.get("split_pages", "").strip()
    page_start_raw = request.form.get("page_start", "").strip()
    page_end_raw = request.form.get("page_end", "").strip()
    provider, model, api_key, vision = "local", None, "", None
    if raw_ocr is not None and use_ocr and suffix != ".pdf":
        return jsonify(error="OCR requires a PDF"), 400
    from doc2md.api import IMAGE_EXTENSIONS
    page_range = None
    if page_start_raw or page_end_raw:
        if not (page_start_raw.isdigit() and page_end_raw.isdigit()):
            return jsonify(error="Page range must be two whole numbers (start and end)"), 400
        p_start, p_end = int(page_start_raw), int(page_end_raw)
        if not 1 <= p_start <= p_end:
            return jsonify(error="Start page must be at least 1 and no greater than end page"), 400
        if (suffix != ".pdf" and suffix not in IMAGE_EXTENSIONS) or use_ai:
            return jsonify(error="Page ranges are supported for PDFs and multi-page images converted locally without AI"), 400
        page_range = [p_start, p_end]
    split_pages = None
    if split and split != "0":
        if not split.isdigit() or not 1 <= int(split) <= 100_000:
            return jsonify(error="Pages per volume must be a whole number from 1 to 100000"), 400
        if (suffix != ".pdf" and suffix not in IMAGE_EXTENSIONS) or use_ai:
            return jsonify(error="Volumes need a PDF or multi-page image converted without AI"), 400
        split_pages = int(split)
    roots = _allowed_roots(config) if local_path else []
    if local_path and not roots:
        return jsonify(error="Add an allowed folder in Settings to convert by path"), 400
    if use_ai:
        provider, model = request.form.get("provider"), request.form.get("model")
        if not provider or not _available(provider):
            return jsonify(error="Select an available provider"), 400
        if suffix not in {".pdf", ".epub"} or (provider == "datalab" and suffix != ".pdf"):
            return jsonify(error="AI requires PDF or EPUB. DataLabs requires PDF."), 400
        api_key = config["api_keys"].get(provider, "").strip()
        if provider != "local" and not api_key:
            return jsonify(error="Set a key for this provider"), 400
        if provider == "local":
            if config["local_acknowledged"] is not True:
                return jsonify(error="Confirm the local runtime in Settings before using AI."), 400
            try:
                config["local_base_url"] = local_url(config["local_base_url"])
            except (ValueError, OSError):
                return jsonify(error="Invalid local endpoint"), 400
        models = _models_for_provider(provider, config)
        if not model or model not in models:
            return jsonify(error="Select a valid model for this provider"), 400
        vision = request.form.get("vision_model", model) if use_ocr else None
        if (use_ocr and (vision != model or not models[model].get("vision"))) or (
                not use_ocr and request.form.get("vision_model")):
            return jsonify(error="Select one vision-capable model for OCR"), 400

    # PDFs and raster images converted locally go through the page-window engine:
    # resumable from page checkpoints in the job folder, with shared Docling slots.
    paged = (suffix == ".pdf" or suffix in IMAGE_EXTENSIONS) and not use_ai
    job_id = secrets.token_hex(16)
    job_dir = TEMP_DIR / job_id
    input_path = job_dir / filename
    try:
        fs.mkdir(job_dir, 0o700)
    except OSError:
        return jsonify(error="Unable to create upload folder"), 500
    try:
        if local_path:
            _stage_local_input(local_path, roots, input_path, _limits().max_file_mb << 20)
        else:
            file.save(input_path)
        if use_ai and not use_ocr and provider != "datalab":
            # Independent attempts may copy a snapshot. The converter validates
            # the model, prompt and extracted input before reusing any chunk.
            with open(input_path, "rb") as stream:
                identity = _hash_stream(stream)
            for prior in TEMP_DIR.glob("*/checkpoint.json"):
                if fs.linked(prior) or fs.linked(prior.parent):
                    continue
                if (prior.parent / identity).is_file():
                    try:
                        shutil.copyfile(prior, job_dir / "checkpoint.json")
                        break
                    except FileNotFoundError:
                        continue
            (job_dir / identity).touch()
        bates_prefix = (request.form.get("bates_prefix") or "").strip()
        if bates_prefix:
            from doc2md import ConvertOptions
            bates_prefix = ConvertOptions(bates_prefix=bates_prefix).bates_prefix
        pages_spec = {"use_ocr": use_ocr, "split_pages": split_pages,
                      "keep_pleading_numbers": request.form.get("keep_pleading_numbers") == "true",
                      "strip_repeated_headers_footers": request.form.get("strip_repeated_headers_footers") == "true",
                      "page_range": page_range, "low_memory": low_memory}
        if bates_prefix:
            pages_spec["bates_prefix"] = bates_prefix
        extra = {"pages": pages_spec} if paged else {}
        # The job record must reach disk before the job starts: without it a restart
        # could not tell an unfinished job from a finished one.
        _set_job(job_id, durable=True, unique_filename_stem=Path(filename).stem,
                 status="queued",
                 input_name=filename, percent=0, current=0, total=1, message="Queued...",
                 started_at=time.time(), output_format=output_format, page_range=page_range,
                 low_memory=low_memory,
                 preset=preset or ("accurate" if use_ocr else "fast"),
                 provider=provider, model=model, **extra)
        if paged:
            _start(job_id, _run_pages, job_dir)
        else:
            _start(job_id, _run_conversion, input_path, job_dir / "output.md", job_dir,
                   config, use_ai, use_ocr, provider, api_key, vision, model)
    except (InputDenied, ValueError) as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
        if isinstance(exc, InputDenied):
            return jsonify(error="Choose a regular file inside an allowed folder"), 400
        return jsonify(error=str(exc)), 400
    except (OSError, RuntimeError):
        shutil.rmtree(job_dir, ignore_errors=True)
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
        return jsonify(error="Unable to stage upload or start conversion"), 500
    return jsonify(job_id=job_id, status="queued")


@app.post("/api/jobs/<job_id>/cancel")
def cancel_job(job_id):
    token = _CANCELS.get(job_id)
    if token is None:
        with _JOBS_LOCK:
            rerun_token = _RERUN_CANCELS.get(job_id)
        if rerun_token is not None:
            rerun_token.cancel()
            return jsonify(status="cancelling", job_id=job_id)
        return jsonify(error="Job is not running"), 409
    token.cancel()
    # If the job is still waiting in the FIFO queue (not yet active), remove and finalize it immediately.
    with _QUEUE_LOCK:
        if _ACTIVE_JOB_ID != job_id:
            removed = False
            remaining = deque()
            while _JOB_QUEUE:
                entry = _JOB_QUEUE.popleft()
                if entry[0] == job_id:
                    removed = True
                else:
                    remaining.append(entry)
            _JOB_QUEUE.extend(remaining)
            if removed:
                state = _get_job(job_id) or {}
                paged = isinstance(state.get("pages"), dict)
                job_dir = TEMP_DIR / job_id
                kept = paged and _job_input(job_dir, state) is not None
                if not kept:
                    inp = _job_input(job_dir, state)
                    if inp is not None:
                        inp.unlink(missing_ok=True)
                _set_job(job_id, status="error",
                         error="Cancelled. Resume to continue." if kept else "Cancelled.",
                         resumable=kept)
                _CANCELS.pop(job_id, None)
    return jsonify(status="cancelling", job_id=job_id)


@app.post("/api/jobs/<job_id>/resume")
def resume_job(job_id):
    """Continue a stopped page job from its checkpoints (same input copy)."""
    with _JOBS_LOCK:
        state = _JOBS.get(job_id)
        if state is None:
            return jsonify(error="Unknown job"), 404
        directory = TEMP_DIR / job_id
        if (state["status"] != "error" or not state.get("resumable")
                or not isinstance(state.get("pages"), dict) or fs.linked(directory)
                or _job_input(directory, state) is None):
            return jsonify(error="Nothing to resume. Convert the file again."), 409
        state["status"] = "queued"
    _set_job(job_id, status="queued", percent=0, message="Resuming...", error=None, resumable=False)
    try:
        _start(job_id, _run_pages, directory)
    except RuntimeError:
        _set_job(job_id, status="error", error="Unable to start conversion", resumable=True)
        return jsonify(error="Unable to start conversion"), 500
    return jsonify(job_id=job_id, status="queued")


def _open_allowed_dir(value, roots):
    """Open an allowed directory by walking from its allowed root with O_NOFOLLOW."""
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise InputDenied()
    path = Path(value if fs.WINDOWS else value.strip()).expanduser()
    if not path.is_absolute() or _outside_windows_roots(path, roots) or fs.linked(path):
        raise InputDenied()
    try:
        resolved = fs.validate(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise InputDenied() from None
    root = next((r for r in roots if resolved == r or resolved.is_relative_to(r)), None)
    if root is None or not resolved.is_dir():
        raise InputDenied()
    flags = os.O_RDONLY | fs.NOFOLLOW | fs.DIRECTORY
    fd = fs.open(root, flags)
    try:
        for part in resolved.relative_to(root).parts:
            child = fs.open(part, flags, dir_fd=fd)
            fs.close(fd)
            fd = child
    except OSError:
        fs.close(fd)
        raise InputDenied() from None
    return resolved, root, fd


def _scan_allowed_folder(value, roots, recursive=True, limit=MAX_FOLDER_FILES):
    """Safely enumerate regular, non-symlink, single-link supported files in an allowed folder."""
    from doc2md._paths import is_appledouble
    folder, root, base_fd = _open_allowed_dir(value, roots)
    suffixes = _input_suffixes()
    files = []
    skipped = 0
    total_bytes = 0
    truncated = False
    try:
        for rel, dirs, names, dir_fd in fs.fwalk(".", dir_fd=base_fd):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            if not recursive:
                dirs.clear()
            current = folder if rel == "." else (folder / rel)
            for name in sorted(names):
                if Path(name).suffix.lower() not in suffixes:
                    continue
                try:
                    st = fs.stat_at(name, dir_fd=dir_fd, follow_symlinks=False)
                except OSError:
                    skipped += 1
                    continue
                if fs.reparse(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    skipped += 1
                    continue
                if is_appledouble(name, dir_fd=dir_fd):
                    continue
                candidate = current / name
                try:
                    resolved = candidate.resolve(strict=True)
                except (OSError, RuntimeError):
                    skipped += 1
                    continue
                if not resolved.is_relative_to(root):
                    skipped += 1
                    continue
                if len(files) >= limit:
                    truncated = True
                    break
                files.append(candidate)
                total_bytes += st.st_size
            if truncated:
                break
    finally:
        fs.close(base_fd)
    return folder, files, skipped, total_bytes, truncated


def _inspect_payload(report, name, limits):
    mem = _memory_info()
    data = {
        "name": name,
        "supported": report.supported,
        "encrypted": bool(report.encrypted),
        "size_mb": round(report.source.size_bytes / 1e6, 2) if report.source else None,
        "looks_like": "non_pdf",
        "recommended_split_pages": None,
        "system_memory_gb": mem["system_memory_gb"],
        "low_memory_machine": mem["low_memory_machine"],
        "memory_advice": None,
    }
    if report.pages:
        from doc2md import models as ocr_models
        from doc2md.engine.triage import TIER1_CLASSES
        triages = [p.triage or p.kind for p in report.pages]
        uses_docling = any(t in TIER1_CLASSES for t in triages) and ocr_models.models_ready()
        worker_cap = mem["docling_workers"] if uses_docling else mem["default_workers"]
        est = report.estimate(worker_cap, min_parallel_windows=1)
        data["low_memory_estimate"] = report.estimate(1, min_parallel_windows=1)
        data.update(est)
        data["triage_counts"] = report.triage_counts()
        data["uses_docling"] = uses_docling
        data["docling_workers"] = mem["docling_workers"]
        data["over_limit"] = len(report.pages) > limits.max_pages
        scanned_share = est.get("scanned_share", 0.0)
        scanned_pages = est.get("scanned_pages", 0)
        if scanned_share >= 0.7:
            data["looks_like"] = "scanned"
        elif scanned_share >= 0.15:
            data["looks_like"] = "mixed"
        else:
            data["looks_like"] = "digital"
        if len(report.pages) >= 500:
            data["recommended_split_pages"] = 500
        if mem["low_memory_machine"] and (
            scanned_pages >= 50
            or (len(report.pages) >= 200 and scanned_share >= 0.2)
            or len(report.pages) >= 500
        ):
            data["memory_advice"] = (
                f"This computer has {int(round(mem['system_memory_gb']))} GB of memory. "
                "Large scanned records take longer — consider splitting into 500-page volumes, "
                "turning on 'Use less memory' under Advanced, or closing other heavy apps."
            )
    return data


@app.post("/api/inspect")
def inspect_path():
    """Preflight a local file/folder under an allowed folder, or an uploaded file."""
    from doc2md import inspect as inspect_document
    from doc2md.errors import Doc2MdError
    limits = _limits()
    uploaded = request.files.get("file")
    if uploaded and uploaded.filename:
        suffix = Path(uploaded.filename).suffix.lower()
        name = (secure_filename(Path(uploaded.filename).stem) or "document") + suffix
        if suffix not in _input_suffixes():
            return jsonify(name=name, supported=False, looks_like="unsupported")
        try:
            with tempfile.TemporaryDirectory(dir=TEMP_DIR, prefix=".inspect-") as folder:
                staged = Path(folder) / name
                uploaded.save(staged)
                report = inspect_document(staged)
        except (Doc2MdError, OSError):
            return jsonify(error="Unable to read this file. Make sure it is a valid document."), 400
        return jsonify(_inspect_payload(report, name, limits))

    value = (request.get_json(silent=True) or {}).get("path", "")
    roots = _allowed_roots(load_config())
    if not roots:
        return jsonify(error="Add an allowed folder in Settings to convert by path"), 400
    # Check if the allowed path is a folder first.
    if isinstance(value, str) and value.strip() and "\0" not in value:
        raw_path = Path(value if fs.WINDOWS else value.strip()).expanduser()
        if (raw_path.is_absolute() and not _outside_windows_roots(raw_path, roots)
                and not fs.linked(raw_path) and raw_path.is_dir()):
            try:
                folder, files, skipped, total_bytes, truncated = _scan_allowed_folder(value, roots)
            except InputDenied:
                return jsonify(error="Choose a regular file or folder inside an allowed folder"), 400
            return jsonify(
                is_folder=True,
                name=folder.name or "folder",
                supported=bool(files),
                file_count=len(files),
                skipped_count=skipped,
                truncated=truncated,
                total_size_mb=round(total_bytes / 1e6, 2),
                sample_files=[f.name for f in files[:10]],
            )
    try:
        with tempfile.TemporaryDirectory(dir=TEMP_DIR, prefix=".inspect-") as folder:
            name = (secure_filename(Path(str(value)).stem) or "document") + Path(str(value)).suffix.lower()
            staged = Path(folder) / name
            _stage_local_input(value, roots, staged, limits.max_file_mb << 20)
            report = inspect_document(staged)
    except InputDenied:
        return jsonify(error="Choose a regular file inside an allowed folder"), 400
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except (Doc2MdError, OSError):
        return jsonify(error="Unable to read this file"), 400
    return jsonify(_inspect_payload(report, name, limits))


@app.post("/api/convert-folder")
def convert_folder():
    """Convert all supported regular files inside an allowlisted folder."""
    payload = request.get_json(silent=True) or request.form or {}
    value = str(payload.get("path", ""))
    if not fs.WINDOWS:
        value = value.strip()
    config = load_config()
    roots = _allowed_roots(config)
    if not roots:
        return jsonify(error="Add an allowed folder in Settings to convert by path"), 400
    preset = str(payload.get("preset", "fast")).strip().lower() or "fast"
    if preset not in {"fast", "accurate"}:
        return jsonify(error="Unknown preset"), 400
    output_format = str(payload.get("output_format", "markdown")).strip().lower() or "markdown"
    if output_format not in OUTPUT_FORMATS:
        return jsonify(error="Unsupported output format"), 400
    split_raw = str(payload.get("split_pages", "")).strip()
    split_pages = None
    if split_raw and split_raw != "0":
        if not split_raw.isdigit() or not 1 <= int(split_raw) <= 100_000:
            return jsonify(error="Pages per volume must be a whole number from 1 to 100000"), 400
        split_pages = int(split_raw)
    recursive = str(payload.get("recursive", "true")).lower() != "false"
    low_memory = str(payload.get("low_memory", "false")).lower() == "true"
    try:
        folder, files, skipped, _, truncated = _scan_allowed_folder(value, roots, recursive=recursive)
    except InputDenied:
        return jsonify(error="Choose a folder inside an allowed folder"), 400
    if not files:
        return jsonify(error="No supported documents were found in that folder"), 400

    from doc2md.api import IMAGE_EXTENSIONS
    limits = _limits()
    max_bytes = limits.max_file_mb << 20
    started_jobs = []
    errors = []
    for candidate in files:
        suffix = candidate.suffix.lower()
        filename = (secure_filename(candidate.stem) or "document") + suffix
        use_ocr = preset == "accurate" and suffix == ".pdf"
        paged = suffix == ".pdf" or suffix in IMAGE_EXTENSIONS
        job_id = secrets.token_hex(16)
        job_dir = TEMP_DIR / job_id
        input_path = job_dir / filename
        try:
            fs.mkdir(job_dir, 0o700)
            _stage_local_input(str(candidate), roots, input_path, max_bytes)
            raw_bates_prefix = payload.get("bates_prefix")
            bates_prefix = raw_bates_prefix.strip() if isinstance(raw_bates_prefix, str) else ""
            if bates_prefix:
                from doc2md import ConvertOptions
                bates_prefix = ConvertOptions(bates_prefix=bates_prefix).bates_prefix
            pages_spec = {"use_ocr": use_ocr, "split_pages": split_pages if paged else None,
                          "keep_pleading_numbers": payload.get("keep_pleading_numbers") is True,
                          "strip_repeated_headers_footers": payload.get("strip_repeated_headers_footers") is True,
                          "low_memory": low_memory}
            if bates_prefix:
                pages_spec["bates_prefix"] = bates_prefix
            extra = {"pages": pages_spec} if paged else {}
            _set_job(job_id, durable=True, unique_filename_stem=Path(filename).stem,
                     status="queued",
                     input_name=filename, percent=0, current=0, total=1, message="Queued...",
                     started_at=time.time(), output_format=output_format, preset=preset,
                     low_memory=low_memory, provider="local", model=None, **extra)
            if paged:
                _start(job_id, _run_pages, job_dir)
            else:
                _start(job_id, _run_conversion, input_path, job_dir / "output.md", job_dir,
                       config, False, False, "local", "", None, None)
            started_jobs.append({"job_id": job_id, "filename": filename, "status": "queued"})
        except (InputDenied, ValueError, OSError, RuntimeError):
            shutil.rmtree(job_dir, ignore_errors=True)
            with _JOBS_LOCK:
                _JOBS.pop(job_id, None)
            errors.append(filename)
    return jsonify(jobs=started_jobs, skipped=skipped + len(errors), total=len(started_jobs),
                   truncated=truncated, folder=folder.name)


def _valid_page_details(details):
    """Validate a job's ``page_details`` list and return it sorted by page number, or None.

    Tolerates additional per-page fields (e.g., Phase 3c ``lost_chars``,
    ``lost_ratio``, ``bates``) while strictly type-checking required core fields.
    """
    if not isinstance(details, list) or not details:
        return None
    valid_statuses = {"ok", "blank", "failed", "skipped"}
    seen = set()
    normalized = []
    for item in details:
        if not isinstance(item, dict):
            return None
        num = item.get("number")
        status = item.get("status")
        if (
            type(num) is not int or num < 1 or num in seen
            or not isinstance(status, str) or status not in valid_statuses
        ):
            return None
        if "chars" in item and (type(item["chars"]) is not int or item["chars"] < 0):
            return None
        if "low_text" in item and type(item["low_text"]) is not bool:
            return None
        if "needs_review" in item and type(item["needs_review"]) is not bool:
            return None
        if "reasons" in item and (
            not isinstance(item["reasons"], list)
            or not all(isinstance(r, str) for r in item["reasons"])
        ):
            return None
        seen.add(num)
        normalized.append(item)
    if seen != set(range(1, len(normalized) + 1)):
        return None
    normalized.sort(key=lambda d: d["number"])
    return normalized


def _validate_legacy_record(directory, state):
    """Version-aware validation for legacy records (5f9a3b9 and 1123545).

    Accepts digest-verified legacy records (including 5f9a3b9 blank pages whose
    saved ``chars`` counted the separator) while rejecting malformed types, bad
    statuses, invalid basenames, or a damaged ``page_map``.
    """
    from doc2md.engine.assemble import verify_page_map_stream

    if not isinstance(state, dict) or state.get("status") not in ("done", "partial"):
        return False, None
    if "input_name" in state and state["input_name"] is not None:
        if not _valid_input_basename(state["input_name"]):
            return False, None
    if "failed_pages" in state and state["failed_pages"] is not None:
        fp = state["failed_pages"]
        if not isinstance(fp, list) or not all(type(n) is int and n >= 1 for n in fp):
            return False, None
    details = None
    if state.get("page_details"):
        details = _valid_page_details(state.get("page_details"))
        if details is None:
            return False, None
    page_map = state.get("page_map")
    verified = None
    if page_map is not None:
        artifacts = state.get("artifacts")
        expected_digest = artifacts.get("output.md") if isinstance(artifacts, dict) else None
        if not isinstance(expected_digest, str) or not _SHA256_RE.match(expected_digest):
            return False, None
        expected_pages = [d["number"] for d in details if d["status"] != "skipped"] if details else None
        md_stream = _open_artifact(directory, "output.md")
        if md_stream is None:
            return False, None
        with md_stream:
            verified = verify_page_map_stream(
                md_stream,
                page_map,
                expected_digest=expected_digest,
                expected_pages=expected_pages,
            )
        if verified is None:
            return False, None
    return True, verified


def _validate_job_record(directory, state, *, verified=None, require_map_match=False, output_name="output.md"):
    """Validate a v2 committed job record against its whole-record checksum, accounting,
    range, mapped character counts, review flags, and tracked failure-notice pages.

    Applied identically before publish, on restore, and before every re-run. Never
    infers failure from Markdown text content alone. Tolerates extra per-page fields
    (such as Phase 3c's ``lost_chars``, ``lost_ratio``, ``bates``).
    """
    from doc2md.engine.assemble import verify_page_map_stream

    if not isinstance(state, dict) or state.get("status") not in ("done", "partial"):
        return False, None

    if state.get("record_version") != RECORD_VERSION:
        return False, None

    recorded_sha = state.get("record_sha256")
    if (
        not isinstance(recorded_sha, str)
        or not _SHA256_RE.match(recorded_sha)
        or recorded_sha != _compute_record_digest(state)
    ):
        return False, None

    artifacts = state.get("artifacts")
    if not isinstance(artifacts, dict):
        return False, None
    expected_digest = artifacts.get("output.md")
    if not isinstance(expected_digest, str) or not _SHA256_RE.match(expected_digest):
        return False, None
    for name, digest in artifacts.items():
        if name not in ("output.md", "volumes.zip") or not isinstance(digest, str) or not _SHA256_RE.match(digest):
            return False, None

    if "input_name" in state and state["input_name"] is not None:
        if not _valid_input_basename(state["input_name"]):
            return False, None

    if "source_sha256" in state and state["source_sha256"] is not None:
        if not isinstance(state["source_sha256"], str) or not _SHA256_RE.match(state["source_sha256"]):
            return False, None

    if "bates_state" in state and state["bates_state"] is not None:
        bs = state["bates_state"]
        if not isinstance(bs, dict):
            return False, None
        for k, v in bs.items():
            if (
                not isinstance(k, str) or not k.isdigit() or int(k) < 1
                or not isinstance(v, dict)
                or not (v.get("accepted") is None or isinstance(v.get("accepted"), str))
                or type(v.get("unresolved")) is not bool
                or not (v.get("reason") is None or isinstance(v.get("reason"), str))
            ):
                return False, None

    ci = state.get("cost_info") if isinstance(state.get("cost_info"), dict) else None
    has_page_meta = bool(
        state.get("page_details")
        or state.get("page_map") is not None
        or state.get("page_counts")
        or state.get("failed_pages")
        or state.get("failure_notice_pages")
        or isinstance(state.get("pages"), dict)
        or (ci is not None and ci.get("page_count"))
    )
    if not has_page_meta:
        return True, verified

    details = _valid_page_details(state.get("page_details"))
    if details is None:
        return False, None

    for d in details:
        if (
            type(d.get("chars")) is not int or d["chars"] < 0
            or type(d.get("low_text")) is not bool
            or type(d.get("needs_review")) is not bool
            or not isinstance(d.get("reasons"), list)
        ):
            return False, None

    # Status, failed_pages, failure_notice_pages, blank_pages, download_name, page_counts, cost_info.
    actual_failed = [d["number"] for d in details if d["status"] == "failed"]
    actual_blank = [d["number"] for d in details if d["status"] == "blank"]
    actual_counts = {"ok": 0, "blank": 0, "failed": 0, "skipped": 0}
    for d in details:
        actual_counts[d["status"]] += 1

    recorded_failed = state.get("failed_pages")
    if not isinstance(recorded_failed, list) or recorded_failed != actual_failed:
        return False, None
    recorded_notices = state.get("failure_notice_pages")
    if not isinstance(recorded_notices, list) or recorded_notices != actual_failed:
        return False, None
    expected_status = "partial" if actual_failed else "done"
    if state.get("status") != expected_status:
        return False, None

    filename = state.get("filename")
    download_name = state.get("download_name")
    if isinstance(filename, str) and isinstance(download_name, str):
        expected_stem = Path(filename).stem + (".partial" if actual_failed else "")
        if Path(download_name).stem != expected_stem:
            return False, None

    if ci is not None:
        if "failed_pages" in ci and ci["failed_pages"] != actual_failed:
            return False, None
        if "blank_pages" in ci and ci["blank_pages"] != actual_blank:
            return False, None
        if "page_count" in ci and ci["page_count"] != len(details):
            return False, None

    if state.get("page_counts") is not None:
        if not isinstance(state["page_counts"], dict) or state["page_counts"] != actual_counts:
            return False, None

    # Selected page_range vs skipped pages.
    pr = state.get("page_range")
    pages_spec = state.get("pages") if isinstance(state.get("pages"), dict) else {}
    spec_pr = pages_spec.get("page_range")
    if pr is not None and spec_pr is not None:
        if not (isinstance(pr, (list, tuple)) and isinstance(spec_pr, (list, tuple)) and list(pr) == list(spec_pr)):
            return False, None
    effective_range = pr if pr is not None else spec_pr
    if effective_range is not None:
        if (
            not isinstance(effective_range, (list, tuple))
            or len(effective_range) != 2
            or type(effective_range[0]) is not int
            or type(effective_range[1]) is not int
            or not (1 <= effective_range[0] <= effective_range[1])
        ):
            return False, None
        r_start, r_end = effective_range[0], effective_range[1]
        for d in details:
            in_range = r_start <= d["number"] <= r_end
            if in_range and d["status"] == "skipped":
                return False, None
            if not in_range and d["status"] != "skipped":
                return False, None
    else:
        if any(d["status"] == "skipped" for d in details):
            return False, None

    # Review flags, low_text, blank/skipped char invariants, screen_findings, needs_review_count.
    screen_by_page = {}
    sf = state.get("screen_findings")
    if isinstance(sf, dict):
        for w in sf.get("warnings") or ():
            if isinstance(w, dict) and type(w.get("page")) is int and isinstance(w.get("code"), str):
                screen_by_page.setdefault(w["page"], []).append(w["code"])

    ok_chars = sorted(d["chars"] for d in details if d["status"] == "ok" and d["chars"] > 0)
    median_chars = ok_chars[len(ok_chars) // 2] if ok_chars else 0
    for d in details:
        num, st_val, chars = d["number"], d["status"], d["chars"]
        expected_low = (
            st_val == "ok"
            and (
                chars < 15
                or (median_chars >= 120 and chars < min(40, int(median_chars * 0.15)))
            )
        )
        if d["low_text"] != expected_low:
            return False, None
        if st_val in ("skipped", "blank") and chars != 0:
            return False, None
        if st_val == "ok" and d.get("triage") == "blank" and chars == 0:
            return False, None
        if bool(d["reasons"]) != d["needs_review"]:
            return False, None
        if st_val == "failed":
            if not d["needs_review"] or "OCR or extraction failed" not in d["reasons"]:
                return False, None
        if st_val == "blank" and d.get("triage") not in (None, "", "blank", "empty"):
            if not d["needs_review"] or "Blank page (text expected)" not in d["reasons"]:
                return False, None
        if expected_low:
            if not d["needs_review"] or f"Low text ({chars} chars)" not in d["reasons"]:
                return False, None
        if bool(d.get("fallback")):
            if not d["needs_review"] or "Used fallback OCR" not in d["reasons"]:
                return False, None
        if num in screen_by_page:
            expected_codes = sorted(set(screen_by_page[num]))
            if not d["needs_review"] or d.get("screen_codes") != expected_codes:
                return False, None

    if state.get("needs_review_count") is not None:
        expected_needs = sum(1 for d in details if d["needs_review"])
        if type(state["needs_review_count"]) is not int or state["needs_review_count"] != expected_needs:
            return False, None

    # Validate page_map (required for v2 page-window jobs) and mapped character counts.
    page_map = state.get("page_map")
    if isinstance(state.get("pages"), dict) and page_map is None:
        return False, None
    if page_map is not None:
        expected_pages = [d["number"] for d in details if d["status"] != "skipped"]
        if verified is None or "page_stats" not in verified:
            md_stream = _open_artifact(directory, output_name)
            if md_stream is None:
                return False, None
            with md_stream:
                verified = verify_page_map_stream(
                    md_stream,
                    page_map,
                    expected_digest=expected_digest,
                    expected_pages=expected_pages,
                    collect_stats=True,
                )
        if verified is None:
            return False, None
        page_stats = verified["page_stats"]
        for d in details:
            if d["status"] == "skipped":
                continue
            pstat = page_stats.get(d["number"])
            if pstat is None or d["chars"] != pstat["chars"]:
                return False, None

    return True, verified


def _load_disk_job_record(job_dir):
    """Read and parse ``job.json`` safely (regular single-link file, no symlink)."""
    stream = _open_artifact(job_dir, "job.json")
    if stream is None:
        return None
    try:
        with stream:
            data = json.loads(
                stream.read().decode("utf-8"),
                parse_constant=_reject_nonfinite_constant,
            )
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


_DISK_RECORD_COMPARE_KEYS = _RECORD_DIGEST_FIELDS + ("record_sha256",)


def _check_rerun_eligibility(job_id, state, page_num=None, *, verify_disk=True):
    """Check whether single-page re-run is allowed for ``job_id`` (and optional ``page_num``).

    Returns ``(ok, status_code, reason, verified)``. Never parses Markdown text.
    """
    from doc2md.engine.assemble import validate_page_map, verify_page_map_stream

    if not RERUN_ENABLED:
        return False, 404, "Re-running a single page is not available in this version.", None
    if not state or state.get("record_invalid"):
        return (
            False,
            409,
            (state.get("read_only_reason") or state.get("error")
             if isinstance(state, dict) else None)
            or "This job's record could not be verified. Convert the file again.",
            None,
        )
    if state.get("status") not in {"done", "partial"}:
        return False, 409, "Only finished jobs can re-run a page.", None

    fmt = (state.get("output_format") or "markdown").strip().lower()
    if fmt != "markdown":
        return (
            False,
            409,
            f"Single-page re-run is only available for Markdown output, not {fmt.upper()}.",
            None,
        )

    artifacts = state.get("artifacts")
    is_split = bool(
        state.get("volumes")
        or (isinstance(state.get("pages"), dict) and state["pages"].get("split_pages"))
        or (isinstance(artifacts, dict) and "volumes.zip" in artifacts)
    )
    if is_split:
        return (
            False,
            409,
            "Single-page re-run is not available for split-volume jobs. Convert the file again to update a page.",
            None,
        )

    raw_input_name = state.get("input_name")
    if not _valid_input_basename(raw_input_name):
        return (
            False,
            409,
            "This job's record contains an invalid input name. Convert the file again.",
            None,
        )
    if not raw_input_name.lower().endswith(".pdf"):
        return (
            False,
            409,
            "Single-page re-run is only available for PDF files converted to Markdown.",
            None,
        )

    if state.get("legacy_record") or state.get("record_version") != RECORD_VERSION:
        return False, 409, LEGACY_RERUN_REASON, None

    details = _valid_page_details(state.get("page_details"))
    if details is None:
        return (
            False,
            409,
            "This job's page record is missing or damaged. Convert the file again to re-run pages.",
            None,
        )

    if page_num is not None:
        entry = next((d for d in details if d["number"] == page_num), None)
        if entry is None:
            return False, 404, "Page out of range", None
        if entry.get("status") == "skipped":
            return (
                False,
                409,
                f"Page {page_num} was skipped (outside the converted page range).",
                None,
            )

    page_map = state.get("page_map")
    if page_map is None:
        return (
            False,
            409,
            "This job has no page map. Convert the file again to re-run pages.",
            None,
        )

    expected_source_sha = state.get("source_sha256")
    if not isinstance(expected_source_sha, str) or not _SHA256_RE.match(expected_source_sha):
        return (
            False,
            409,
            "This job has no verified original PDF checksum. Convert the file again to re-run pages.",
            None,
        )

    job_dir = TEMP_DIR / job_id
    disk_record = None
    if verify_disk:
        disk_record = _load_disk_job_record(job_dir)
        if disk_record is None or any(
            disk_record.get(k) != state.get(k) for k in _DISK_RECORD_COMPARE_KEYS
        ):
            return (
                False,
                409,
                "This job's record was changed outside Doc-2-Markdown. Convert the file again.",
                None,
            )

    expected_digest = artifacts.get("output.md") if isinstance(artifacts, dict) else None
    if not isinstance(expected_digest, str):
        return (
            False,
            409,
            "This job's output digest is missing or changed. Convert the file again.",
            None,
        )

    expected_pages = [d["number"] for d in details if d["status"] != "skipped"]
    if validate_page_map(page_map, expected_digest=expected_digest, expected_pages=expected_pages) is None:
        return (
            False,
            409,
            "This job's page map is damaged or was changed outside Doc-2-Markdown. Convert the file again.",
            None,
        )

    preview_stream = _open_artifact(job_dir, REVIEW_SOURCE_NAME)
    if preview_stream is None:
        return (
            False,
            409,
            "The original PDF for this job is missing or was changed outside Doc-2-Markdown. Convert the file again.",
            None,
        )
    if not verify_disk:
        preview_stream.close()
        return True, 200, None, None

    with preview_stream:
        if _hash_stream(preview_stream) != expected_source_sha:
            return (
                False,
                409,
                "The original PDF for this job was changed outside Doc-2-Markdown. Convert the file again.",
                None,
            )

    md_stream = _open_artifact(job_dir, "output.md")
    if md_stream is None:
        return (
            False,
            409,
            "The saved output is missing or was changed outside Doc-2-Markdown. Convert the file again.",
            None,
        )
    with md_stream:
        verified = verify_page_map_stream(
            md_stream,
            page_map,
            expected_digest=expected_digest,
            expected_pages=expected_pages,
            extract_page=page_num,
            collect_stats=True,
        )
    if verified is None:
        return (
            False,
            409,
            "The saved output or page map was changed outside Doc-2-Markdown. Convert the file again.",
            None,
        )

    record_ok, _ = _validate_job_record(
        job_dir, disk_record, verified=verified, require_map_match=True
    )
    if not record_ok:
        return (
            False,
            409,
            "This job's page record is inconsistent or damaged. Convert the file again.",
            None,
        )
    return True, 200, None, verified


def _stream_unpaginated_verified(job_dir, expected, offset=0, limit=60_000):
    """Stream-verify ``output.md`` against ``expected`` and return one unpaginated chunk without marker parsing."""
    stream = _open_artifact(job_dir, "output.md")
    if stream is None:
        return None
    digest = hashlib.sha256()
    chunk_parts = []
    total_chars = 0
    with stream:
        for raw_line in stream:
            digest.update(raw_line)
            line = raw_line.decode("utf-8", errors="replace")
            line_len = len(line)
            end_pos = total_chars + line_len
            if end_pos > offset and total_chars < offset + limit:
                start_idx = max(0, offset - total_chars)
                end_idx = min(line_len, offset + limit - total_chars)
                chunk_parts.append(line[start_idx:end_idx])
            total_chars = end_pos
    if digest.hexdigest() != expected:
        return None
    text = "".join(chunk_parts)
    next_offset = offset + len(text) if offset + len(text) < total_chars else None
    return {
        "has_markers": False,
        "map_damaged": True,
        "found": True,
        "text": text,
        "offset": offset,
        "next_offset": next_offset,
        "total_chars": total_chars,
        "pages": [],
    }


def _expected_legacy_pages(state):
    """Expected ordered list of selected page numbers for a mapless legacy job, or None."""
    details = _valid_page_details(state.get("page_details"))
    if details is not None:
        return [d["number"] for d in details if d["status"] != "skipped"]
    pr = state.get("page_range")
    if pr is None and isinstance(state.get("pages"), dict):
        pr = state["pages"].get("page_range")
    if (
        isinstance(pr, (list, tuple))
        and len(pr) == 2
        and type(pr[0]) is int
        and type(pr[1]) is int
        and 1 <= pr[0] <= pr[1]
    ):
        return list(range(pr[0], pr[1] + 1))
    ci = state.get("cost_info") if isinstance(state.get("cost_info"), dict) else None
    count = ci.get("page_count") if ci is not None else None
    if type(count) is not int or count < 1:
        count = state.get("total")
    if type(count) is int and count >= 1:
        return list(range(1, count + 1))
    return None


def _stream_verified_markdown_page(job_id, state, page_num=None, offset=0, limit=60_000):
    """Stream-verify ``output.md`` without holding the whole document in memory.

    Uses the out-of-band ``page_map`` whenever present. If a stored ``page_map``
    fails verification, NEVER falls back to marker parsing (refuses page-by-page
    preview and offers unpaginated review with a warning when ``page_num`` is
    omitted). Legacy marker parsing is used ONLY for jobs that have no map.
    """
    from doc2md.engine.assemble import verify_page_map_stream

    artifacts = state.get("artifacts")
    expected = artifacts.get("output.md") if isinstance(artifacts, dict) else None
    if not isinstance(expected, str):
        return None
    job_dir = TEMP_DIR / job_id

    page_map = state.get("page_map")
    if page_map is not None:
        disk_record = _load_disk_job_record(job_dir)
        map_matches_disk = (
            disk_record is not None
            and disk_record.get("page_map") == page_map
            and (
                state.get("legacy_record")
                or disk_record.get("record_sha256") == state.get("record_sha256")
            )
        )
        verified = None
        if map_matches_disk:
            stream = _open_artifact(job_dir, "output.md")
            if stream is None:
                return None
            with stream:
                verified = verify_page_map_stream(
                    stream,
                    page_map,
                    expected_digest=expected,
                    extract_page=page_num,
                )
        if verified is not None:
            pages = [entry["page"] for entry in verified["entries"]]
            found = page_num is None or page_num in pages
            text = (
                verified["extracted"].decode("utf-8", errors="replace")
                if (page_num is not None and page_num in pages and verified["extracted"] is not None)
                else None
            )
            return {
                "has_markers": True,
                "found": found,
                "text": text,
                "pages": pages,
                "truncated": bool(verified["extracted_truncated"]),
            }
        # Stored page_map failed verification: never parse markers from untrusted text.
        if page_num is not None:
            return {"map_damaged": True}
        return _stream_unpaginated_verified(job_dir, expected, offset=offset, limit=limit)

    stream = _open_artifact(job_dir, "output.md")
    if stream is None:
        return None
    digest = hashlib.sha256()
    has_markers = False
    found_page = False
    page_parts = []
    page_chars = 0
    chunk_parts = []
    total_chars = 0
    seen_pages = []
    in_target = False
    with stream:
        for raw_line in stream:
            digest.update(raw_line)
            line = raw_line.decode("utf-8", errors="replace")
            match = PAGE_MARKER_RE.match(line.rstrip("\r\n"))
            if match:
                has_markers = True
                num = int(match.group(1))
                seen_pages.append(num)
                in_target = (page_num is not None and num == page_num)
                if in_target:
                    found_page = True
            if in_target and page_chars < 200_000:
                page_parts.append(line)
                page_chars += len(line)
            if not has_markers and page_num in (None, 1):
                line_len = len(line)
                end_pos = total_chars + line_len
                if end_pos > offset and total_chars < offset + limit:
                    start_idx = max(0, offset - total_chars)
                    end_idx = min(line_len, offset + limit - total_chars)
                    chunk_parts.append(line[start_idx:end_idx])
                total_chars = end_pos
    if digest.hexdigest() != expected:
        return None
    if has_markers:
        expected_pages = _expected_legacy_pages(state)
        if expected_pages is not None:
            ambiguous = (seen_pages != expected_pages)
        else:
            ambiguous = (
                not seen_pages
                or len(seen_pages) != len(set(seen_pages))
                or seen_pages != sorted(seen_pages)
                or seen_pages[0] < 1
            )
        if ambiguous:
            if page_num is not None:
                return {"map_damaged": True, "markers_ambiguous": True}
            unpaginated = _stream_unpaginated_verified(job_dir, expected, offset=offset, limit=limit)
            if unpaginated is None:
                return None
            unpaginated["markers_ambiguous"] = True
            return unpaginated
        text = "".join(page_parts) if found_page else None
        return {"has_markers": True, "found": found_page, "text": text,
                "pages": seen_pages, "truncated": page_chars >= 200_000}
    text = "".join(chunk_parts)
    next_offset = offset + len(text) if offset + len(text) < total_chars else None
    return {"has_markers": False, "found": page_num in (None, 1), "text": text,
            "offset": offset, "next_offset": next_offset, "total_chars": total_chars,
            "pages": []}


@app.get("/api/jobs/<job_id>/pages")
def job_pages(job_id):
    """Return page metadata (and optional single-page streamed Markdown) for side-by-side review."""
    if not _valid_job_id(job_id):
        return jsonify(error="Unknown job"), 404
    state = _get_job(job_id)
    if not state:
        return jsonify(error="Job is not ready for review"), 404
    page_param = request.args.get("page")
    try:
        offset = max(0, int(request.args.get("offset", "0")))
    except ValueError:
        offset = 0
    try:
        limit = max(1000, min(120_000, int(request.args.get("limit", "60000"))))
    except ValueError:
        limit = 60_000

    page_num = None
    if page_param is not None:
        if not page_param.isdigit():
            return jsonify(error="Invalid page number"), 400
        page_num = int(page_param)

    job_dir = TEMP_DIR / job_id

    # Invalid/mismatched record: refuse page-by-page preview (409), but offer the
    # digest-verified whole document unpaginated with a plain warning when output matches.
    if state.get("record_invalid"):
        if not state.get("verified_output_available"):
            return jsonify(
                error=state.get("error") or "This job's record could not be verified. Convert the file again."
            ), 409
        if page_num is not None:
            return jsonify(
                error="This job's record or page map could not be verified. "
                      "Page-by-page preview is unavailable; view the unpaginated document or convert the file again."
            ), 409
        artifacts = state.get("artifacts")
        expected = artifacts.get("output.md") if isinstance(artifacts, dict) else None
        streamed = _stream_unpaginated_verified(job_dir, expected, offset=offset, limit=limit) if isinstance(expected, str) else None
        if streamed is None:
            return jsonify(error="The saved output changed or is unavailable. Convert the file again."), 409
        warning_msg = (
            state.get("read_only_reason")
            or state.get("error")
            or "This job's record could not be verified. Showing the verified full document read-only; re-run is disabled."
        )
        return jsonify(
            job_id=job_id,
            filename=state.get("input_name") or state.get("filename"),
            download_name=state.get("download_name") or (Path(state["filename"]).stem + ".partial.md"),
            status=state["status"],
            accounting="",
            failed_pages=state.get("failed_pages") or [],
            warnings=state.get("warnings") or [],
            screen_findings=None,
            is_pdf=False,
            has_source_preview=False,
            rerun_available=False,
            rerun_unavailable_reason=warning_msg,
            read_only=True,
            record_invalid=True,
            page_map_damaged=True,
            preview_warning=warning_msg,
            total_pages=1,
            page_details=[],
            markdown=streamed["text"],
            offset=streamed.get("offset", 0),
            next_offset=streamed.get("next_offset"),
            total_chars=streamed.get("total_chars"),
        )

    if state["status"] not in {"done", "partial"}:
        return jsonify(error="Job is not ready for review"), 404

    streamed = _stream_verified_markdown_page(job_id, state, page_num=page_num, offset=offset, limit=limit)
    if streamed is None:
        return jsonify(error="The saved output changed or is unavailable. Convert the file again."), 409
    if streamed.get("map_damaged") and page_num is not None:
        if streamed.get("markers_ambiguous"):
            return jsonify(
                error="This older job has no page map and its page markers are ambiguous. "
                      "Page-by-page preview is unavailable; view the unpaginated document or convert the file again."
            ), 409
        return jsonify(
            error="This job's page map is damaged or was changed outside Doc-2-Markdown. "
                  "Page-by-page preview is unavailable; view the unpaginated document or convert the file again."
        ), 409

    details = list(state.get("page_details") or [])
    if not details and streamed["pages"]:
        details = [{"number": n, "status": "ok", "chars": 0, "low_text": False,
                    "needs_review": False, "reasons": []} for n in streamed["pages"]]
    is_pdf = (state.get("input_name") or "").lower().endswith(".pdf") or streamed["has_markers"]
    # Never advertise a page image unless source_sha256 is recorded and matches on disk.
    has_preview = _has_verified_source_preview(job_dir, state)

    if page_num is not None:
        detail = next((d for d in details if d.get("number") == page_num), None)
        if detail is not None and detail.get("status") == "skipped":
            rerun_ok, _, rerun_reason, _ = _check_rerun_eligibility(
                job_id, state, page_num=page_num, verify_disk=True
            )
            return jsonify(
                job_id=job_id,
                page=page_num,
                detail=detail,
                markdown="",
                skipped=True,
                offset=0,
                next_offset=None,
                total_chars=0,
                truncated=False,
                has_source_preview=has_preview,
                rerun_available=rerun_ok,
                rerun_unavailable_reason=rerun_reason,
            )
        if not streamed["found"] or streamed["text"] is None:
            return jsonify(error="Page not found"), 404
        if detail is None:
            detail = {"number": page_num, "status": "ok"}
        rerun_ok, _, rerun_reason, _ = _check_rerun_eligibility(
            job_id, state, page_num=page_num, verify_disk=True
        )
        return jsonify(
            job_id=job_id,
            page=page_num,
            detail=detail,
            markdown=streamed["text"],
            offset=streamed.get("offset", 0),
            next_offset=streamed.get("next_offset"),
            total_chars=streamed.get("total_chars", len(streamed["text"])),
            truncated=bool(streamed.get("truncated")),
            has_source_preview=has_preview,
            rerun_available=rerun_ok,
            rerun_unavailable_reason=rerun_reason,
        )

    rerun_ok, _, rerun_reason, _ = _check_rerun_eligibility(
        job_id, state, page_num=None, verify_disk=True
    )
    map_damaged = bool(streamed.get("map_damaged"))
    if streamed.get("markers_ambiguous"):
        preview_warning = (
            "This older job has no page map and its page markers are ambiguous. "
            "Showing the full document unpaginated; page-by-page preview and re-run are unavailable."
        )
    elif map_damaged:
        preview_warning = (
            "This job's page map could not be verified. Showing the full document unpaginated; "
            "page-by-page preview and re-run are unavailable."
        )
    elif state.get("legacy_record"):
        preview_warning = LEGACY_RERUN_REASON
    else:
        preview_warning = None
    return jsonify(
        job_id=job_id,
        filename=state.get("input_name") or state.get("filename"),
        download_name=state.get("download_name") or state.get("filename"),
        status=state["status"],
        accounting=state.get("accounting") or "",
        failed_pages=state.get("failed_pages") or [],
        warnings=state.get("warnings") or [],
        screen_findings=state.get("screen_findings"),
        is_pdf=is_pdf,
        has_source_preview=has_preview,
        rerun_available=rerun_ok,
        rerun_unavailable_reason=rerun_reason,
        read_only=bool(state.get("read_only") or map_damaged),
        legacy_record=bool(state.get("legacy_record")),
        page_map_damaged=map_damaged,
        preview_warning=preview_warning,
        total_pages=1 if map_damaged else (len(details) if details else (len(streamed["pages"]) if streamed["pages"] else 1)),
        page_details=[] if map_damaged else details,
        trust_summary=state.get("trust_summary"),
        markdown=None if streamed["has_markers"] else streamed["text"],
        offset=streamed.get("offset", 0),
        next_offset=streamed.get("next_offset"),
        total_chars=streamed.get("total_chars"),
    )


@app.get("/api/jobs/<job_id>/page/<int:page_num>/image")
def job_page_image(job_id, page_num):
    """Render one original PDF page locally as PNG without loading the whole PDF into Python RAM.

    Verifies the exact PDF bytes rendered against the persisted ``source_sha256``
    before rendering and refuses any mismatch with 409.
    """
    if not _valid_job_id(job_id) or page_num < 1:
        return jsonify(error="Unknown page"), 404
    state = _get_job(job_id)
    if not state:
        return jsonify(error="Job is not ready for review"), 404
    if state.get("record_invalid"):
        return jsonify(error=state.get("error") or "This job's page record is inconsistent or damaged. Convert the file again."), 409
    if state["status"] not in {"done", "partial"}:
        return jsonify(error="Job is not ready for review"), 404
    try:
        dpi = max(72, min(200, int(request.args.get("dpi", "120"))))
    except ValueError:
        dpi = 120
    job_dir = TEMP_DIR / job_id
    expected_source_sha = state.get("source_sha256")
    if not isinstance(expected_source_sha, str) or not _SHA256_RE.match(expected_source_sha):
        return jsonify(error="This job has no verified original PDF checksum. Convert the file again."), 409
    opened = _open_artifact(job_dir, REVIEW_SOURCE_NAME)
    if opened is None:
        return jsonify(error="Original page preview is not available for this job"), 404
    import pymupdf
    try:
        with tempfile.TemporaryDirectory(dir=ensure_data_dir(_downloads_dir()), prefix=".exp-") as stage_dir:
            verified_pdf = Path(stage_dir) / "source.pdf"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | fs.NOFOLLOW
            out_fd = fs.open(verified_pdf, flags, 0o600)
            digest = hashlib.sha256()
            with opened, os.fdopen(out_fd, "wb") as out:
                for block in iter(lambda: opened.read(1 << 20), b""):
                    digest.update(block)
                    out.write(block)
            if digest.hexdigest() != expected_source_sha:
                return jsonify(
                    error="The original PDF for this job was changed outside Doc-2-Markdown. Convert the file again."
                ), 409
            with pymupdf.open(str(verified_pdf)) as doc:
                if page_num > len(doc):
                    return jsonify(error="Page out of range"), 404
                page = doc[page_num - 1]
                w = page.rect.width * dpi / 72
                h = page.rect.height * dpi / 72
                if max(w, h) > 10_000 or w * h > 12_000_000:
                    dpi = max(72, int(dpi * min(10_000 / max(w, h, 1), (12_000_000 / max(w * h, 1)) ** 0.5)))
                pix = page.get_pixmap(dpi=dpi)
                png = pix.tobytes("png")
                if len(png) > 8 << 20:
                    return jsonify(error="Page image is too large to render"), 413
    except Exception:
        return jsonify(error="Unable to render page image"), 500
    response = send_file(io.BytesIO(png), mimetype="image/png", as_attachment=False)
    response.content_length = len(png)
    return response


def _backup_output_file(job_dir):
    """Copy verified ``output.md`` to a single-link ``output.prev.md`` (0600) for crash safety."""
    opened = _open_artifact(job_dir, "output.md")
    if opened is None:
        return
    fd, tmp_path = fs.mkstemp(dir=job_dir, prefix=".stage-")
    try:
        with opened, os.fdopen(fd, "wb") as out:
            shutil.copyfileobj(opened, out, 1 << 20)
        fs.chmod(tmp_path, 0o600, follow_symlinks=False)
        fs.replace(tmp_path, job_dir / "output.prev.md")
    except BaseException:
        Path(tmp_path).unlink(missing_ok=True)
        raise


# Single-page re-run uses out-of-band byte-offset page maps bound to the output
# file's SHA-256 digest and never parses [[PAGE_START]] markers from Markdown.
RERUN_ENABLED = True


class _SpliceMismatch(Exception):
    """Raised when on-disk output or page map fails verification during splice."""


@app.post("/api/jobs/<job_id>/page/<int:page_num>/rerun")
def rerun_job_page(job_id, page_num):
    """Re-run OCR/conversion on a single PDF page and splice its exact byte span atomically."""
    if not RERUN_ENABLED:
        return jsonify(error="Re-running a single page is not available in this version."), 404
    from dataclasses import replace as dataclass_replace
    from doc2md import CancelToken, ConvertOptions, convert as convert_document
    from doc2md.engine import Execution
    from doc2md.engine.assemble import page_marker_bytes, splice_page_stream
    from doc2md.engine.docling_engine import clear_converter_cache
    from doc2md.engine.slots import default_workers, shared_slots
    from doc2md.engine.trust import reconcile_rerun_bates
    from doc2md.errors import Cancelled
    from doc2md.results import trust_summary_for_pages

    if not _valid_job_id(job_id) or page_num < 1:
        return jsonify(error="Unknown page"), 404

    with _JOBS_LOCK:
        cur = _JOBS.get(job_id)
        if cur is None:
            return jsonify(error="Unknown job"), 404
        if cur["status"] not in {"done", "partial"}:
            return jsonify(error="Only finished jobs can re-run a page."), 409
        if job_id in _CANCELS:
            return jsonify(error="Job is currently active."), 409
        if job_id in _RERUN_ACTIVE:
            return jsonify(error="A page re-run is already running for this job."), 409
        ok, code, reason, _ = _check_rerun_eligibility(
            job_id, cur, page_num=page_num, verify_disk=False
        )
        if not ok:
            return jsonify(error=reason), code
        cancel_token = CancelToken()
        _RERUN_ACTIVE.add(job_id)
        _RERUN_CANCELS[job_id] = cancel_token
        state = dict(cur)

    try:
        job_dir = TEMP_DIR / job_id
        # Verify on-disk record, source PDF SHA-256, output.md digest, and every page span SHA-256 before doing work.
        ok, code, reason, verified = _check_rerun_eligibility(
            job_id, state, page_num=page_num, verify_disk=True
        )
        if not ok:
            return jsonify(error=reason), code

        expected_source_sha = state.get("source_sha256")
        input_basename = state.get("input_name")
        if not _valid_input_basename(input_basename):
            return jsonify(
                error="This job's record contains an invalid input name. Convert the file again."
            ), 409

        opened = _open_artifact(job_dir, REVIEW_SOURCE_NAME)
        if opened is None:
            return jsonify(
                error="The original PDF for this job is missing or was changed outside Doc-2-Markdown. Convert the file again."
            ), 409

        payload = request.get_json(silent=True) or {}
        pages_spec = state.get("pages") if isinstance(state.get("pages"), dict) else {}
        orig_force_ocr = bool(
            pages_spec.get("use_ocr")
            or state.get("preset") == "accurate"
        )
        keep_pleading_numbers = bool(pages_spec.get("keep_pleading_numbers", False))
        strip_repeated_headers_footers = bool(pages_spec.get("strip_repeated_headers_footers", False))
        bates_prefix = pages_spec.get("bates_prefix") if isinstance(pages_spec.get("bates_prefix"), str) else ""
        if bates_prefix:
            try:
                ConvertOptions(bates_prefix=bates_prefix)
            except ValueError:
                opened.close()
                return jsonify(
                    error="This job's record contains an invalid Bates prefix. Convert the file again."
                ), 409
        if "force_ocr" in payload and payload["force_ocr"] is not None:
            force_ocr = bool(payload["force_ocr"])
        elif payload.get("mode") == "ocr":
            force_ocr = True
        elif payload.get("mode") == "text":
            force_ocr = False
        else:
            force_ocr = orig_force_ocr

        old_details = _valid_page_details(state.get("page_details"))
        prev_entry = next(d for d in old_details if d["number"] == page_num)
        prev_status = prev_entry["status"]
        expected_pages = [d["number"] for d in old_details if d["status"] != "skipped"]
        expected_digest = state["artifacts"]["output.md"]

        old_marker = page_marker_bytes(page_num)
        old_extracted = verified.get("extracted") or b""
        old_body_bytes = old_extracted[len(old_marker):] if old_extracted.startswith(old_marker) else old_extracted
        old_has_text = bool(old_body_bytes.decode("utf-8", errors="replace").strip())

        limits = _limits()
        budget = min(limits.max_page_workers, default_workers())
        docling_cap = min(limits.max_page_workers, default_workers(docling=True))
        expected_text_blank_pages = set()
        new_warnings_breakdown = {"general": [], "pages": {}}
        stamp_candidates = []
        try:
            with tempfile.TemporaryDirectory(dir=job_dir, prefix=".rerun-") as stage_dir:
                stage_root = Path(stage_dir).resolve(strict=True)
                copy_path = stage_root / input_basename
                if copy_path.parent != stage_root:
                    opened.close()
                    return jsonify(
                        error="This job's record contains an invalid input name. Convert the file again."
                    ), 409
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | fs.NOFOLLOW
                copy_fd = fs.open(copy_path, flags, 0o600)
                copied_hash = hashlib.sha256()
                try:
                    with opened, os.fdopen(copy_fd, "wb") as out:
                        for block in iter(lambda: opened.read(1 << 20), b""):
                            copied_hash.update(block)
                            out.write(block)
                except BaseException:
                    opened.close()
                    raise
                if copied_hash.hexdigest() != expected_source_sha:
                    return jsonify(
                        error="The original PDF for this job was changed outside Doc-2-Markdown. Convert the file again."
                    ), 409
                if cancel_token.cancelled:
                    return jsonify(
                        error="Page re-run cancelled. Previous verified output was kept.",
                        cancelled=True,
                    ), 409
                result = convert_document(
                    copy_path,
                    ConvertOptions(
                        force_ocr=force_ocr,
                        page_range=(page_num, page_num),
                        keep_pleading_numbers=keep_pleading_numbers,
                        strip_repeated_headers_footers=strip_repeated_headers_footers,
                        bates_prefix=bates_prefix,
                    ),
                    cancel=cancel_token,
                    execution=Execution(
                        max_workers=1,
                        min_parallel_windows=1,
                        quiet_workers=True,
                        slots=shared_slots(budget, docling_count=docling_cap),
                    ),
                )
                try:
                    if cancel_token.cancelled:
                        return jsonify(
                            error="Page re-run cancelled. Previous verified output was kept.",
                            cancelled=True,
                        ), 409
                    page_report = next((p for p in result.pages if p.number == page_num), None)
                    if page_report is None:
                        return jsonify(error="Page out of range"), 404
                    if page_report.status == "failed":
                        return jsonify(
                            error=f"Re-run failed on page {page_num}. Previous verified output was kept.",
                            page_status="failed",
                        ), 422
                    body_obj = getattr(result, "body", None)
                    if body_obj is None or not hasattr(body_obj, "iter_pages"):
                        return jsonify(
                            error="Re-run did not produce structured page output. Previous verified output was kept."
                        ), 409
                    emitted = list(body_obj.iter_pages())
                    if len(emitted) != 1 or emitted[0][0] != page_num or not isinstance(emitted[0][1], str):
                        return jsonify(
                            error="Re-run did not return a single page body. Previous verified output was kept."
                        ), 409
                    new_body_text = emitted[0][1]
                    stamp_candidates = list(getattr(body_obj, "stamp_candidates", {}).get(page_num, ()))
                    new_has_text = bool(new_body_text.strip())
                    text_expected = (
                        page_num in _expected_text_blank_pages(copy_path, {page_num})
                        or getattr(page_report, "triage", None) not in (None, "", "blank", "empty")
                    )
                    if not new_has_text:
                        if prev_status == "ok" and old_has_text:
                            return jsonify(
                                error=(f"Re-run found no text on page {page_num}, which had text before. "
                                       "Previous verified output was kept."),
                                page_status=page_report.status,
                            ), 422
                        if text_expected or prev_status == "failed":
                            return jsonify(
                                error=(f"Re-run found no text on page {page_num}, where text was expected. "
                                       "Previous verified output was kept."),
                                page_status=page_report.status,
                            ), 422
                    new_warnings_breakdown = _extract_warnings_breakdown(result)
                    blank_after = {
                        d["number"] for d in old_details
                        if d["number"] != page_num and d["status"] == "blank"
                    }
                    if page_report.status == "blank":
                        blank_after.add(page_num)
                    expected_text_blank_pages = _expected_text_blank_pages(copy_path, blank_after)
                finally:
                    try:
                        result.release()
                    except Exception as cleanup_exc:
                        app.logger.warning(
                            "Unable to release single-page rerun checkpoint (job=%s, type=%s)",
                            job_id, type(cleanup_exc).__name__,
                        )
        except Cancelled:
            return jsonify(
                error="Page re-run cancelled. Previous verified output was kept.",
                cancelled=True,
            ), 409
        except Exception:
            app.logger.warning("Single-page rerun failed (job=%s, page=%d)", job_id, page_num)
            return jsonify(error="Could not re-run this page. Previous verified output was kept."), 500
        finally:
            try:
                if not opened.closed:
                    opened.close()
            except Exception:
                pass

        if cancel_token.cancelled:
            return jsonify(
                error="Page re-run cancelled. Previous verified output was kept.",
                cancelled=True,
            ), 409

        # Never strip lines on a single-page re-run (a single page cannot verify a multi-page
        # run and must never risk deleting body text). Keep all text and flag for review.
        if strip_repeated_headers_footers:
            kept_note = "Re-run page kept its repeated header/footer lines."
            page_report = dataclass_replace(
                page_report,
                reasons=list(dict.fromkeys([*page_report.reasons, kept_note])),
                needs_review=True,
            )

        # Bates on re-run: confirm only, never discover or change labels. Persist the originally
        # accepted label and unresolved state separately from the current display label so retries
        # and restarts never forget dropped or unconfirmed stamps.
        prev_bates_state = state.get("bates_state")
        if isinstance(prev_bates_state, dict):
            next_bates_state = {
                str(k): dict(v) for k, v in prev_bates_state.items()
                if isinstance(k, str) and isinstance(v, dict)
            }
        else:
            next_bates_state = _initial_bates_state(old_details)
        page_bates_entry = next_bates_state.get(str(page_num)) or {}
        accepted_bates = (
            page_bates_entry.get("accepted")
            if isinstance(page_bates_entry.get("accepted"), str)
            else None
        )
        was_unresolved = bool(page_bates_entry.get("unresolved", False))
        prev_unresolved_reason = (
            page_bates_entry.get("reason")
            if isinstance(page_bates_entry.get("reason"), str)
            else None
        )
        # A page that failed before and is now readable but unstamped, in a job whose other
        # pages carry Bates evidence (an accepted label or an unresolved stamp), must stay
        # visibly flagged rather than silently leave the queue. This only warns; it never
        # accepts a label.
        job_has_stamps = any(
            isinstance(v, dict) and (isinstance(v.get("accepted"), str) or v.get("unresolved") is True)
            for k, v in next_bates_state.items() if k != str(page_num)
        ) or any(
            d.get("bates") or "unconfirmed_bates" in (d.get("reason_codes") or ())
            for d in old_details if d["number"] != page_num
        )
        repaired_failed_page = (
            prev_status == "failed"
            and page_report.status not in ("failed", "blank", "skipped")
            and job_has_stamps
        )
        page_report, updated_bates_entry = reconcile_rerun_bates(
            page_report,
            accepted_bates=accepted_bates,
            was_unresolved=was_unresolved,
            prev_unresolved_reason=prev_unresolved_reason,
            stamp_candidates=stamp_candidates,
            repaired_failed_page=repaired_failed_page,
        )
        if updated_bates_entry["accepted"] is not None or updated_bates_entry["unresolved"]:
            next_bates_state[str(page_num)] = updated_bates_entry
        else:
            next_bates_state.pop(str(page_num), None)

        # Stream-verify output.md again while splicing only page_num's byte span into output.next.md.
        splice_info = {}

        def _write_spliced(out_stream):
            in_stream = _open_artifact(job_dir, "output.md")
            if in_stream is None:
                raise _SpliceMismatch()
            with in_stream:
                res = splice_page_stream(
                    in_stream,
                    out_stream,
                    state["page_map"],
                    expected_digest=expected_digest,
                    expected_pages=expected_pages,
                    page_num=page_num,
                    new_body_text=new_body_text,
                )
            if res is None:
                raise _SpliceMismatch()
            splice_info.update(res)

        try:
            new_digest = _stage_file(job_dir, "output.next.md", _write_spliced)
        except _SpliceMismatch:
            return jsonify(
                error="The saved output or page map was changed outside Doc-2-Markdown. Convert the file again."
            ), 409

        new_page_map = splice_info["page_map"]
        if new_digest != new_page_map["sha256"]:
            (job_dir / "output.next.md").unlink(missing_ok=True)
            return jsonify(error="Staged output verification failed. Previous verified output was kept."), 500

        by_num = {d["number"]: d for d in old_details}
        total_pages = len(old_details)
        reports = []
        for n in range(1, total_pages + 1):
            if n == page_num:
                reports.append(page_report)
            else:
                reports.append(_page_report_from_detail(by_num[n]))
        new_details = _build_page_details(
            reports,
            job_dir / "output.next.md",
            state.get("screen_findings"),
            expected_text_pages=expected_text_blank_pages,
            page_map=new_page_map,
        )
        new_trust_summary = trust_summary_for_pages(reports)
        # Preserve any extra per-page fields (e.g., Phase 3c lost_chars/lost_ratio/bates) on untouched pages.
        standard_detail_keys = {
            "number", "status", "chars", "low_text", "needs_review", "reasons",
            "triage", "engine", "fallback", "screen_codes",
        }
        for item in new_details:
            if item["number"] != page_num:
                prev = by_num[item["number"]]
                for k, v in prev.items():
                    if k not in standard_detail_keys and k not in item:
                        item[k] = v

        # Replace only the repaired page's warnings and rebuild missing-model fallback warnings
        # from the remaining fallback pages; preserve unrelated general and other-page warnings.
        prev_pw = state.get("page_warnings")
        if isinstance(prev_pw, dict) and isinstance(prev_pw.get("pages"), dict):
            general_warnings = [
                w for w in dict.fromkeys(w for w in (prev_pw.get("general") or ()) if isinstance(w, str))
                if not _MISSING_MODELS_WARNING_RE.match(w)
            ]
            pages_warnings = {
                str(k): [w for w in (v or ()) if isinstance(w, str)]
                for k, v in prev_pw["pages"].items()
                if v
            }
            if isinstance(prev_pw.get("missing_model_pages"), (list, tuple)):
                mm_pages = {int(n) for n in prev_pw["missing_model_pages"] if type(n) is int and n >= 1}
            else:
                mm_pages = set(_partition_warnings(state.get("warnings") or ())["missing_model_pages"])
        else:
            partitioned = _partition_warnings(state.get("warnings") or ())
            general_warnings = partitioned["general"]
            pages_warnings = partitioned["pages"]
            mm_pages = set(partitioned["missing_model_pages"])

        mm_pages.discard(page_num)
        if page_num in (new_warnings_breakdown.get("missing_model_pages") or ()) and getattr(page_report, "fallback", False):
            mm_pages.add(page_num)

        page_key = str(page_num)
        new_page_warns = list(new_warnings_breakdown.get("pages", {}).get(page_key) or ())
        for w in new_warnings_breakdown.get("general") or ():
            if w not in general_warnings and w not in new_page_warns:
                new_page_warns.append(w)
        if new_page_warns:
            pages_warnings[page_key] = new_page_warns
        else:
            pages_warnings.pop(page_key, None)
        next_page_warnings = {
            "general": general_warnings,
            "pages": pages_warnings,
            "missing_model_pages": sorted(mm_pages),
        }
        rebuilt_warnings = _rebuild_warnings(next_page_warnings, total_pages)

        failed = [d["number"] for d in new_details if d["status"] == "failed"]
        blank = [d["number"] for d in new_details if d["status"] == "blank"]
        counts = {"ok": 0, "blank": 0, "failed": 0, "skipped": 0}
        for d in new_details:
            if d["status"] in counts:
                counts[d["status"]] += 1
        accounting = (f"{len(new_details)} pages: ok {counts['ok']}, blank {counts['blank']}, "
                      f"failed {counts['failed']}, skipped {counts['skipped']}")
        if failed:
            accounting += f" (failed: {ranges(failed)})"
        base_stem = Path(state.get("filename") or "document.md").stem
        stem = base_stem + (".partial" if failed else "")
        artifacts = {"output.md": new_digest}
        cost_info = dict(state.get("cost_info") or {})
        cost_info.update(
            failed_pages=failed,
            blank_pages=blank,
            page_count=len(new_details),
            warnings=list(rebuilt_warnings),
        )
        next_state = dict(state)
        next_state.update(
            record_version=RECORD_VERSION,
            status="partial" if failed else "done",
            message="Review failed pages" if failed else "Complete.",
            failed_pages=list(failed),
            failure_notice_pages=list(failed),
            warnings=rebuilt_warnings,
            page_warnings=next_page_warnings,
            page_counts=counts,
            accounting=accounting,
            trust_summary=new_trust_summary,
            cost_info=cost_info,
            artifacts=artifacts,
            page_map=new_page_map,
            download_name=stem + ".md",
            page_details=new_details,
            needs_review_count=sum(1 for p in new_details if p.get("needs_review")),
            updated_at=time.time(),
        )
        if next_bates_state or isinstance(prev_bates_state, dict):
            next_state["bates_state"] = next_bates_state
        next_state.pop("recovery_pending", None)
        next_state["record_sha256"] = _compute_record_digest(next_state)
        if not _validate_job_record(
            job_dir, next_state, require_map_match=True, output_name="output.next.md"
        )[0]:
            (job_dir / "output.next.md").unlink(missing_ok=True)
            return jsonify(error="Updated job record failed verification. Previous verified output was kept."), 500

        try:
            _backup_output_file(job_dir)
        except OSError:
            (job_dir / "output.next.md").unlink(missing_ok=True)
            return jsonify(error="Could not back up previous output. Previous verified output was kept."), 500

        # Commit record and swap output.md atomically under _JOBS_LOCK.
        with _JOBS_LOCK:
            if cancel_token.cancelled:
                _cleanup_recovery_files_if_synced(job_dir)
                return jsonify(
                    error="Page re-run cancelled. Previous verified output was kept.",
                    cancelled=True,
                ), 409
            try:
                _save_job(next_state)
            except OSError:
                app.logger.warning("Unable to save job record during page rerun; preserving unsynced recovery files")
                if not _cleanup_recovery_files_if_synced(job_dir):
                    pending = dict(next_state)
                    pending.update(
                        status="error",
                        resumable=False,
                        recovery_pending=True,
                        verified_output_available=False,
                        has_source_preview=False,
                        error="Could not finish saving updated job record; recovery is pending and will retry on restart.",
                    )
                    _JOBS[job_id] = pending
                    return jsonify(
                        error="Could not finish saving updated job record; recovery is pending and will retry on restart.",
                        recovery_pending=True,
                        job=dict(pending),
                    ), 500
                return jsonify(error="Could not save updated job record. Previous verified output was kept."), 500
            try:
                fs.replace(job_dir / "output.next.md", job_dir / "output.md")
            except OSError:
                rolled_back = False
                try:
                    _save_job(state)
                    rolled_back = True
                except OSError:
                    app.logger.warning(
                        "Unable to roll back job record after output swap failure; preserving staged recovery files"
                    )
                if rolled_back:
                    _cleanup_recovery_files_if_synced(job_dir)
                    return jsonify(error="Could not replace output file. Previous verified output was kept."), 500
                # Rollback failed: job.json on disk still references next_state (output.next.md).
                # Keep the matching staged recovery file and mark recovery pending until startup retries.
                pending = dict(next_state)
                pending.update(
                    status="error",
                    resumable=False,
                    recovery_pending=True,
                    verified_output_available=False,
                    has_source_preview=False,
                    error="Could not replace output file; recovery is pending and will retry on restart.",
                )
                _JOBS[job_id] = pending
                return jsonify(
                    error="Could not replace output file; recovery is pending and will retry on restart.",
                    recovery_pending=True,
                    job=dict(pending),
                ), 500
            _JOBS[job_id] = next_state

        # Post-commit cleanup: best-effort, and only after confirming live output.md matches saved digest.
        _cleanup_recovery_files_if_synced(job_dir, names=("output.prev.md",))
        updated_detail = next(d for d in new_details if d["number"] == page_num)
        new_page_md = (old_marker + splice_info["new_body"]).decode("utf-8", errors="replace")
        return jsonify(job=_get_job(job_id), page=updated_detail, markdown=new_page_md, force_ocr=force_ocr)
    finally:
        clear_converter_cache()
        with _JOBS_LOCK:
            _RERUN_ACTIVE.discard(job_id)
            _RERUN_CANCELS.pop(job_id, None)


@app.post("/api/jobs/download-zip")
def download_batch_zip():
    """Stream multiple verified completed/partial job outputs into one ZIP archive."""
    from urllib.parse import quote
    payload = request.get_json(silent=True) or {}
    job_ids = payload.get("job_ids")
    if not isinstance(job_ids, list) or not job_ids or len(job_ids) > MAX_FOLDER_FILES:
        return jsonify(error="Select between 1 and 200 completed jobs"), 400
    snap_path = ensure_data_dir(_downloads_dir()) / f"snapshot-{secrets.token_hex(16)}"
    fd = fs.open(snap_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | fs.NOFOLLOW, 0o600)
    try:
        fs.unlink(snap_path)
        bundle_file = os.fdopen(fd, "w+b")
    except BaseException:
        fs.close(fd)
        raise
    used_names = {"missing.txt"}
    included = 0
    missing = []
    try:
        with zipfile.ZipFile(bundle_file, "w", zipfile.ZIP_DEFLATED) as zf:
            for job_id in job_ids:
                if not _valid_job_id(job_id):
                    missing.append((str(job_id), "invalid job id"))
                    continue
                state = _get_job(job_id)
                if not state or state["status"] not in {"done", "partial"}:
                    label = (state.get("input_name") or state.get("filename") or job_id) if state else job_id
                    missing.append((label, "job is not finished"))
                    continue
                label = state.get("input_name") or state.get("filename") or job_id
                artifacts = state.get("artifacts")
                expected = artifacts.get("output.md") if isinstance(artifacts, dict) else None
                if not isinstance(expected, str):
                    missing.append((label, "missing verification digest"))
                    continue
                stream = _open_artifact(TEMP_DIR / job_id, "output.md")
                if stream is None:
                    missing.append((label, "saved output is missing"))
                    continue
                copied = _snapshot(stream, expected)
                if copied is None:
                    missing.append((label, "saved output could not be verified"))
                    continue
                snap, _ = copied
                with snap:
                    stem = Path(state["filename"]).stem + (".partial" if state["status"] == "partial" else "")
                    raw_name = state.get("download_name") or (stem + ".md")
                    name = Path(raw_name).name
                    candidate = name
                    n = 2
                    while candidate.casefold() in used_names:
                        candidate = f"{Path(name).stem} ({n}){Path(name).suffix}"
                        n += 1
                    used_names.add(candidate.casefold())
                    with zf.open(candidate, "w") as member:
                        shutil.copyfileobj(snap, member, 1 << 20)
                    included += 1
            if included > 0 and missing:
                lines = [
                    "The following items were omitted because their outputs could not be verified:",
                    "",
                ]
                for label, reason in missing:
                    lines.append(f"- {label}: {reason}")
                zf.writestr("MISSING.txt", "\n".join(lines) + "\n")
        if included == 0:
            bundle_file.close()
            return jsonify(error="No verified completed jobs to download"), 404
        bundle_file.flush()
        size = bundle_file.tell()
        bundle_file.seek(0)
    except BaseException:
        bundle_file.close()
        raise
    response = _send_snapshot(bundle_file, size, "doc2md-converted.zip", "application/zip")
    if missing:
        response.headers["X-Doc2Md-Missing-Count"] = str(len(missing))
        summary = ", ".join(label for label, _ in missing[:10])
        if len(missing) > 10:
            summary += f" (+{len(missing) - 10} more)"
        response.headers["X-Doc2Md-Missing-Files"] = quote(summary, safe=" ,.-_()")
    return response


def _resolve_reveal_target(job_id=None, part=None, path=None):
    """Resolve a safe file manager target: only verified doc2md outputs or allowlisted paths."""
    if job_id is not None:
        if not _valid_job_id(job_id):
            raise InputDenied()
        state = _get_job(job_id)
        if not state or state["status"] not in {"done", "partial"}:
            raise InputDenied()
        artifact = "volumes.zip" if part == "volumes" else "output.md"
        artifacts = state.get("artifacts")
        expected = artifacts.get(artifact) if isinstance(artifacts, dict) else None
        if not isinstance(expected, str):
            raise InputDenied()
        directory = TEMP_DIR / job_id
        stream = _open_artifact(directory, artifact)
        if stream is None:
            raise InputDenied()
        with stream:
            if _hash_stream(stream) != expected:
                raise InputDenied()
        return (directory / artifact).resolve()
    if path is not None:
        if not isinstance(path, str) or not path.strip() or "\0" in path:
            raise InputDenied()
        roots = _allowed_roots(load_config())
        if not roots:
            raise InputDenied()
        raw = Path(path if fs.WINDOWS else path.strip()).expanduser()
        if not raw.is_absolute() or _outside_windows_roots(raw, roots) or fs.linked(raw):
            raise InputDenied()
        try:
            resolved = fs.validate(raw).resolve(strict=True)
        except (OSError, RuntimeError):
            raise InputDenied() from None
        root = next((r for r in roots if resolved == r or resolved.is_relative_to(r)), None)
        if root is None:
            raise InputDenied()
        flags = os.O_RDONLY | fs.NOFOLLOW
        parent = fs.open(root, flags | fs.DIRECTORY)
        try:
            parts = resolved.relative_to(root).parts
            for part_name in parts[:-1]:
                child = fs.open(part_name, flags | fs.DIRECTORY, dir_fd=parent)
                fs.close(parent)
                parent = child
            if parts:
                if fs.WINDOWS and resolved.is_dir():
                    flags |= fs.DIRECTORY
                fd = fs.open(parts[-1], flags | fs.NONBLOCK, dir_fd=parent)
                try:
                    info = fs.fstat(fd)
                    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                        raise InputDenied()
                finally:
                    fs.close(fd)
        except OSError:
            raise InputDenied() from None
        finally:
            fs.close(parent)
        return resolved
    raise InputDenied()


def _open_in_finder(target):
    subprocess.Popen(["open", "-R", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _show_in_explorer(target):
    if "," not in str(target):
        explorer = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "explorer.exe"
        subprocess.Popen([str(explorer), "/select,", str(target)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    # Explorer splits unquoted commas even in a single argv element. Pass
    # the folder and selected item directly to the shell API, with no parser.
    import pythoncom
    from win32com.shell import shell

    def _select_sta():
        pythoncom.CoInitialize()
        try:
            item, _ = shell.SHILCreateFromPath(str(target), 0)
            shell.SHOpenFolderAndSelectItems(item[:-1], (item[-1:],), 0)
        finally:
            pythoncom.CoUninitialize()

    try:
        _select_sta()
    except pythoncom.com_error as error:
        # RPC_E_CHANGED_MODE (-2147417850): current worker thread already uses MTA
        # (possible when hosted alongside WebView2/pythonnet). Run on a fresh STA thread.
        if error.args and error.args[0] == -2147417850:
            err = []

            def _worker():
                try:
                    _select_sta()
                except Exception as exc:
                    err.append(exc)

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            t.join(timeout=15)
            if t.is_alive():
                raise OSError("Timed out selecting item in Explorer") from error
            if err:
                raise OSError("Unable to select this item") from err[0]
            return
        raise OSError("Unable to select this item") from error


@app.post("/api/reveal")
def reveal_in_finder():
    """Show a verified conversion output or allowlisted path in Finder or Explorer."""
    if sys.platform not in ("darwin", "win32"):
        return jsonify(error="Showing files is available on macOS and Windows"), 400
    payload = request.get_json(silent=True) or {}
    try:
        target = _resolve_reveal_target(
            job_id=payload.get("job_id"),
            part=payload.get("part"),
            path=payload.get("path"),
        )
    except InputDenied:
        return jsonify(error="Only verified conversion outputs or allowed folders can be shown"), 403
    try:
        if sys.platform == "win32":
            _show_in_explorer(target)
        else:
            _open_in_finder(target)
    except OSError:
        return jsonify(error="Unable to show the file"), 500
    return jsonify(status="ok")


@app.post("/api/local-ai/test")
def test_local_ai():
    """Test connectivity to the loopback-only local AI server (Ollama / LM Studio)."""
    import requests
    from doc2md.providers import verify_local_model
    payload = request.get_json(silent=True) or {}
    raw_url = str(payload.get("local_base_url") or load_config().get("local_base_url") or "").strip()
    model = str(payload.get("local_model") or "").strip()
    try:
        base = local_url(raw_url)
    except (ValueError, OSError):
        return jsonify(ok=False, error="Enter a loopback HTTP address such as http://127.0.0.1:11434/v1"), 400
    if model and cloud_model(model):
        return jsonify(ok=False, error="Cloud-tagged models are disabled. Enter an installed local model ID."), 400
    models_found = []
    try:
        with requests.Session() as session:
            session.trust_env = False
            resp = session.get(base + "/models", timeout=(3, 5), allow_redirects=False)
            if 200 <= resp.status_code < 300:
                data = resp.json()
                if isinstance(data, dict) and isinstance(data.get("data"), list):
                    models_found = [str(m.get("id")) for m in data["data"]
                                    if isinstance(m, dict) and m.get("id") and not cloud_model(str(m.get("id")))]
            else:
                return jsonify(ok=False, error=f"Local server replied with HTTP {resp.status_code}. Check that Ollama or LM Studio is running.")
    except requests.RequestException:
        return jsonify(ok=False, error="Could not connect to the local server. Make sure Ollama or LM Studio is running on this computer.")
    except ValueError:
        return jsonify(ok=False, error="The local server did not return a valid model list.")
    if model:
        try:
            verify_local_model(base, model)
        except (ProviderError, ValueError, OSError) as exc:
            return jsonify(ok=False, error=str(exc), models=models_found)
        if models_found and model not in models_found:
            return jsonify(ok=False, models=models_found,
                           error=f"Connected, but model '{model}' was not found on this server.")
        return jsonify(ok=True, models=models_found,
                       message=f"Connected locally. Model '{model}' is ready on this computer.")
    if models_found:
        return jsonify(ok=True, models=models_found,
                       message=f"Connected locally. Found {len(models_found)} installed model(s).")
    return jsonify(ok=True, models=[], message="Connected locally. Enter an installed model ID to use it.")


@app.get("/api/ocr-models")
def ocr_models_status():
    """Report local OCR engine status and Phase 3b Docling models status when available."""
    deps = check_dependencies()
    tesseract_ok = not any("tesseract" in str(item).lower() for item in deps)
    with _OCR_DOWNLOAD_LOCK:
        dl = dict(_OCR_DOWNLOAD)
    if fs.WINDOWS and not tesseract_ok:
        return jsonify(available=_has_ocr_models(), ready=False, engine="tesseract", tesseract_installed=False,
                       download=dl, message="Install Tesseract OCR with English language data and add it to PATH.")
    if not _has_ocr_models():
        return jsonify(
            available=False,
            ready=tesseract_ok,
            engine="tesseract",
            tesseract_installed=tesseract_ok,
            download=dl,
            message=("Local Tesseract OCR is ready." if tesseract_ok
                     else "Tesseract is not installed. Install it with 'brew install tesseract' for scanned PDFs."),
        )
    from doc2md import models as ocr_models
    try:
        info = ocr_models.models_status()
    except Exception:
        return jsonify(available=True, ready=False, engine="docling", tesseract_installed=tesseract_ok,
                       download=dl, error="Unable to check OCR model files.")
    return jsonify(
        available=True,
        ready=bool(info.get("ready")),
        engine="docling",
        tesseract_installed=tesseract_ok,
        bytes=info.get("bytes", 0),
        expected_bytes=info.get("expected_bytes", 0),
        revision=info.get("revision"),
        models=info.get("models", {}),
        download=dl,
    )


@app.post("/api/ocr-models/download")
def ocr_models_download():
    """Download public OCR model weights when Phase 3b is installed (explicit user confirmation required)."""
    if not _has_ocr_models():
        return jsonify(error="OCR model downloads become available once Docling (Phase 3b) is installed."), 400
    payload = request.get_json(silent=True) or {}
    if payload.get("confirm_network") is not True:
        return jsonify(error="Confirm that you want to download public OCR model weights from the internet."), 400
    with _OCR_DOWNLOAD_LOCK:
        if _OCR_DOWNLOAD["running"]:
            return jsonify(status="running", message=_OCR_DOWNLOAD["message"]), 202
        _OCR_DOWNLOAD.update(running=True, status="running", message="Starting model download…", error=None)

    def worker():
        from doc2md import models as ocr_models

        def on_progress(msg):
            with _OCR_DOWNLOAD_LOCK:
                _OCR_DOWNLOAD["message"] = str(msg)
        try:
            ocr_models.download_models(progress=on_progress)
            with _OCR_DOWNLOAD_LOCK:
                _OCR_DOWNLOAD.update(running=False, status="done", message="OCR models downloaded and verified.", error=None)
        except Exception:
            with _OCR_DOWNLOAD_LOCK:
                _OCR_DOWNLOAD.update(running=False, status="error",
                                     message="Model download failed. Check your internet connection and try again.",
                                     error="Model download failed.")

    threading.Thread(target=worker, daemon=True).start()
    return jsonify(status="running", message="Downloading public OCR model weights…"), 202


def _default_workers():
    from doc2md.engine.slots import default_workers
    return default_workers()


@app.route('/api/convert/status/<job_id>', methods=['GET'])
def convert_status(job_id):
    """Poll endpoint for live job progress. Returns the current job state."""
    state = _get_job(job_id)
    if state is None:
        return jsonify({"error": "Unknown job"}), 404
    # The record commits before checkpoint cleanup. Do not tell a polling
    # client it can re-run a page while the worker still owns the job.
    if state.get("status") in {"done", "partial"} and job_id in _CANCELS:
        state.update(status="running", message="Finishing conversion...")
    return jsonify(_sanitize_json_value(state))


@app.route('/api/estimate', methods=['POST'])
def estimate():
    """Estimate per-model conversion cost for an uploaded file.

    Reads the file's text once via PyMuPDF (or pdftotext fallback), counts
    tokens, then multiplies by each model's input/output rate. Output is
    estimated at 1.2x input (AI enhancement typically expands slightly).
    Returns {token_count, page_count, estimates: {model_id: {input_cost,
    output_cost, total_cost}}}.
    """
    if 'file' not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({"error": "Empty filename"}), 400

    filename = secure_filename(file.filename)
    suffix = Path(filename).suffix.lower()

    # Write through the exclusive handle, then close it before extraction.
    fd, tmp_path = fs.mkstemp(dir=TEMP_DIR, prefix=".estimate-", suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as tmp:
            file.save(tmp)
        text = ""
        estimated_chars = 0
        page_count = 0
        if suffix == '.pdf':
            try:
                import pymupdf as fitz
                doc = fitz.open(tmp_path)
                page_count = len(doc)
                # Cap at first 50 pages for estimation; large books would
                # otherwise burn seconds extracting text we'll just count.
                for i, page in enumerate(doc):
                    if i >= 50:
                        # Extrapolate from sampled pages
                        avg = len(text) / max(1, i)
                        estimated_chars = int(avg * page_count)
                        break
                    text += page.get_text()
                doc.close()
            except Exception as e:
                app.logger.warning("Estimate failed for PDF")
        else:
            try:
                with open(tmp_path, 'r', encoding='utf-8', errors='ignore') as f:
                    text = f.read(1_000_000)
            except Exception:
                text = ""

        # Rough token count: chars / 4 (avoids loading tiktoken just for est)
        token_count = max(1, (estimated_chars or len(text)) // 4)
        # Output usually a bit longer than input after AI enhancement
        output_tokens = int(token_count * 1.2)

        # Build estimates. If all_providers=true is set OR no specific
        # provider was requested, sum costs across every provider the user
        # has a key for, keyed by "<provider>::<model_id>" so the frontend
        # can map directly to its merged dropdown.
        config = load_config()
        all_providers = request.form.get('all_providers', '').lower() == 'true'
        provider_req = request.form.get('provider')

        def cost_for(meta):
            in_rate = float(meta.get('input', 0) or 0)
            out_rate = float(meta.get('output', 0) or 0)
            input_cost = (token_count / 1_000_000) * in_rate
            output_cost = (output_tokens / 1_000_000) * out_rate
            return {
                'input_cost': round(input_cost, 4),
                'output_cost': round(output_cost, 4),
                'total_cost': round(input_cost + output_cost, 4),
            }

        estimates = {}
        if all_providers:
            keys = config.get("api_keys", {}) or {}
            for prov in PROVIDERS:
                if not _available(prov) or (prov != "local" and not keys.get(prov, "").strip()):
                    continue
                for mid, meta in _models_for_provider(prov, config).items():
                    estimates[f"{prov}::{mid}"] = cost_for(meta)
            response_provider = 'merged'
        else:
            provider = provider_req or config['active_provider']
            for mid, meta in _models_for_provider(provider, config).items():
                estimates[mid] = cost_for(meta)
            response_provider = provider

        return jsonify({
            'token_count': token_count,
            'output_tokens_est': output_tokens,
            'page_count': page_count,
            'provider': response_provider,
            'estimates': estimates,
        })
    finally:
        try:
            fs.unlink(tmp_path)
        except OSError:
            pass


@app.get("/api/jobs")
def list_jobs():
    with _JOBS_LOCK:
        jobs = [_sanitize_json_value(dict(job)) for job in _JOBS.values()]
    return jsonify(sorted(
        jobs,
        key=lambda job: job["updated_at"]
        if isinstance(job.get("updated_at"), (int, float))
        and not isinstance(job.get("updated_at"), bool)
        and math.isfinite(job["updated_at"])
        else 0,
    ))


def _delete_job(job_id):
    # Caller holds _JOBS_LOCK so a live conversion cannot be removed.
    directory = TEMP_DIR / job_id
    if fs.linked(directory) or not directory.is_dir():
        return False
    shutil.rmtree(directory)
    _JOBS.pop(job_id, None)
    return True


@app.delete("/api/jobs")
def delete_finished_jobs():
    with _JOBS_LOCK:
        deleted = [job_id for job_id, state in list(_JOBS.items())
                   if state["status"] not in ACTIVE and job_id not in _RERUN_ACTIVE and _delete_job(job_id)]
    return jsonify(deleted=deleted)


@app.delete("/api/jobs/<job_id>")
def delete_job(job_id):
    with _JOBS_LOCK:
        if job_id not in _JOBS:
            return jsonify(error="Unknown job"), 404
        if _JOBS[job_id]["status"] in ACTIVE or job_id in _RERUN_ACTIVE:
            return jsonify(error="Job is active"), 409
        if not _delete_job(job_id):
            return jsonify(error="Unknown job"), 404
    return jsonify(status="deleted", job_id=job_id)


_OPENROUTER_CACHE = {"models": None, "fetched_at": 0}


def _fetch_openrouter_models():
    """Pull the live OpenRouter catalog so users only ever see real model
    IDs. Cached for the lifetime of the process plus 1 hour to avoid
    hammering the endpoint. Returns {} on any failure so the static
    fallback is used."""
    if not cloud_allowed():
        return {}
    if (_OPENROUTER_CACHE["models"] is not None
            and time.time() - _OPENROUTER_CACHE["fetched_at"] < 3600):
        return _OPENROUTER_CACHE["models"]
    try:
        payload = provider_json("openrouter", "https://openrouter.ai/api/v1/models",
                                method="GET", attempts=2, deadline=time.monotonic() + 8)
        out = {}
        for entry in payload.get("data", []):
            mid = entry.get("id")
            if not mid:
                continue
            pricing = entry.get("pricing", {}) or {}
            arch = entry.get("architecture", {}) or {}
            modalities = set(arch.get("input_modalities") or [])
            try:
                input_cost = float(pricing.get("prompt", 0)) * 1_000_000
                output_cost = float(pricing.get("completion", 0)) * 1_000_000
            except (TypeError, ValueError):
                input_cost = output_cost = 0.0
            out[mid] = {
                "name": entry.get("name") or mid,
                "input": round(input_cost, 4),
                "output": round(output_cost, 4),
                "vision": "image" in modalities,
            }
        _OPENROUTER_CACHE["models"] = out
        _OPENROUTER_CACHE["fetched_at"] = time.time()
        app.logger.info("Fetched %d OpenRouter models", len(out))
        return out
    except (ProviderError, TypeError, ValueError):
        app.logger.warning("Catalog unavailable")
        return {}


def _models_for_provider(provider, config):
    if not _available(provider):
        return {}
    if provider == "openrouter":
        return _fetch_openrouter_models() or provider_models(provider, config)
    return provider_models(provider, config)


@app.get("/api/models")
def get_models():
    config = load_config()
    vision = request.args.get("vision_only") == "true"
    merged = request.args.get("all_providers") == "true"
    active = config["active_provider"]
    requested = request.args.get("provider", active)
    if not merged and not _available(requested):
        return jsonify(error="Provider unavailable"), 400
    models = {}
    providers = []
    for provider in PROVIDERS if merged else [requested]:
        if not _available(provider) or (merged and provider != "local" and
                                        not config["api_keys"].get(provider, "").strip()):
            continue
        providers.append(provider)
        for model, meta in _models_for_provider(provider, config).items():
            if vision and not meta.get("vision"):
                continue
            key = f"{provider}::{model}" if merged else model
            models[key] = dict(meta, provider=provider)
    return jsonify(models=models, providers=providers, provider=requested,
                   active_provider=active, default=config["default_model"],
                   all_providers=merged, model_count=len(models))


@app.route('/api/logs', methods=['GET'])
def get_logs():
    """Return the tail of the server log file as plain text.

    Query params:
      lines: number of trailing lines to return (default 200, max 5000)
    """
    try:
        n = int(request.args.get('lines', '200'))
    except ValueError:
        n = 200
    n = max(1, min(n, 5000))
    if not LOG_FILE.exists():
        return ("(log file does not exist yet — no errors logged)\n",
                200, {"Content-Type": "text/plain; charset=utf-8"})
    with open(LOG_FILE, encoding='utf-8', errors='replace') as f:
        tail = f.readlines()[-n:]
    return ("".join(tail), 200, {"Content-Type": "text/plain; charset=utf-8"})


# Downloads are served from a private snapshot, never from the job's file itself:
# the artifact is copied into <data>/download-snapshots and hashed while it is copied, and the
# snapshot is served (with its length) only if that digest is the one the job
# record lists (review downloads, which have no digest, are snapshotted too). A job file truncated or rewritten during the download can then
# never reach the browser as a short or mixed "200". The snapshot is unlinked as
# soon as it is open (the open file keeps its bytes until the response closes);
# anything a killed server left is removed at startup.
def _downloads_dir():
    return TEMP_DIR.parent / "download-snapshots"


def _sweep_download_snapshots():
    folder = _downloads_dir()
    try:
        names = fs.listdir(folder)
    except OSError:
        return
    for name in names:
        path = folder / name
        if re.fullmatch(r"snapshot-[0-9a-f]{32}", name):
            try:
                if stat.S_ISREG(os.lstat(path).st_mode):
                    fs.unlink(path)
            except OSError:
                pass
        elif name.startswith(".exp-"):
            try:
                if not fs.linked(path) and path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                pass


def _snapshot(stream, expected=None):
    """Copy the open artifact ``stream`` into a private snapshot, hashing as it goes.

    Returns ``(open snapshot, size)`` (already unlinked; it is gone once
    closed), or None if ``expected`` is given and the copied bytes do not have
    that digest.
    """
    path = ensure_data_dir(_downloads_dir()) / f"snapshot-{secrets.token_hex(16)}"
    fd = fs.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | fs.NOFOLLOW, 0o600)
    try:
        fs.unlink(path)
        snapshot = os.fdopen(fd, "w+b")
    except BaseException:
        fs.close(fd)
        raise
    digest, size = hashlib.sha256(), 0
    with stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
            snapshot.write(block)
            size += len(block)
    if expected is not None and digest.hexdigest() != expected:
        snapshot.close()
        return None
    snapshot.flush()
    snapshot.seek(0)
    return snapshot, size


def _send_snapshot(snapshot, size, name, mimetype):
    response = send_file(snapshot, download_name=name, as_attachment=True, mimetype=mimetype)
    response.content_length = size
    return response


@app.route('/api/download', methods=['GET'])
def download():
    job_id = request.args.get("job_id")
    state = _get_job(job_id)
    if state and state.get("unverified") and request.args.get("review") == "1":
        # Output whose job was never recorded as finished: for review only, always .partial.
        stream = _open_artifact(TEMP_DIR / job_id, "output.md")
        if stream is None:
            return jsonify(error="Unknown output"), 404
        return _send_snapshot(*_snapshot(stream), Path(state["filename"]).stem + ".partial.md", "text/markdown")
    if state and state.get("record_invalid") and state.get("verified_output_available"):
        # Invalid/mismatched record whose output.md digest still matches: offer digest-verified
        # whole document for review/download, always named .partial.md and read-only.
        if request.args.get("part") == "volumes":
            return jsonify(error="Unknown output"), 404
        artifacts = state.get("artifacts")
        expected = artifacts.get("output.md") if isinstance(artifacts, dict) else None
        if not isinstance(expected, str) or not _SHA256_RE.match(expected):
            return jsonify(error="Unknown output"), 404
        stream = _open_artifact(TEMP_DIR / job_id, "output.md")
        if stream is None:
            return jsonify(error="Unknown output"), 404
        copied = _snapshot(stream, expected)
        if copied is None:
            return jsonify(error="The saved output changed. Convert the file again."), 409
        resp = _send_snapshot(*copied, Path(state["filename"]).stem + ".partial.md", "text/markdown")
        resp.headers["X-Doc2Md-Read-Only"] = "1"
        return resp
    if not state or state["status"] not in {"done", "partial"}:
        return jsonify(error="Unknown output"), 404
    directory = TEMP_DIR / job_id
    volumes = request.args.get("part") == "volumes"
    artifact = "volumes.zip" if volumes else "output.md"
    # Served only as the exact bytes the terminal job record lists for this artifact.
    # A record without that digest (legacy, damaged, or an archive it does not list)
    # proves nothing: withheld here (unverified Markdown has the review-only route above).
    artifacts = state.get("artifacts")
    expected = artifacts.get(artifact) if isinstance(artifacts, dict) else None
    if not isinstance(expected, str):
        return jsonify(error="Unknown output"), 404
    stream = _open_artifact(directory, artifact)
    if stream is None:
        return jsonify(error="Unknown output"), 404
    copied = _snapshot(stream, expected)
    if copied is None:
        return jsonify(error="The saved output changed. Convert the file again."), 409
    stem = Path(state["filename"]).stem + (".partial" if state["status"] == "partial" else "")
    fmt = (request.args.get("format") or "").strip().lower()
    if not volumes and fmt and fmt != "markdown":
        if fmt not in OUTPUT_FORMATS:
            copied[0].close()
            return jsonify(error="Unsupported format"), 400
        from doc2md.export import ExportManager
        snap, _ = copied
        with snap:
            md_text = snap.read().decode("utf-8", errors="replace")
        ext, mime = OUTPUT_FORMATS[fmt]
        export_fn = {"txt": ExportManager.to_txt, "docx": ExportManager.to_docx}[fmt]
        try:
            with tempfile.TemporaryDirectory(dir=_downloads_dir(), prefix=".exp-") as exp_dir:
                out_path = Path(exp_dir) / ("export" + ext)
                export_fn(md_text, str(out_path))
                with open(out_path, "rb") as rendered:
                    exported = _snapshot(rendered)
        except Exception:
            return jsonify(error=f"Unable to export as {fmt.upper()}"), 500
        return _send_snapshot(*exported, stem + ext, mime)
    name = (state.get("volumes_name") or stem + ".volumes.zip") if volumes else (
        state.get("download_name") or stem + ".md")
    return _send_snapshot(*copied, name, "application/zip" if volumes else "text/markdown")


# Restore last: restore_jobs needs every helper above (for example _job_input),
# so it must never run halfway through the module.
if _SERVER:
    _sweep_download_snapshots()
    restore_jobs()


if __name__ == '__main__':
    port = int(os.environ.get("DOC2MD_PORT", "5005"))
    print(f"Starting Doc-2-Markdown Web Server on http://127.0.0.1:{port}")
    app.run(debug=False, use_reloader=False, port=port, host="127.0.0.1")
