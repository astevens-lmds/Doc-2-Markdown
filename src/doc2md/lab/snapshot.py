"""Reference-free snapshots of private local samples (kelk decision 0006 idea).

``snapshot`` converts every sample in a folder and records the Markdown plus
reference-free signals: recall, reading order and duplicate-text rate against
the document's own text layer, structure counts, page statuses, warnings and
timing. ``score`` summarises a snapshot and, given a baseline snapshot, reports
what changed and fails on regressions.

Privacy rules:

* snapshots are written only outside any git repository (default: the user's
  data folder), so confidential output cannot be committed by accident;
* the snapshot folder is created 0700 and every file in it 0600, exclusively,
  never through a link; the label is one plain name;
* the samples folder and the snapshot folders are pinned by descriptor. Each
  sample and its ``.expect.json`` sidecar is opened component by component
  relative to the pinned samples folder, never through a link, and must be a
  regular file with one link (``st_nlink == 1``); anything else is recorded as
  ``UNSAFE_SOURCE``. Each sample is read once: conversion and scoring use a
  private copy of exactly those bytes, whose SHA-256 is recorded;
* outputs are created exclusively relative to the held ``outputs`` folder, so
  swapping a folder for a link mid-run redirects nothing;
* manifest IDs must be 12 lowercase hex digits, so ``score`` reads only
  ``outputs/<id>.md`` inside each snapshot; statuses, page statuses, scores
  and assertion types and indices are validated before any report;
* nothing is sent anywhere; conversions run with the default local options;
* printed reports use opaque file IDs and, for expect.json failures, only the
  assertion type and index. File names and asserted text appear only with
  ``show_names``; the full failure text stays in the private snapshot.
"""
from __future__ import annotations

import datetime as _dt
import difflib
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

from .._paths import is_within
from . import expect as expect_module
from . import score as scoring

SNAPSHOT_FILE = "snapshot.json"
_FILE_ID = re.compile(r"[0-9a-f]{12}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW
_STATUSES = ("ok", "partial", "error", "crash")
_PAGE_STATUSES = ("ok", "blank", "failed")
_NUMBERS = ("recall", "order", "dup", "elapsed_s", "words_ref", "words_out", "replacement_chars")


class UnsafeSource(Exception):
    """A sample (or folder on its path) is a link, not a regular file, or has
    more than one hard link."""


def default_lab_dir() -> Path:
    if os.environ.get("DOC2MD_LAB_DIR"):
        return Path(os.environ["DOC2MD_LAB_DIR"])
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Doc-2-Markdown" / "lab"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home()) / "Doc-2-Markdown" / "lab"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "doc2md" / "lab"


def git_root(path: Path):
    """Return the enclosing git work tree of ``path`` (existing or not), if any."""
    path = Path(path).expanduser().resolve()
    for folder in (path, *path.parents):
        if (folder / ".git").exists():
            return folder
    return None


def ensure_outside_repository(out: Path) -> None:
    root = git_root(out)
    if root is not None:
        raise ValueError(f"Lab output must be outside any git repository (found {root}). "
                         "Choose a folder elsewhere, for example the default lab folder.")


def ensure_private_location(out: Path, samples: Path) -> None:
    ensure_outside_repository(out)
    # Identity, not spelling: Samples/out and samples/out are one folder on a
    # case-insensitive volume.
    if is_within(out, samples) or is_within(samples, out):
        raise ValueError("Keep lab output and the samples folder apart.")


def check_label(label):
    if label is None:
        return "snapshot"
    if not isinstance(label, str) or not _LABEL.fullmatch(label) or label in (".", ".."):
        raise ValueError("Label must be one plain name: letters, digits, '.', '_' or '-'.")
    return label


def make_private_dirs(folder: Path) -> None:
    """Create ``folder`` and any missing parents with mode 0700."""
    folder = Path(folder)
    missing = []
    while not folder.exists() and not folder.is_symlink():
        missing.append(folder)
        folder = folder.parent
    for item in reversed(missing):
        os.mkdir(item, 0o700)


def _new_private_dir(folder: Path) -> None:
    """Create a fresh 0700 folder; an existing one must be an empty real folder."""
    try:
        os.mkdir(folder, 0o700)
        return
    except FileExistsError:
        pass
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or any(Path(folder).iterdir()):
        raise ValueError(f"Snapshot folder is not empty: {folder}")
    os.chmod(folder, 0o700)


def read_confined(path: Path, root: Path) -> str:
    """Read a regular file inside ``root``, never through a link."""
    path = Path(path)
    if path.is_symlink() or not is_within(path, root):
        raise ValueError("Refusing a linked or outside file")
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Not a regular file")
        return stream.read()


def _require_dir_fds():
    if not (hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd):
        raise ValueError("The lab needs descriptor-relative file access (macOS or Linux).")


def _sample_files(root_fd: int, recursive: bool, extensions) -> list:
    """Relative paths, as tuples of names, of the regular files under the
    pinned samples folder. Links (files or folders) are skipped; subfolders
    are opened relative to their parent, never through a link."""
    found = []

    def walk(fd, prefix):
        with os.scandir(fd) as entries:
            entries = sorted(entries, key=lambda e: e.name)
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                if not recursive:
                    continue
                try:
                    sub = os.open(entry.name, _DIRECTORY, dir_fd=fd)
                except OSError:
                    continue
                try:
                    walk(sub, prefix + (entry.name,))
                finally:
                    os.close(sub)
            elif entry.is_file(follow_symlinks=False) and Path(entry.name).suffix.lower() in extensions:
                found.append(prefix + (entry.name,))
    walk(root_fd, ())
    return sorted(found)


def _read_at(root_fd: int, parts) -> bytes:
    """Read ``parts`` (folders..., file) under the pinned folder once.

    Every component is opened relative to its parent with ``O_NOFOLLOW``; the
    file must be regular with a single hard link. Raises ``FileNotFoundError``
    if it is absent and :class:`UnsafeSource` for anything else."""
    opened = []
    try:
        fd = root_fd
        for name in parts[:-1]:
            fd = os.open(name, _DIRECTORY, dir_fd=fd)
            opened.append(fd)
        file_fd = os.open(parts[-1], os.O_RDONLY | _NOFOLLOW, dir_fd=fd)
        with os.fdopen(file_fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise UnsafeSource(parts[-1])
            return stream.read()
    except FileNotFoundError:
        raise
    except OSError as error:  # ELOOP (a link), ENOTDIR (a folder became a file or link)
        raise UnsafeSource(parts[-1]) from error
    finally:
        for fd in opened:
            os.close(fd)


def _write_at(dir_fd: int, name: str, text: str) -> None:
    """Create ``name`` exclusively (0600) in the held folder, refusing links."""
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=dir_fd)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)


def file_id(relative: str) -> str:
    return hashlib.sha256(relative.encode("utf-8")).hexdigest()[:12]


def reference_text(path: Path) -> str:
    """The document's own text, used as the reference-free yardstick.

    PDF: the raw PyMuPDF text layer (empty for scans, so recall is not scored).
    DOCX: paragraph and table-cell text. TXT: the file. Other formats: none.
    """
    ext = path.suffix.lower()
    try:
        if ext == ".pdf":
            import pymupdf
            with pymupdf.open(str(path)) as doc:
                if doc.is_encrypted:
                    return ""
                return "\n".join(page.get_text() for page in doc)
        if ext == ".docx":
            import docx
            from docx.table import Table
            parts = []
            for block in docx.Document(str(path)).iter_inner_content():
                if isinstance(block, Table):
                    parts.extend(cell.text for row in block.rows for cell in row.cells)
                else:
                    parts.append(block.text)
            return "\n".join(parts)
        if ext == ".txt":
            return path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""
    return ""


def _signals(result, markdown, reference):
    scores = scoring.score(markdown, reference)
    has_reference = scores["words_ref"] > 0
    return {
        "status": result.status,
        "method": result.method,
        "pages": [p.status for p in result.pages],
        "warnings": list(result.warnings),
        "words_ref": scores["words_ref"],
        "words_out": scores["words_out"],
        "recall": scores["recall"] if has_reference else None,
        "order": scores["order"] if has_reference else None,
        "dup": scores["dup"] if has_reference else None,
        **{k: scores[k] for k in ("headings", "list_items", "table_rows", "page_markers",
                                  "replacement_chars")},
        "elapsed_s": result.elapsed_s,
        "sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "lines": markdown.count("\n") + 1,
    }


def _expect_for(root_fd: int, parts):
    """The sidecar ``<sample>.expect.json``, or None. Linked or multiply
    linked sidecars are refused (``_unreadable``)."""
    try:
        data = _read_at(root_fd, (*parts[:-1], parts[-1] + ".expect.json"))
    except FileNotFoundError:
        return None
    except UnsafeSource:
        return {"_unreadable": True}
    try:
        expect = json.loads(data.decode("utf-8"))
    except ValueError:
        return {"_unreadable": True}
    return expect if isinstance(expect, dict) else {"_unreadable": True}


def _pin_new_snapshot(out: Path):
    """Create the snapshot folder and ``outputs`` and hold both by descriptor."""
    make_private_dirs(out.parent)
    _new_private_dir(out)
    out_fd = os.open(out, _DIRECTORY)
    try:
        if os.listdir(out_fd):
            raise ValueError(f"Snapshot folder is not empty: {out}")
        os.fchmod(out_fd, 0o700)
        os.mkdir("outputs", 0o700, dir_fd=out_fd)
        outputs_fd = os.open("outputs", _DIRECTORY, dir_fd=out_fd)
    except BaseException:
        os.close(out_fd)
        raise
    return out_fd, outputs_fd


def snapshot(samples, out=None, *, label=None, recursive=True, options=None, progress=None) -> Path:
    """Convert every sample under ``samples`` into a new snapshot folder."""
    from .. import api
    from ..errors import Doc2MdError

    _require_dir_fds()
    samples = Path(samples).expanduser()
    if not samples.is_dir():
        raise ValueError(f"Samples folder not found: {samples}")
    name = check_label(label)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    if out:
        out = Path(out).expanduser()
    else:
        lab = default_lab_dir()
        out = lab / f"{name}-{stamp}"
        if not is_within(out, lab):
            raise ValueError("Label must be one plain name")
    ensure_private_location(out, samples)
    if out.is_symlink():
        raise ValueError(f"Snapshot folder must not be a link: {out}")
    root_fd = os.open(samples, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        out_fd, outputs_fd = _pin_new_snapshot(out)
        try:
            _snapshot_into(root_fd, out_fd, outputs_fd, api, Doc2MdError, label, stamp, recursive,
                           options, progress)
        finally:
            os.close(outputs_fd)
            os.close(out_fd)
    finally:
        os.close(root_fd)
    return out


def _snapshot_into(root_fd, out_fd, outputs_fd, api, Doc2MdError, label, stamp, recursive, options,
                   progress):
    files = _sample_files(root_fd, recursive, api.SUPPORTED_EXTENSIONS)
    record = {"doc2md_snapshot": 1, "label": label, "created": stamp,
              "options": (options.to_dict() if options else None), "files": {}}
    from .. import __version__
    record["version"] = __version__
    work = Path(tempfile.mkdtemp(prefix="doc2md-lab-"))
    try:
        for index, parts in enumerate(files, 1):
            relative = "/".join(parts)
            fid = file_id(relative)
            if progress:
                progress(index, len(files), fid)
            entry = {"name": relative}
            started = time.monotonic()
            expect = _expect_for(root_fd, parts)
            result, reference = None, ""
            try:
                data = _read_at(root_fd, parts)
            except (UnsafeSource, FileNotFoundError):
                data = None
                entry.update(status="error", error="UNSAFE_SOURCE",
                             error_classes=["UnsafeSource"], elapsed_s=round(time.monotonic() - started, 3))
            if data is not None:
                entry["source_sha256"] = hashlib.sha256(data).hexdigest()
                # Convert and score one private copy of exactly the bytes read.
                folder = Path(tempfile.mkdtemp(dir=work))
                copy = folder / parts[-1]
                fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                try:
                    result = api.convert(copy, options)
                except Doc2MdError as error:
                    entry.update(status="error", error=error.code,
                                 error_classes=[cls.__name__ for cls in type(error).__mro__],
                                 elapsed_s=round(time.monotonic() - started, 3))
                except Exception as error:  # a crash is a finding, not a reason to stop
                    entry.update(status="crash", error=type(error).__name__,
                                 error_classes=[cls.__name__ for cls in type(error).__mro__],
                                 elapsed_s=round(time.monotonic() - started, 3))
                if result is not None:
                    reference = reference_text(copy)
                    entry.update(_signals(result, result.markdown, reference))
                    _write_at(outputs_fd, f"{fid}.md", result.markdown)
                shutil.rmtree(folder, ignore_errors=True)
            if expect is not None:
                # Status and expected-error assertions hold on every outcome,
                # including crashes and unexpected success.
                details = expect_module.evaluate_outcome(
                    expect, outcome=entry["status"], error=entry.get("error"),
                    error_classes=entry.get("error_classes", ()),
                    markdown=result.markdown if result is not None else None,
                    statuses=entry.get("pages", ()), warnings=entry.get("warnings", ()),
                    method=entry.get("method"), reference=reference)
                entry["expect_failures"] = [{"type": d["type"], "index": d["index"]} for d in details]
                entry["expect_details"] = [d["detail"] for d in details]  # private: stays in the snapshot
            record["files"][fid] = entry
    finally:
        shutil.rmtree(work, ignore_errors=True)
    _write_at(out_fd, SNAPSHOT_FILE, json.dumps(record, indent=2, ensure_ascii=False))


def _valid_entry(entry) -> bool:
    """Values that reports print or compute with have the expected types."""
    if entry.get("status") not in _STATUSES:
        return False
    failures = entry.get("expect_failures", [])
    if not isinstance(failures, list):
        return False
    for failure in failures:
        if not isinstance(failure, dict) or failure.get("type") not in expect_module.ASSERTION_TYPES:
            return False
        index = failure.get("index")
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            return False
    pages = entry.get("pages", [])
    if not isinstance(pages, list) or any(page not in _PAGE_STATUSES for page in pages):
        return False
    for key in _NUMBERS:
        value = entry.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            return False
    warnings = entry.get("warnings", [])
    if not isinstance(warnings, list):
        return False
    for key in ("sha256", "error", "name"):
        if entry.get(key) is not None and not isinstance(entry.get(key), str):
            return False
    return True


def load(snapshot_dir) -> dict:
    """Read and validate ``snapshot.json``. IDs must be 12 lowercase hex digits."""
    folder = Path(snapshot_dir).expanduser()
    path = folder / SNAPSHOT_FILE
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Not a doc2md snapshot: {snapshot_dir}")
    try:
        record = json.loads(read_confined(path, folder))
    except (OSError, ValueError) as error:
        raise ValueError(f"Not a doc2md snapshot: {snapshot_dir}") from error
    files = record.get("files") if isinstance(record, dict) else None
    if not isinstance(files, dict) or record.get("doc2md_snapshot") != 1:
        raise ValueError(f"Not a doc2md snapshot: {snapshot_dir}")
    for fid, entry in files.items():
        if not isinstance(fid, str) or not _FILE_ID.fullmatch(fid) or not isinstance(entry, dict) \
                or not _valid_entry(entry):
            raise ValueError(f"Invalid snapshot manifest: {snapshot_dir}")
    return record


def output_text(snapshot_dir, fid):
    """``outputs/<fid>.md`` of a snapshot, or None. Never follows a link."""
    if not _FILE_ID.fullmatch(fid):
        raise ValueError("Invalid file ID")
    outputs = Path(snapshot_dir).expanduser() / "outputs"
    path = outputs / f"{fid}.md"
    if outputs.is_symlink() or not path.is_file() or path.is_symlink():
        return None
    try:
        return read_confined(path, outputs)
    except (OSError, ValueError):
        return None


def _mean(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 4) if values else None


def summarise(record: dict) -> dict:
    files = record["files"].values()
    converted = [f for f in files if f.get("status") in ("ok", "partial")]
    return {
        "files": len(record["files"]),
        "ok": sum(f.get("status") == "ok" for f in files),
        "partial": sum(f.get("status") == "partial" for f in files),
        "error": sum(f.get("status") == "error" for f in files),
        "crash": sum(f.get("status") == "crash" for f in files),
        "pages": sum(len(f.get("pages", [])) for f in converted),
        "failed_pages": sum(f.get("pages", []).count("failed") for f in converted),
        "blank_pages": sum(f.get("pages", []).count("blank") for f in converted),
        "warnings": sum(len(f.get("warnings", [])) for f in converted),
        "recall": _mean(f.get("recall") for f in converted),
        "order": _mean(f.get("order") for f in converted),
        "dup": _mean(f.get("dup") for f in converted),
        "expect_failures": sum(len(f.get("expect_failures", [])) for f in files),
        "elapsed_s": round(sum(f.get("elapsed_s", 0) for f in files), 2),
    }


def compare(new_dir, old_dir, tolerance=0.005) -> dict:
    """Compare two snapshots file by file. Regressions fail the gate."""
    new, old = load(new_dir), load(old_dir)
    report = {"same": [], "changed": [], "new": [], "missing": [], "regressions": []}
    for fid, entry in new["files"].items():
        before = old["files"].get(fid)
        if before is None:
            report["new"].append(fid)
            continue
        problems = []
        rank = {"ok": 0, "partial": 1, "error": 2, "crash": 3}
        if rank.get(entry.get("status"), 3) > rank.get(before.get("status"), 3):
            problems.append(f"status {before.get('status')} -> {entry.get('status')}")
        for key, worse in (("recall", -1), ("order", -1), ("dup", 1)):
            a, b = before.get(key), entry.get(key)
            if a is not None and b is not None and (b - a) * worse > tolerance:
                problems.append(f"{key} {a} -> {b}")
        if entry.get("replacement_chars", 0) > before.get("replacement_chars", 0):
            problems.append("more U+FFFD replacement characters")
        if len(entry.get("expect_failures", [])) > len(before.get("expect_failures", [])):
            problems.append("expect.json failures")
        if (entry.get("sha256"), entry.get("status"), entry.get("error")) == (
                before.get("sha256"), before.get("status"), before.get("error")):
            report["same"].append(fid)
        else:
            added = removed = 0
            a_text, b_text = output_text(old_dir, fid), output_text(new_dir, fid)
            if a_text is not None and b_text is not None:
                for line in difflib.unified_diff(a_text.splitlines(), b_text.splitlines(),
                                                 lineterm="", n=0):
                    if line.startswith("+") and not line.startswith("+++"):
                        added += 1
                    elif line.startswith("-") and not line.startswith("---"):
                        removed += 1
            report["changed"].append({"id": fid, "added": added, "removed": removed})
        if problems:
            report["regressions"].append({"id": fid, "problems": problems})
    report["missing"] = [fid for fid in old["files"] if fid not in new["files"]]
    return report
