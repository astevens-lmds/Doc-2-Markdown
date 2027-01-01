import os as _os
# Local-only: ONNX Runtime (pulled in by PyMuPDF layout and ChromaDB) enables
# Microsoft 1DS telemetry by default on macOS. It must be off before any import
# that can load onnxruntime. Set unconditionally; do not let callers re-enable it.
_os.environ["ORT_DISABLE_TELEMETRY"] = "1"
# Hugging Face Hub (sentence-transformers, rag-local) makes registry and telemetry
# requests even with local_files_only=True. Models must already be on disk.
_os.environ["HF_HUB_OFFLINE"] = "1"
_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"

from flask import Flask, request, jsonify, send_file, send_from_directory, render_template
import ipaddress
import re
import secrets
import stat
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
        "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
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

@app.get("/")
@app.get("/index.html")
def index():
    return render_template("index.html", session_token=SESSION_TOKEN, cloud=cloud_allowed())


@app.get("/app.js")
@app.get("/index.css")
def assets():
    return send_from_directory(app.template_folder, request.path[1:])


@app.get("/api/status")
def get_status():
    return jsonify(status="online", missing_dependencies=check_dependencies())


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
INPUT_SUFFIXES = {".pdf", ".docx", ".msg", ".eml", ".mobi", ".epub", ".txt"}
MAX_INPUT_ROOTS = 20


class InputDenied(Exception):
    """A local path that is not a regular file under an allowed folder."""


def _input_root(value):
    """Validate one allowed folder and return its resolved form."""
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError("Invalid folder")
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        raise ValueError("Folder must be absolute")
    resolved = path.resolve(strict=True)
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
    if not path.is_absolute() or path.is_symlink():
        raise InputDenied()
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise InputDenied() from None
    root = next((r for r in roots if path.is_relative_to(r) and path != r), None)
    if root is None or path.suffix.lower() not in INPUT_SUFFIXES:
        raise InputDenied()
    flags = os.O_RDONLY | os.O_NOFOLLOW
    parent = os.open(root, flags | os.O_DIRECTORY)
    try:
        for part in path.relative_to(root).parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=parent)
    except OSError:
        raise InputDenied() from None
    finally:
        os.close(parent)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise InputDenied()
        if info.st_size > max_bytes:
            raise ValueError("File is larger than the size limit")
        if _clone.clone_fd(fd, destination):
            os.chmod(destination, 0o600, follow_symlinks=False)
            if os.lstat(destination).st_size > max_bytes:
                raise ValueError("File is larger than the size limit")
            return
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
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
JOB_FIELDS = {"status", "filename", "input_name", "updated_at", "model", "provider",
              "percent", "message", "cost_info", "warnings", "failed_pages", "error", "resumable",
              "pages", "accounting", "page_counts", "volumes", "estimate", "artifacts", "download_name",
              "volumes_name", "unverified"}
# Cancel tokens of running jobs. A page job ("pages" in its state) keeps its
# input copy and page checkpoints until it succeeds, so it can be resumed.
_CANCELS = {}


def _save_job(state):
    directory = TEMP_DIR / state["job_id"]
    record = {key: state[key] for key in JOB_FIELDS if key in state}
    with tempfile.TemporaryDirectory(dir=directory) as stage:
        index = Path(stage) / "job.json"
        index.write_text(json.dumps(record), encoding="utf-8")
        os.replace(index, directory / "job.json")


def restore_jobs():
    """Rebuild the in-memory index at startup, including pre-index outputs.

    Expiry uses the retention the user saved. If the settings cannot be read,
    nothing is deleted this time: a wrong default must never expire jobs.
    """
    try:
        days = load_config()["retention_days"]
        if type(days) is not int or not 1 <= days <= 365:
            raise ValueError("Invalid job retention setting")
        cutoff = time.time() - days * 86400
    except ValueError:
        app.logger.warning("Settings unreadable; jobs kept until retention can be checked")
        cutoff = None
    for stale in TEMP_DIR.glob(".inspect-*"):
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale, ignore_errors=True)
    for directory in TEMP_DIR.iterdir():
        if (directory.is_symlink() or not directory.is_dir()
                or not re.fullmatch("[a-f0-9]{32}", directory.name)):
            continue
        try:
            files = {name: directory / name for name in ("job.json", "checkpoint.json", "output.md")
                     if not (directory / name).is_symlink() and (directory / name).is_file()}
            if not files:
                continue
            if cutoff is not None and max(p.stat().st_mtime for p in files.values()) < cutoff:
                shutil.rmtree(directory)
                continue
            state, recorded = {}, False
            if "job.json" in files:
                try:
                    record = json.loads(files["job.json"].read_text(encoding="utf-8"))
                    if isinstance(record, dict) and isinstance(record.get("status"), str):
                        state = {k: record[k] for k in JOB_FIELDS if k in record}
                        recorded = True
                except (ValueError, UnicodeDecodeError):
                    pass
                if not recorded:
                    app.logger.warning("Damaged job record; its output is not trusted")
            state["job_id"] = directory.name
            if not isinstance(state.get("updated_at"), (int, float)):
                state["updated_at"] = directory.stat().st_mtime
            if not isinstance(state.get("filename"), str) or Path(state["filename"]).name != state["filename"]:
                state["filename"] = f"recovered-{directory.name[:8]}.md"
            if recorded and isinstance(state.get("pages"), dict):
                _restore_page_job(directory, state)
            elif recorded and state["status"] in ("done", "partial") and _artifacts_intact(directory, state):
                pass   # committed, and every artifact matches the digest its record lists
            elif recorded and state["status"] in ("done", "partial") and isinstance(state.get("artifacts"), dict):
                state.update(status="error", resumable=False, volumes=[],
                             error="The saved output is missing or changed. Convert the file again.")
            elif "output.md" in files:
                # No committed record with digests (missing, damaged, a legacy record without
                # artifact digests, or the job never finished): the Markdown alone proves
                # nothing. Offer it for review only, named .partial.
                state.update(status="error", unverified=True, resumable=False, volumes=[], artifacts=None,
                             download_name=Path(state["filename"]).stem + ".partial.md", volumes_name=None,
                             error="This job's record does not show that it finished with this output, so "
                                   "its output could not be verified. Download it for review only, or "
                                   "convert the file again.")
            else:
                state.update(status="error", resumable="checkpoint.json" in files)
                state.setdefault("error", "Conversion interrupted. Re-upload to retry.")
            _JOBS[directory.name] = state
        except OSError:
            app.logger.warning("Unable to restore or expire a job")


def _restore_page_job(directory, state):
    """Recover a page job from its job record, the only commit point.

    A page job is done or partial only if its record says so and every
    artifact it lists is present with the recorded digest. Anything else was
    interrupted before the commit: artifacts written before it are removed and
    the job is resumable while its input copy is kept.
    """
    status = state.get("status")
    if status in ("done", "partial"):
        if _artifacts_intact(directory, state):
            # Committed: finish the cleanup a crash may have cut short.
            source = _job_input(directory, state)
            if source is not None:
                source.unlink(missing_ok=True)
            shutil.rmtree(directory / "pages", ignore_errors=True)
            return
        state.update(status="error", resumable=False, volumes=[],
                     error="The saved output is missing or changed. Convert the file again.")
        return
    for name in ("output.md", "volumes.zip"):
        (directory / name).unlink(missing_ok=True)
    kept = _job_input(directory, state) is not None
    if status == "error":
        state["resumable"] = bool(state.get("resumable")) and kept
        return
    state.update(status="error", resumable=kept, volumes=[],
                 error="Conversion interrupted. " + ("Resume to continue." if kept else "Convert the file again."))


def _artifacts_intact(directory, state):
    """True if every artifact in the job record matches its recorded SHA-256."""
    artifacts = state.get("artifacts")
    if not isinstance(artifacts, dict) or "output.md" not in artifacts:
        return False
    for name, digest in artifacts.items():
        if name not in ("output.md", "volumes.zip"):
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
    if directory.is_symlink() or directory.resolve().parent != TEMP_DIR.resolve():
        return None
    try:
        fd = os.open(directory / name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        return None
    return os.fdopen(fd, "rb")


def _set_job(job_id, durable=False, **patch):
    """Update a job. ``durable``: the job record must reach disk (else OSError)."""
    with _JOBS_LOCK:
        state = _JOBS.setdefault(job_id, {"job_id": job_id})
        state.update(patch)
        state['updated_at'] = time.time()
        if state["status"] != "running":
            try:
                _save_job(state)
            except OSError:
                app.logger.warning("Unable to save job history")
                if durable:
                    raise
                state.setdefault("warnings", []).append("Could not save job history.")


def _get_job(job_id):
    with _JOBS_LOCK:
        state = _JOBS.get(job_id)
        return dict(state) if state else None


def _run_conversion(job_id, input_path, output_path,
                    job_dir, config, use_ai_flag, use_ocr_flag,
                    provider, api_key, vision_model, override_model):
    """Run conversion in a background thread, streaming progress to _JOBS."""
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
                     error=f"No page could be converted: pages {ranges(failed)} failed. Review the original.",
                     warnings=cost_info.get("warnings", []))
            return
        with open(output_path, "rb") as stream:
            artifacts = {"output.md": _hash_stream(stream)}
        _set_job(job_id, durable=True, status="partial" if failed else "done", percent=100,
                 message="Review failed pages" if failed else "Complete.",
                 cost_info=cost_info, failed_pages=failed, artifacts=artifacts,
                 warnings=cost_info.get("warnings", []))
    except Exception as exc:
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
        input_path.unlink(missing_ok=True)
        if not (job_dir / "checkpoint.json").exists():
            for marker in job_dir.glob("?" * 64):
                marker.unlink(missing_ok=True)


def _job_input(directory, state):
    """The kept input copy of a page job, if it is still a private regular file."""
    name = state.get("input_name")
    if not isinstance(name, str) or not name or Path(name).name != name or name.startswith("."):
        return None
    path = directory / name
    try:
        info = path.lstat()
    except OSError:
        return None
    return path if stat.S_ISREG(info.st_mode) else None


def _stage_file(directory, name, write):
    """Write a private file in ``directory``, move it to ``name`` atomically; return its SHA-256."""
    fd, staged = tempfile.mkstemp(dir=directory, prefix=".stage-")
    try:
        with os.fdopen(fd, "wb") as stream:
            write(stream)
        with open(staged, "rb") as stream:
            digest = _hash_stream(stream)
        os.replace(staged, directory / name)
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
    folder.mkdir(mode=0o700)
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
    """Convert a PDF through the page-window engine, resumable from checkpoints."""
    from doc2md import ConvertOptions, convert as convert_document
    from doc2md.engine import Execution, PageCheckpointStore
    from doc2md.engine.slots import default_workers, shared_slots
    state = _get_job(job_id) or {}
    spec = state.get("pages") or {}
    token = _CANCELS[job_id]
    input_path = _job_input(job_dir, state)
    result = None
    try:
        if input_path is None:
            raise _PageLimit("The saved input is missing. Convert the file again.")
        limits = _limits()
        _check_page_limit(input_path, limits)

        def progress(event):
            total, phase = event.total or 0, event.phase
            patch = {"status": "running", "message": event.message or ""}
            if phase == "classify" and total:
                patch["percent"] = int(10 * event.current / total)
            elif phase in ("extract", "") and total:
                patch["percent"] = min(99, 10 + int(89 * event.current / total))
            if phase == "estimate":
                patch["estimate"] = event.message
            _set_job(job_id, **patch)

        workers = min(limits.max_page_workers, default_workers())
        execution = Execution(page_store=PageCheckpointStore(job_dir / "pages"), quiet_workers=True,
                              workers=workers, slots=shared_slots(workers))
        _set_job(job_id, status="running", message="Starting conversion...")
        result = convert_document(input_path, ConvertOptions(force_ocr=bool(spec.get("use_ocr"))),
                                  progress=progress, cancel=token, execution=execution)
        failed = result.failed_pages
        warnings = list(result.warnings)
        if result.outcome == "failed":
            # Pages failed and none converted: a failed job, with nothing to download.
            error = result.all_failed()
            result.release()
            input_path.unlink(missing_ok=True)
            _set_job(job_id, status="error", percent=100, error=str(error), resumable=False,
                     failed_pages=failed, warnings=warnings, accounting=result.accounting(),
                     page_counts=result.page_counts(), volumes=[])
            return
        # A partial result is named .partial everywhere: download, archive, index and volumes.
        stem = Path(state["filename"]).stem + (".partial" if failed else "")
        artifacts = {"output.md": _stage_file(job_dir, "output.md", result.write_markdown)}
        volumes = []
        if spec.get("split_pages"):
            volumes, artifacts["volumes.zip"] = _volume_zip(job_dir, input_path, result, spec["split_pages"], stem)
        cost_info = {"cost": 0, "input_tokens": 0, "output_tokens": result.usage.output_tokens,
                     "estimated_tokens": True, "method": result.method, "page_count": len(result.pages),
                     "failed_pages": failed, "blank_pages": result.blank_pages, "warnings": warnings}
        # Commit: the job record, with every artifact's digest, is written atomically after
        # all artifacts exist. Only then are the input copy and page checkpoints removed.
        _set_job(job_id, durable=True, status="partial" if failed else "done", percent=100,
                 message="Review failed pages" if failed else "Complete.", cost_info=cost_info,
                 failed_pages=failed, warnings=warnings, accounting=result.accounting(),
                 page_counts=result.page_counts(), volumes=volumes, resumable=False, error=None,
                 artifacts=artifacts, download_name=stem + ".md",
                 volumes_name=stem + ".volumes.zip" if volumes else None)
        result.release()
        input_path.unlink(missing_ok=True)
    except Exception as exc:
        app.logger.error("Conversion failed (job=%s, type=%s)", job_id, type(exc).__name__)
        error, resumable = _page_error(exc, token.cancelled)
        resumable = resumable and input_path is not None and input_path.exists()
        if result is not None and hasattr(result.body, "keep"):
            result.body.keep()  # Converted but not saved: resume reuses every page.
        if not resumable:
            if input_path is not None:
                input_path.unlink(missing_ok=True)
            shutil.rmtree(job_dir / "pages", ignore_errors=True)
        _set_job(job_id, status="error", error=error, resumable=resumable)
    finally:
        _CANCELS.pop(job_id, None)


def _start(job_id, target, *args):
    from doc2md import CancelToken
    _CANCELS[job_id] = CancelToken()
    try:
        threading.Thread(target=target, daemon=True, args=(job_id, *args)).start()
    except RuntimeError:
        _CANCELS.pop(job_id, None)
        raise


@app.post("/api/convert")
def convert():
    local_path = request.form.get("path", "").strip()
    file = request.files.get("file")
    if local_path:
        name = Path(local_path).name
    elif file and file.filename:
        name = file.filename
    else:
        return jsonify(error="Select a file"), 400
    suffix = Path(name).suffix.lower()
    if suffix not in INPUT_SUFFIXES:
        return jsonify(error="Unsupported format"), 400
    filename = (secure_filename(Path(name).stem) or "document") + suffix
    config = load_config()
    use_ai = request.form.get("use_ai", "false").lower() == "true"
    use_ocr = request.form.get("use_ocr", "false").lower() == "true"
    split = request.form.get("split_pages", "").strip()
    provider, model, api_key, vision = "local", None, "", None
    if use_ocr and suffix != ".pdf":
        return jsonify(error="OCR requires a PDF"), 400
    split_pages = None
    if split and split != "0":
        if not split.isdigit() or not 1 <= int(split) <= 100_000:
            return jsonify(error="Pages per volume must be a whole number from 1 to 100000"), 400
        if suffix != ".pdf" or use_ai:
            return jsonify(error="Volumes need a PDF converted without AI"), 400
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

    # PDFs converted locally go through the page-window engine: resumable
    # from page checkpoints in the job folder, which keeps its input copy
    # until the conversion succeeds.
    paged = suffix == ".pdf" and not use_ai
    job_id = secrets.token_hex(16)
    job_dir = TEMP_DIR / job_id
    input_path = job_dir / filename
    output_filename = Path(filename).stem + ".md"
    try:
        job_dir.mkdir(mode=0o700)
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
                if prior.is_symlink() or prior.parent.is_symlink():
                    continue
                if (prior.parent / identity).is_file():
                    try:
                        shutil.copyfile(prior, job_dir / "checkpoint.json")
                        break
                    except FileNotFoundError:
                        continue
            (job_dir / identity).touch()
        extra = {"pages": {"use_ocr": use_ocr, "split_pages": split_pages}} if paged else {}
        # The job record must reach disk before the job starts: without it a restart
        # could not tell an unfinished job from a finished one.
        _set_job(job_id, durable=True, status="queued", filename=output_filename,
                 input_name=filename, percent=0, current=0, total=1, message="Queued...",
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
        return jsonify(error="Job is not running"), 409
    token.cancel()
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
                or not isinstance(state.get("pages"), dict) or directory.is_symlink()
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


@app.post("/api/inspect")
def inspect_path():
    """Preflight a local file under an allowed folder: page mix and estimated time."""
    from doc2md import inspect as inspect_document
    from doc2md.errors import Doc2MdError
    value = (request.get_json(silent=True) or {}).get("path", "")
    roots = _allowed_roots(load_config())
    if not roots:
        return jsonify(error="Add an allowed folder in Settings to convert by path"), 400
    try:
        with tempfile.TemporaryDirectory(dir=TEMP_DIR, prefix=".inspect-") as folder:
            name = (secure_filename(Path(str(value)).stem) or "document") + Path(str(value)).suffix.lower()
            staged = Path(folder) / name
            limits = _limits()
            _stage_local_input(value, roots, staged, limits.max_file_mb << 20)
            report = inspect_document(staged)
    except InputDenied:
        return jsonify(error="Choose a regular file inside an allowed folder"), 400
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except (Doc2MdError, OSError):
        return jsonify(error="Unable to read this file"), 400
    data = {"name": name, "supported": report.supported, "size_mb": round(report.source.size_bytes / 1e6, 1)
            if report.source else None}
    if report.pages:
        data.update(report.estimate(min(limits.max_page_workers, _default_workers())))
        data["over_limit"] = len(report.pages) > limits.max_pages
    return jsonify(data)


def _default_workers():
    from doc2md.engine.slots import default_workers
    return default_workers()


@app.route('/api/convert/status/<job_id>', methods=['GET'])
def convert_status(job_id):
    """Poll endpoint for live job progress. Returns the current job state."""
    state = _get_job(job_id)
    if state is None:
        return jsonify({"error": "Unknown job"}), 404
    return jsonify(state)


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

    # Save to a temp file for extraction
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        file.save(tmp.name)
        tmp_path = tmp.name

    try:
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
            os.unlink(tmp_path)
        except OSError:
            pass


@app.get("/api/jobs")
def list_jobs():
    with _JOBS_LOCK:
        jobs = [dict(job) for job in _JOBS.values()]
    return jsonify(sorted(jobs, key=lambda job: job["updated_at"]))


def _delete_job(job_id):
    # Caller holds _JOBS_LOCK so a live conversion cannot be removed.
    directory = TEMP_DIR / job_id
    if directory.is_symlink() or not directory.is_dir():
        return False
    shutil.rmtree(directory)
    _JOBS.pop(job_id, None)
    return True


@app.delete("/api/jobs")
def delete_finished_jobs():
    with _JOBS_LOCK:
        deleted = [job_id for job_id, state in list(_JOBS.items())
                   if state["status"] not in ACTIVE and _delete_job(job_id)]
    return jsonify(deleted=deleted)


@app.delete("/api/jobs/<job_id>")
def delete_job(job_id):
    with _JOBS_LOCK:
        if job_id not in _JOBS:
            return jsonify(error="Unknown job"), 404
        if _JOBS[job_id]["status"] in ACTIVE:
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
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if re.fullmatch(r"snapshot-[0-9a-f]{32}", name):
            try:
                if stat.S_ISREG(os.lstat(folder / name).st_mode):
                    os.unlink(folder / name)
            except OSError:
                pass


def _snapshot(stream, expected=None):
    """Copy the open artifact ``stream`` into a private snapshot, hashing as it goes.

    Returns ``(open snapshot, size)`` (already unlinked; it is gone once
    closed), or None if ``expected`` is given and the copied bytes do not have
    that digest.
    """
    path = ensure_data_dir(_downloads_dir()) / f"snapshot-{secrets.token_hex(16)}"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.unlink(path)
        snapshot = os.fdopen(fd, "w+b")
    except BaseException:
        os.close(fd)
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
