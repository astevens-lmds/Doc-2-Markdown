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
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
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
        return Path(os.environ.get("APPDATA") or Path.home()) / "Doc-2-Markdown" / "models" / "docling"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "doc2md" / "models" / "docling"


def models_dir(override: Optional[Path | str] = None) -> Path:
    """Resolve the active doc2md-owned Docling models folder.

    Priority: explicit ``override`` -> ``DOC2MD_MODELS_DIR`` ->
    ``DOC2MD_DATA_DIR/models/docling`` -> platform user directory.
    """
    if override is not None:
        return Path(override).expanduser()
    env_models = os.environ.get("DOC2MD_MODELS_DIR")
    if env_models is not None:
        return Path(env_models).expanduser() if env_models.strip() else Path("/nonexistent-doc2md-models")
    env_data = os.environ.get("DOC2MD_DATA_DIR")
    if env_data:
        return Path(env_data).expanduser() / "models" / "docling"
    return platform_models_dir()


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
    """Inspect whether pinned Docling layout and table models are installed locally."""
    root = models_dir(target_dir)
    details = {}
    all_ready = True
    total_bytes = 0
    installed_bytes = 0
    for spec in DOCLING_MODELS:
        missing, corrupt = [], []
        spec_total = sum(f.size for f in spec.files)
        spec_have = 0
        for mf in spec.files:
            dest = root / spec.folder / mf.path
            ok, reason = _check_file(dest, mf, verify=verify)
            if ok:
                spec_have += mf.size
            elif reason == "missing":
                missing.append(mf.path)
            else:
                corrupt.append(f"{mf.path}: {reason}")
        ready = not missing and not corrupt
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
    return {
        "ready": all_ready,
        "models_dir": str(root),
        "revision": DOCLING_MODEL_REVISION,
        "verified": verify,
        "bytes": installed_bytes,
        "expected_bytes": total_bytes,
        "models": details,
        "download_command": DOWNLOAD_COMMAND,
    }


def models_ready(target_dir: Optional[Path | str] = None) -> bool:
    """Fast check (<1 ms) that every pinned Docling model file is present with exact size."""
    root = models_dir(target_dir)
    if not root.is_dir() or root.is_symlink():
        return False
    for spec in DOCLING_MODELS:
        for mf in spec.files:
            ok, _ = _check_file(root / spec.folder / mf.path, mf, verify=False)
            if not ok:
                return False
    return True


def active_model_revision(target_dir: Optional[Path | str] = None) -> str:
    """Return the pinned model revision when models are ready, else empty string."""
    return DOCLING_MODEL_REVISION if models_ready(target_dir) else ""


def _ensure_private_dirs(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def _stage_and_verify(dest: Path, expected: ModelFile, reader: Callable[[Callable[[bytes], None]], None]) -> None:
    """Stream bytes into a private staged file, verify exact size and SHA-256, then rename."""
    _ensure_private_dirs(dest.parent)
    staged = dest.parent / f".tmp-{secrets.token_hex(8)}"
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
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
        os.replace(staged, dest)
    except BaseException:
        try:
            os.unlink(staged)
        except OSError:
            pass
        raise


def _find_offline_source(source_root: Path, spec: ModelSpec, mf: ModelFile) -> Optional[Path]:
    """Locate a model file inside an offline ``--from`` bundle."""
    candidates = [
        source_root / spec.folder / mf.path,
        source_root / spec.repo_id / mf.path,
        source_root / spec.name / mf.path,
        source_root / mf.path,
    ]
    for candidate in candidates:
        try:
            info = os.stat(candidate)
            if stat.S_ISREG(info.st_mode):
                return candidate
        except OSError:
            continue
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
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(manifest, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, root / MANIFEST_NAME)
    except BaseException:
        try:
            os.unlink(staged)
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
    _ensure_private_dirs(root)
    source_root = Path(from_folder).expanduser().resolve() if from_folder is not None else None
    if source_root is not None and not source_root.is_dir():
        raise ValueError(f"Offline model folder not found: {source_root}")

    fetched = []
    skipped = []
    for spec in DOCLING_MODELS:
        for mf in spec.files:
            dest = root / spec.folder / mf.path
            if not force:
                ok, _ = _check_file(dest, mf, verify=True)
                if ok:
                    skipped.append(f"{spec.folder}/{mf.path}")
                    if progress:
                        progress(f"Verified existing {spec.name}/{mf.path}")
                    continue

            if source_root is not None:
                src = _find_offline_source(source_root, spec, mf)
                if src is None:
                    raise ValueError(
                        f"Missing required model file in {source_root}: {spec.folder}/{mf.path}"
                    )
                if progress:
                    progress(f"Installing offline {spec.name}/{mf.path} ({mf.size:,} bytes)...")

                def copy_from_disk(write_chunk, _src=src):
                    with open(_src, "rb") as inp:
                        for block in iter(lambda: inp.read(1 << 20), b""):
                            write_chunk(block)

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
