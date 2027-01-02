"""Local-only Docling model provisioning, pinned revisions, and checksum verification.

Conversion NEVER downloads models or contacts the network. The only command
that touches the network is the explicit user-run ``doc2md models download``,
which fetches public model weights at pinned 40-character commit SHAs and
verifies every file's SHA-256 digest before placing it in the doc2md-owned
models folder. Air-gapped Macs use ``doc2md models download --from <folder>``.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import _safe_files as fs


@dataclass(frozen=True)
class ModelFile:
    path: str      # relative path inside the model repo folder
    size: int      # exact byte size
    sha256: str    # exact lowercase hex SHA-256 digest


@dataclass(frozen=True)
class ModelSpec:
    name: str
    repo_id: str
    folder: str        # Docling artifacts_path subfolder (repo_id with '/' -> '--')
    revision: str      # pinned 40-char commit SHA
    license: str
    files: tuple[ModelFile, ...]


DOCLING_MODELS: tuple[ModelSpec, ...] = (
    ModelSpec(
        name="layout",
        repo_id="docling-project/docling-layout-heron",
        folder="docling-project--docling-layout-heron",
        revision="8f39ad3c0b4c58e9c2d2c84a38465abf757272d8",
        license="Apache-2.0",
        files=(
            ModelFile(
                path="config.json",
                size=3268,
                sha256="fdea30805ce2f5666b147fca941dcdd27ad468e27d6ed21902207d3da056a97d",
            ),
            ModelFile(
                path="preprocessor_config.json",
                size=444,
                sha256="cd38cd59999e7a95d68e487fbe5132df3d4e5c32a0836add57e6126ba0c4eaf1",
            ),
            ModelFile(
                path="model.safetensors",
                size=171658996,
                sha256="00333a43451945aaf89db8ca9c0a17e75d1537c17db60fdb91aa95f4c7929e0c",
            ),
        ),
    ),
    ModelSpec(
        name="tableformer",
        repo_id="docling-project/docling-models",
        folder="docling-project--docling-models",
        revision="fc0f2d45e2218ea24bce5045f58a389aed16dc23",  # tag v2.3.0
        license="Apache-2.0 / CDLA-Permissive-2.0",
        files=(
            ModelFile(
                path="model_artifacts/tableformer/accurate/tm_config.json",
                size=7060,
                sha256="984e122ceb8ccf84d84c9d2882f6f2302a44b4f1e577babd6289892c36f3cffd",
            ),
            ModelFile(
                path="model_artifacts/tableformer/accurate/tableformer_accurate.safetensors",
                size=212758388,
                sha256="2a7d6c924b3cd12fb99a09280ca9c33a89c5d60b93253617d2e088c1a40374d9",
            ),
        ),
    ),
)

# Deterministic revision tag included in window checkpoint keys. Changing any
# pinned model revision automatically invalidates old Docling window checkpoints.
DOCLING_MODEL_REVISION = "+".join(f"{spec.name}:{spec.revision[:12]}" for spec in DOCLING_MODELS)

MANIFEST_NAME = "doc2md-models.json"
DOWNLOAD_COMMAND = "doc2md models download"
OFFLINE_INSTALL_HINT = "doc2md models download --from <folder>"
_NOFOLLOW = fs.NOFOLLOW
_HF_RESOLVE = "https://huggingface.co/{repo_id}/resolve/{revision}/{path}"


def force_offline_environment() -> None:
    """Enforce offline & telemetry-off switches for HF Hub, Transformers, ORT, and OTel."""
    env = {
        "ORT_DISABLE_TELEMETRY": "1",
        "HF_HUB_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "HF_HUB_DISABLE_UPDATE_CHECK": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "DO_NOT_TRACK": "1",
        "OTEL_SDK_DISABLED": "true",
    }
    os.environ.update(env)
    hub = sys.modules.get("huggingface_hub")
    if hub is not None and hasattr(hub, "constants"):
        hub.constants.HF_HUB_OFFLINE = True
        hub.constants.HF_HUB_DISABLE_TELEMETRY = True
        if hasattr(hub.constants, "HF_HUB_DISABLE_UPDATE_CHECK"):
            hub.constants.HF_HUB_DISABLE_UPDATE_CHECK = True


def platform_models_dir() -> Path:
    """Default per-user models directory outside any git checkout."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Doc-2-Markdown" / "models" / "docling"
    if os.name == "nt":
        return fs.local_data() / "models" / "docling"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "doc2md" / "models" / "docling"


def models_dir(override: Optional[Path | str] = None) -> Path:
    """Resolve the active doc2md-owned Docling models folder.

    Priority: explicit ``override`` -> ``DOC2MD_MODELS_DIR`` -> platform user
    directory. Intentionally independent of ``DOC2MD_DATA_DIR`` so isolating
    jobs, settings, or checkpoints does not hide installed models.
    """
    if override is not None:
        return Path(override).expanduser()
    env_models = os.environ.get("DOC2MD_MODELS_DIR")
    if env_models is not None:
        return Path(env_models).expanduser() if env_models.strip() else Path("/nonexistent-doc2md-models")
    return platform_models_dir()


def _check_no_symlink_components(base: Path, rel: Path) -> bool:
    """Return False if any existing component along ``base / rel`` is a symlink."""
    cur = base
    for part in rel.parts:
        cur = cur / part
        try:
            info = os.lstat(cur)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if fs.reparse(info) or stat.S_ISLNK(info.st_mode):
            return False
    return True


def _validate_models_root(root: Path, *, allow_missing: bool = False) -> tuple[bool, Optional[str]]:
    """Validate the models root directory identically for status, readiness, and download.

    Refuses a symlinked models directory (and any non-directory) everywhere so
    ``models status``, ``models download``, and conversion always agree.
    """
    try:
        if fs.WINDOWS:
            fs.validate(root.parent, missing=allow_missing)
        info = os.lstat(root)
    except FileNotFoundError:
        if allow_missing:
            return True, None
        return False, "missing"
    except OSError as exc:
        return False, f"unreadable ({type(exc).__name__})"
    if fs.reparse(info) or stat.S_ISLNK(info.st_mode):
        return False, "models folder must not be a symlink"
    if not stat.S_ISDIR(info.st_mode):
        return False, "models path is not a directory"
    return True, None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_file(path: Path, expected: ModelFile, *, verify: bool) -> tuple[bool, Optional[str]]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False, "missing"
    except OSError as exc:
        return False, f"unreadable ({type(exc).__name__})"
    if not stat.S_ISREG(info.st_mode):
        return False, "not a regular file"
    if info.st_size != expected.size:
        return False, f"size mismatch ({info.st_size} != {expected.size})"
    if verify:
        actual = _sha256_file(path)
        if actual != expected.sha256:
            return False, f"sha256 mismatch ({actual[:12]} != {expected.sha256[:12]})"
    return True, None


def models_status(target_dir: Optional[Path | str] = None, *, verify: bool = False) -> dict:
    """Inspect whether pinned Docling layout and table models are installed locally.

    Uses the exact same root and symlink validation as :func:`models_ready` so
    ``doc2md models status`` reports ``ready=True`` if and only if conversion
    would actually use the installed models.
    """
    root = models_dir(target_dir)
    root_ok, root_reason = _validate_models_root(root, allow_missing=False)
    details = {}
    all_ready = root_ok
    total_bytes = 0
    installed_bytes = 0
    for spec in DOCLING_MODELS:
        missing, corrupt = [], []
        spec_total = sum(f.size for f in spec.files)
        spec_have = 0
        if not root_ok:
            if root_reason == "missing":
                missing.extend(mf.path for mf in spec.files)
            else:
                corrupt.append(root_reason or "invalid models folder")
        else:
            for mf in spec.files:
                rel = Path(spec.folder) / mf.path
                dest = root / rel
                if not _check_no_symlink_components(root, rel):
                    corrupt.append(f"{mf.path}: symlink in path")
                    continue
                ok, reason = _check_file(dest, mf, verify=verify)
                if ok:
                    spec_have += mf.size
                elif reason == "missing":
                    missing.append(mf.path)
                else:
                    corrupt.append(f"{mf.path}: {reason}")
        ready = root_ok and not missing and not corrupt
        all_ready = all_ready and ready
        total_bytes += spec_total
        installed_bytes += spec_have
        details[spec.name] = {
            "repo_id": spec.repo_id,
            "folder": spec.folder,
            "revision": spec.revision,
            "license": spec.license,
            "ready": ready,
            "missing_files": missing,
            "corrupt_files": corrupt,
            "bytes": spec_have,
            "expected_bytes": spec_total,
        }
    out = {
        "ready": all_ready,
        "models_dir": str(root),
        "revision": DOCLING_MODEL_REVISION,
        "verified": verify,
        "bytes": installed_bytes,
        "expected_bytes": total_bytes,
        "models": details,
        "download_command": DOWNLOAD_COMMAND,
    }
    if not root_ok and root_reason != "missing":
        out["error"] = root_reason
    return out


def models_ready(target_dir: Optional[Path | str] = None) -> bool:
    """Fast check (<1 ms) that every pinned Docling model file is present with exact size."""
    root = models_dir(target_dir)
    root_ok, _ = _validate_models_root(root, allow_missing=False)
    if not root_ok:
        return False
    for spec in DOCLING_MODELS:
        for mf in spec.files:
            rel = Path(spec.folder) / mf.path
            if not _check_no_symlink_components(root, rel):
                return False
            ok, _ = _check_file(root / rel, mf, verify=False)
            if not ok:
                return False
    return True


def active_model_revision(target_dir: Optional[Path | str] = None) -> str:
    """Return the pinned model revision when models are ready, else empty string."""
    return DOCLING_MODEL_REVISION if models_ready(target_dir) else ""


def _ensure_private_dirs(path: Path) -> None:
    fs.makedirs(path)


def _stage_and_verify(dest: Path, expected: ModelFile, reader: Callable[[Callable[[bytes], None]], None]) -> None:
    """Stream bytes into a private staged file, verify exact size and SHA-256, then rename."""
    _ensure_private_dirs(dest.parent)
    staged = dest.parent / f".tmp-{secrets.token_hex(8)}"
    fd = fs.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    digest = hashlib.sha256()
    written = 0
    try:
        with os.fdopen(fd, "wb") as stream:
            def write_chunk(chunk: bytes) -> None:
                nonlocal written
                if chunk:
                    stream.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
            reader(write_chunk)
            stream.flush()
            os.fsync(stream.fileno())
        actual_sha = digest.hexdigest()
        if written != expected.size:
            raise ValueError(
                f"Checksum/size verification failed for {expected.path}: "
                f"got {written} bytes, expected {expected.size}"
            )
        if actual_sha != expected.sha256:
            raise ValueError(
                f"SHA-256 verification failed for {expected.path}: "
                f"got {actual_sha}, expected {expected.sha256}"
            )
        fs.replace(staged, dest)
    except BaseException:
        try:
            fs.unlink(staged)
        except OSError:
            pass
        raise


def _find_offline_source(raw_source: Path, resolved_root: Path, spec: ModelSpec, mf: ModelFile) -> Optional[Path]:
    """Locate a regular, non-symlink model file contained strictly inside ``raw_source``."""
    rel_candidates = [
        Path(spec.folder) / mf.path,
        Path(spec.repo_id) / mf.path,
        Path(spec.name) / mf.path,
        Path(mf.path),
    ]
    for rel in rel_candidates:
        candidate = raw_source / rel
        if not _check_no_symlink_components(raw_source, rel):
            raise ValueError(f"Refusing symlink in offline model bundle: {candidate}")
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError:
            continue
        if fs.reparse(info) or stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Refusing symlink in offline model bundle: {candidate}")
        if not stat.S_ISREG(info.st_mode):
            continue
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise ValueError(f"Unreadable file in offline model bundle: {candidate}") from exc
        if not resolved.is_relative_to(resolved_root):
            raise ValueError(f"Refusing file outside offline model bundle: {candidate}")
        return candidate
    return None


def _write_manifest(root: Path) -> None:
    manifest = {
        "doc2md_models": 1,
        "revision": DOCLING_MODEL_REVISION,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "models": {
            spec.name: {
                "repo_id": spec.repo_id,
                "folder": spec.folder,
                "revision": spec.revision,
                "license": spec.license,
                "files": {mf.path: {"size": mf.size, "sha256": mf.sha256} for mf in spec.files},
            }
            for spec in DOCLING_MODELS
        },
    }
    staged = root / f".tmp-{secrets.token_hex(8)}"
    fd = fs.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(manifest, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        fs.replace(staged, root / MANIFEST_NAME)
    except BaseException:
        try:
            fs.unlink(staged)
        except OSError:
            pass
        raise


def download_models(
    target_dir: Optional[Path | str] = None,
    *,
    from_folder: Optional[Path | str] = None,
    force: bool = False,
    progress: Optional[Callable[[str], None]] = None,
) -> dict:
    """Install pinned Docling layout & table models with SHA-256 verification.

    When ``from_folder`` is given, copies strictly offline from that local
    directory (zero network access). Otherwise downloads the exact pinned
    model files from Hugging Face Hub over HTTPS — the ONLY network operation
    permitted in doc2md, involving public model weights only and zero
    document data.
    """
    root = models_dir(target_dir)
    root_ok, root_reason = _validate_models_root(root, allow_missing=True)
    if not root_ok:
        raise ValueError(f"Invalid models directory {root}: {root_reason}")
    _ensure_private_dirs(root)
    raw_source: Optional[Path] = None
    source_root: Optional[Path] = None
    if from_folder is not None:
        raw_source = Path(from_folder).expanduser()
        try:
            src_info = os.lstat(raw_source)
        except FileNotFoundError as exc:
            raise ValueError(f"Offline model folder not found: {raw_source}") from exc
        if fs.reparse(src_info) or stat.S_ISLNK(src_info.st_mode):
            raise ValueError(f"Offline model folder must not be a symlink: {raw_source}")
        if not stat.S_ISDIR(src_info.st_mode):
            raise ValueError(f"Offline model folder is not a directory: {raw_source}")
        source_root = raw_source.resolve(strict=True)

    fetched = []
    skipped = []
    for spec in DOCLING_MODELS:
        for mf in spec.files:
            rel = Path(spec.folder) / mf.path
            if not _check_no_symlink_components(root, rel):
                raise ValueError(f"Refusing symlink inside models directory: {root / rel}")
            dest = root / rel
            if not force:
                ok, _ = _check_file(dest, mf, verify=True)
                if ok:
                    skipped.append(f"{spec.folder}/{mf.path}")
                    if progress:
                        progress(f"Verified existing {spec.name}/{mf.path}")
                    continue

            if source_root is not None and raw_source is not None:
                src = _find_offline_source(raw_source, source_root, spec, mf)
                if src is None:
                    raise ValueError(
                        f"Missing required model file in {source_root}: {spec.folder}/{mf.path}"
                    )
                if progress:
                    progress(f"Installing offline {spec.name}/{mf.path} ({mf.size:,} bytes)...")

                def copy_from_disk(write_chunk, _src=src):
                    fd = fs.open(_src, os.O_RDONLY | _NOFOLLOW)
                    try:
                        info = fs.fstat(fd)
                        if not stat.S_ISREG(info.st_mode):
                            raise ValueError(f"Offline model source is not a regular file: {_src}")
                        with os.fdopen(fd, "rb") as inp:
                            fd = -1
                            for block in iter(lambda: inp.read(1 << 20), b""):
                                write_chunk(block)
                    finally:
                        if fd >= 0:
                            fs.close(fd)

                _stage_and_verify(dest, mf, copy_from_disk)
            else:
                import requests
                from . import __version__

                url = _HF_RESOLVE.format(repo_id=spec.repo_id, revision=spec.revision, path=mf.path)
                if progress:
                    progress(f"Downloading {spec.repo_id}@{spec.revision[:12]}:{mf.path} ({mf.size:,} bytes)...")

                def fetch_http(write_chunk, _url=url):
                    with requests.get(
                        _url,
                        stream=True,
                        timeout=(15, 300),
                        headers={"User-Agent": f"doc2md/{__version__}"},
                    ) as response:
                        response.raise_for_status()
                        for chunk in response.iter_content(chunk_size=1 << 20):
                            if chunk:
                                write_chunk(chunk)

                _stage_and_verify(dest, mf, fetch_http)
            fetched.append(f"{spec.folder}/{mf.path}")

    _write_manifest(root)
    status = models_status(root, verify=True)
    status["installed"] = fetched
    status["unchanged"] = skipped
    status["source"] = str(source_root) if source_root is not None else "huggingface"
    return status
