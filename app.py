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
              "local_acknowledged", "retention_days")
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
        types = {"local_vision": bool, "local_acknowledged": bool, "retention_days": int}
        if any(type(v) is not types.get(k, str) for k, v in changes.items()):
            return jsonify(error="Invalid settings"), 400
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


# Async job state. /api/convert kicks off a background thread and returns
# immediately so the browser can poll /api/convert/status/<job_id> for live
# progress updates. The conversion's progress_callback writes (current,
# total, message) into _JOBS[job_id] under _JOBS_LOCK.
_JOBS = {}
_JOBS_LOCK = threading.Lock()


ACTIVE = {"queued", "running"}
JOB_FIELDS = {"status", "filename", "input_name", "updated_at", "model", "provider",
              "percent", "message", "cost_info", "warnings", "failed_pages", "error", "resumable"}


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
            state = {}
            if "job.json" in files:
                try:
                    record = json.loads(files["job.json"].read_text(encoding="utf-8"))
                    if isinstance(record, dict):
                        state = {k: record[k] for k in JOB_FIELDS if k in record}
                except ValueError:
                    app.logger.warning("Recovering damaged job index")
            state["job_id"] = directory.name
            if not isinstance(state.get("updated_at"), (int, float)):
                state["updated_at"] = directory.stat().st_mtime
            state.setdefault("filename", f"recovered-{directory.name[:8]}.md")
            if "output.md" in files:
                if state.get("status") not in ("done", "partial"):
                    state.update(status="done", percent=100,
                                 warnings=["Recovered output. Check against the original."])
            else:
                state.update(status="error", resumable="checkpoint.json" in files)
                state.setdefault("error", "Conversion interrupted. Re-upload to retry.")
            _JOBS[directory.name] = state
        except OSError:
            app.logger.warning("Unable to restore or expire a job")


restore_jobs()


def _set_job(job_id, **patch):
    with _JOBS_LOCK:
        state = _JOBS.setdefault(job_id, {"job_id": job_id})
        state.update(patch)
        state['updated_at'] = time.time()
        if state["status"] != "running":
            try:
                _save_job(state)
            except OSError:
                app.logger.warning("Unable to save job history")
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
        _set_job(job_id, status="partial" if failed else "done", percent=100,
                 message="Review failed pages" if failed else "Complete.",
                 cost_info=cost_info, failed_pages=failed,
                 warnings=cost_info.get("warnings", []))
    except Exception as exc:
        app.logger.error("Conversion failed (job=%s, type=%s)", job_id, type(exc).__name__)
        if isinstance(exc, ProviderError):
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
        input_path.unlink(missing_ok=True)
        if not (job_dir / "checkpoint.json").exists():
            for marker in job_dir.glob("?" * 64):
                marker.unlink(missing_ok=True)


@app.post("/api/convert")
def convert():
    file = request.files.get("file")
    if not file or not file.filename:
        return jsonify(error="Select a file"), 400
    suffix = Path(file.filename).suffix.lower()
    if suffix not in {".pdf", ".docx", ".msg", ".eml", ".mobi", ".epub", ".txt"}:
        return jsonify(error="Unsupported format"), 400
    filename = (secure_filename(Path(file.filename).stem) or "document") + suffix
    config = load_config()
    use_ai = request.form.get("use_ai", "false").lower() == "true"
    use_ocr = request.form.get("use_ocr", "false").lower() == "true"
    provider, model, api_key, vision = "local", None, "", None
    if use_ocr and suffix != ".pdf":
        return jsonify(error="OCR requires a PDF"), 400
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

    job_id = secrets.token_hex(16)
    job_dir = TEMP_DIR / job_id
    input_path = job_dir / filename
    output_filename = Path(filename).stem + ".md"
    try:
        job_dir.mkdir(mode=0o700)
    except OSError:
        return jsonify(error="Unable to create upload folder"), 500
    try:
        if use_ai and not use_ocr and provider != "datalab":
            # Independent attempts may copy a snapshot. The converter validates
            # the model, prompt and extracted input before reusing any chunk.
            identity = _hash_stream(file.stream)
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
        file.save(input_path)
        _set_job(job_id, status="queued", filename=output_filename,
                 input_name=filename, percent=0, current=0, total=1, message="Queued...",
                 provider=provider, model=model)
        threading.Thread(target=_run_conversion, daemon=True, args=(
            job_id, input_path, job_dir / "output.md", job_dir,
            config, use_ai, use_ocr, provider, api_key, vision, model)).start()
    except (OSError, RuntimeError):
        shutil.rmtree(job_dir, ignore_errors=True)
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
        return jsonify(error="Unable to stage upload or start conversion"), 500
    return jsonify(job_id=job_id, status="queued")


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


@app.route('/api/download', methods=['GET'])
def download():
    job_id = request.args.get("job_id")
    state = _get_job(job_id)
    if not state or state["status"] not in {"done", "partial"}:
        return jsonify(error="Unknown output"), 404
    directory = TEMP_DIR / job_id
    output = directory / "output.md"
    if (directory.is_symlink() or output.is_symlink() or not output.is_file()
            or output.resolve().parent.parent != TEMP_DIR.resolve()):
        return jsonify(error="Unknown output"), 404
    return send_file(output, download_name=state["filename"], as_attachment=True)


if __name__ == '__main__':
    port = int(os.environ.get("DOC2MD_PORT", "5005"))
    print(f"Starting Doc-2-Markdown Web Server on http://127.0.0.1:{port}")
    app.run(debug=False, use_reloader=False, port=port, host="127.0.0.1")
