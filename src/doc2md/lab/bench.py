"""Large-record benchmark: synthetic big PDFs, timed through the real CLI.

``doc2md lab bench OUT`` creates a fresh private run folder inside ``OUT``
(``OUT/bench-<time>-<random>``, which must be outside any git repository),
writes synthetic PDFs (text, scanned, mixed) there, converts each one with ``doc2md
convert`` in a child process and reports wall time, pages per second, peak
resident memory of the whole process tree (the CLI and its page workers),
peak disk use of the output and checkpoint folders, and the time to the first
progress line. Every document is invented: placeholder names, a synthetic
Bates prefix (``SYN``) and boilerplate visit notes. Nothing leaves the
machine, and no file that existed before the run is ever written: every
output goes into the new run folder. ``reuse`` reads existing synthetic PDFs
from ``OUT`` (regular, single-link files only) without changing them.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from .. import _safe_files as fs

KINDS = ("text", "scanned", "mixed")
_LINES = [
    "Patient: Jordan Placeholder    DOB: 01/01/1970    MRN: SYN-0000",
    "Visit note. The patient reports intermittent lower back pain since the incident.",
    "Vital signs stable. Blood pressure 120/80, pulse 72, temperature 98.6 F.",
    "Assessment: lumbar strain, improving. Continue home exercise programme.",
    "Plan: physical therapy twice weekly, follow up in four weeks, ibuprofen as needed.",
    "Medications reviewed. No known drug allergies. Tobacco use denied.",
]


def _text_page(doc, number, bates_prefix="SYN"):
    page = doc.new_page(width=612, height=792)
    y = 72
    if number % 10 == 1:
        page.insert_text((72, y), f"Encounter {number // 10 + 1}: Outpatient Clinic", fontsize=18)
        y += 34
    page.insert_text((72, y), "Progress Note", fontsize=14)
    y += 26
    for row in range(38):
        page.insert_text((72, y), f"{_LINES[(row + number) % len(_LINES)]} ({number}.{row})", fontsize=9)
        y += 16
    page.insert_text((430, 770), f"{bates_prefix}{number:07d}", fontsize=9)
    return page


def _scanned_page(doc, number, scratch, dpi):
    import pymupdf
    source = _text_page(scratch, number)
    pix = source.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    page = doc.new_page(width=612, height=792)
    page.insert_image(page.rect, stream=pix.tobytes("jpeg", jpg_quality=70))
    return page


def build(kind: str, pages: int, path: Path, dpi: int = 200) -> Path:
    """Write a synthetic ``kind`` PDF of ``pages`` pages at ``path``."""
    import pymupdf
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    with pymupdf.open() as doc, pymupdf.open() as scratch:
        for number in range(1, pages + 1):
            scanned = kind == "scanned" or (kind == "mixed" and number % 5 == 0)
            if scanned:
                _scanned_page(doc, number, scratch, dpi)
            else:
                _text_page(doc, number)
        if fs.WINDOWS:
            # Elevated Windows processes can otherwise create fixtures owned by
            # Administrators, which --reuse correctly refuses as foreign files.
            from types import SimpleNamespace
            fd = fs.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w+b") as stream:
                # PyMuPDF treats a file with .name as a path and reopens it.
                sink = SimpleNamespace(write=stream.write, seek=stream.seek,
                                       tell=stream.tell, truncate=stream.truncate)
                doc.save(sink, garbage=3, deflate=True)
        else:
            doc.save(path, garbage=3, deflate=True)
    return path


def _tree_rss(process):
    import psutil
    total = 0
    try:
        members = [process, *process.children(recursive=True)]
    except psutil.Error:
        return 0
    for member in members:
        try:
            total += member.memory_info().rss
        except psutil.Error:
            continue
    return total


def _disk(paths):
    total = 0
    for root in paths:
        root = Path(root)
        if not root.exists():
            continue
        for folder, _, names in os.walk(root):
            for name in names:
                try:
                    total += os.lstat(os.path.join(folder, name)).st_size
                except OSError:
                    pass
    return total


def run_cli(source: Path, out: Path, extra=(), data_dir: Path | None = None, env=None) -> dict:
    """Convert ``source`` with the CLI in a child process and measure it."""
    import psutil
    fs.mkdir(out, 0o700)  # a new folder: the conversion never meets an existing file
    target = out / (source.stem + ".md")
    environment = dict(os.environ if env is None else env)
    if data_dir is not None:
        environment["DOC2MD_DATA_DIR"] = str(data_dir)
    command = [sys.executable, "-m", "doc2md", "-v", "convert", str(source), "-o", str(target), *extra]
    started = time.monotonic()
    child = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=environment)
    process = psutil.Process(child.pid)
    peak = {"rss": 0, "disk": 0}
    first = {}
    done = threading.Event()

    def sample():
        watched = [out] + ([data_dir] if data_dir is not None else [])
        while not done.is_set():
            peak["rss"] = max(peak["rss"], _tree_rss(process))
            peak["disk"] = max(peak["disk"], _disk(watched))
            done.wait(0.2)

    def read_errors():
        for raw in child.stderr:
            line = raw.decode("utf-8", "replace")
            if "progress" not in first and re.match(r"\[\d+/\d+\]", line) and not line.startswith("[0/"):
                first["progress"] = time.monotonic() - started
            first.setdefault("lines", []).append(line.rstrip())

    sampler = threading.Thread(target=sample, daemon=True)
    reader = threading.Thread(target=read_errors, daemon=True)
    sampler.start()
    reader.start()
    code = child.wait()
    elapsed = time.monotonic() - started
    done.set()
    sampler.join()
    reader.join()
    tail = [line for line in first.get("lines", []) if not re.match(r"\[\d+/\d+\]", line)][-5:]
    return dict(exit_code=code, seconds=round(elapsed, 2), peak_rss_mb=round(peak["rss"] / 2**20, 1),
                peak_disk_mb=round(peak["disk"] / 2**20, 1),
                first_progress_s=round(first["progress"], 2) if "progress" in first else None,
                output_mb=round(_disk([out]) / 2**20, 2), stderr_tail=tail)


def new_run_folder(out: Path) -> Path:
    """Create ``out`` (0700) if needed and a fresh, exclusive 0700 run folder inside it."""
    from .snapshot import ensure_outside_repository, make_private_dirs
    out = Path(out).expanduser().resolve()
    ensure_outside_repository(out)
    make_private_dirs(out)
    if not stat.S_ISDIR(os.lstat(out).st_mode):
        raise ValueError(f"Not a folder: {out}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    while True:
        folder = out / f"bench-{stamp}-{secrets.token_hex(3)}"
        try:
            fs.mkdir(folder, 0o700)
            return folder
        except FileExistsError:
            continue


def reusable_fixture(path: Path) -> Path:
    """An existing synthetic PDF to read: a regular, single-link file of ours, never a link."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise ValueError(f"--reuse: {path.name} not found in the output folder") from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not fs.owned(path, info):
        raise ValueError(f"--reuse: {path.name} must be a regular, single-link file you own")
    return path


def bench(out: Path, kinds=KINDS, pages=None, extra=(), dpi=200, reuse=False) -> list:
    """Build each synthetic PDF in a fresh run folder inside ``out`` and time it.

    With ``reuse`` the PDFs are read from ``out`` itself (validated, never written).
    Each row's ``folder`` is the run folder.
    """
    pages = pages or {"text": 3000, "scanned": 300, "mixed": 1000}
    counts = {kind: pages[kind] if isinstance(pages, dict) else int(pages) for kind in kinds}
    out = Path(out).expanduser().resolve()
    sources = {kind: reusable_fixture(out / f"synthetic-{kind}-{counts[kind]}.pdf") for kind in kinds} if reuse else {}
    folder = new_run_folder(out)
    rows = []
    for kind in kinds:
        count = counts[kind]
        source = sources.get(kind)
        if source is None:
            source = build(kind, count, folder / f"synthetic-{kind}-{count}.pdf", dpi=dpi)
        data = folder / f"data-{kind}"
        fs.mkdir(data, 0o700)
        result = run_cli(source, folder / f"out-{kind}", extra=extra, data_dir=data)
        result.update(kind=kind, pages=count, source_mb=round(source.stat().st_size / 2**20, 1),
                      pages_per_s=round(count / result["seconds"], 2) if result["seconds"] else None,
                      folder=str(folder))
        rows.append(result)
    return rows


def format_rows(rows) -> str:
    header = f"{'kind':<8} {'pages':>6} {'src MB':>7} {'time s':>8} {'pages/s':>8} {'peak RSS MB':>12} " \
             f"{'peak disk MB':>12} {'1st progress s':>15} exit"
    lines = [header]
    for r in rows:
        lines.append(f"{r['kind']:<8} {r['pages']:>6} {r['source_mb']:>7} {r['seconds']:>8} {r['pages_per_s']:>8} "
                     f"{r['peak_rss_mb']:>12} {r['peak_disk_mb']:>12} {str(r['first_progress_s']):>15} "
                     f"{r['exit_code']}")
    return "\n".join(lines)


if __name__ == "__main__":  # python -m doc2md.lab.bench OUT [kind=pages ...]
    folder = Path(sys.argv[1])
    spec = dict(arg.split("=") for arg in sys.argv[2:] if "=" in arg)
    kinds = tuple(spec) or KINDS
    rows = bench(folder, kinds, {k: int(v) for k, v in spec.items()} or None)
    print(format_rows(rows))
    print(json.dumps(rows, indent=1))
