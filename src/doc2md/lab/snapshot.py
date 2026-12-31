"""Reference-free snapshots of private local samples (kelk decision 0006 idea).

``snapshot`` converts every sample in a folder and records the Markdown plus
reference-free signals: recall, reading order and duplicate-text rate against
the document's own text layer, structure counts, page statuses, warnings and
timing. ``score`` summarises a snapshot and, given a baseline snapshot, reports
what changed and fails on regressions.

Privacy rules:

* snapshots are written only outside any git repository (default: the user's
  data folder), so confidential output cannot be committed by accident;
* nothing is sent anywhere; conversions run with the default local options;
* printed reports use opaque file IDs unless ``show_names`` is set.
"""
from __future__ import annotations

import datetime as _dt
import difflib
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from . import expect as expect_module
from . import score as scoring

SNAPSHOT_FILE = "snapshot.json"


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


def ensure_private_location(out: Path, samples: Path) -> None:
    root = git_root(out)
    if root is not None:
        raise ValueError(f"Lab output must be outside any git repository (found {root}). "
                         "Choose a folder elsewhere, for example the default lab folder.")
    out_r, samples_r = Path(out).expanduser().resolve(), Path(samples).expanduser().resolve()
    if out_r == samples_r or out_r.is_relative_to(samples_r) or samples_r.is_relative_to(out_r):
        raise ValueError("Keep lab output and the samples folder apart.")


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


def snapshot(samples, out=None, *, label=None, recursive=True, options=None, progress=None) -> Path:
    """Convert every sample under ``samples`` into a new snapshot folder."""
    from ..api import SUPPORTED_EXTENSIONS, convert
    from ..errors import Doc2MdError

    samples = Path(samples).expanduser()
    if not samples.is_dir():
        raise ValueError(f"Samples folder not found: {samples}")
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(out).expanduser() if out else default_lab_dir() / f"{label or 'snapshot'}-{stamp}"
    ensure_private_location(out, samples)
    if out.exists() and any(out.iterdir()):
        raise ValueError(f"Snapshot folder is not empty: {out}")
    (out / "outputs").mkdir(parents=True, exist_ok=True)
    os.chmod(out, 0o700)

    candidates = samples.rglob("*") if recursive else samples.iterdir()
    files = sorted(p for p in candidates if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS)
    record = {"doc2md_snapshot": 1, "label": label, "created": stamp,
              "options": (options.to_dict() if options else None), "files": {}}
    from .. import __version__
    record["version"] = __version__
    for index, path in enumerate(files, 1):
        relative = path.relative_to(samples).as_posix()
        fid = file_id(relative)
        if progress:
            progress(index, len(files), fid)
        entry = {"name": relative}
        started = time.monotonic()
        try:
            result = convert(path, options)
        except Doc2MdError as error:
            entry.update(status="error", error=error.code, elapsed_s=round(time.monotonic() - started, 3))
        except Exception as error:  # a crash is a finding, not a reason to stop
            entry.update(status="crash", error=type(error).__name__,
                         elapsed_s=round(time.monotonic() - started, 3))
        else:
            reference = reference_text(path)
            entry.update(_signals(result, result.markdown, reference))
            (out / "outputs" / f"{fid}.md").write_text(result.markdown, encoding="utf-8")
            expect_file = path.with_name(path.name + ".expect.json")
            if expect_file.is_file():
                expect = json.loads(expect_file.read_text(encoding="utf-8"))
                entry["expect_failures"] = expect_module.evaluate(
                    expect, markdown=result.markdown, statuses=entry["pages"],
                    warnings=entry["warnings"], status=result.status, method=result.method,
                    reference=reference)
        record["files"][fid] = entry
    (out / SNAPSHOT_FILE).write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return out


def load(snapshot_dir) -> dict:
    path = Path(snapshot_dir).expanduser() / SNAPSHOT_FILE
    if not path.is_file():
        raise ValueError(f"Not a doc2md snapshot: {snapshot_dir}")
    return json.loads(path.read_text(encoding="utf-8"))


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
        "expect_failures": sum(len(f.get("expect_failures", [])) for f in converted),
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
            a_path = Path(old_dir).expanduser() / "outputs" / f"{fid}.md"
            b_path = Path(new_dir).expanduser() / "outputs" / f"{fid}.md"
            if a_path.is_file() and b_path.is_file():
                for line in difflib.unified_diff(a_path.read_text(encoding="utf-8").splitlines(),
                                                 b_path.read_text(encoding="utf-8").splitlines(),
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
