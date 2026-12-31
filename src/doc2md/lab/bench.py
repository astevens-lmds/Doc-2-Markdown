"""Large-record benchmark: synthetic big PDFs, timed through the real CLI.

``doc2md lab bench OUT`` writes synthetic PDFs (text, scanned, mixed) into a
new folder outside any git repository, converts each one with ``doc2md
convert`` in a child process and reports wall time, pages per second, peak
resident memory of the whole process tree (the CLI and its page workers),
peak disk use of the output and checkpoint folders, and the time to the first
progress line. Every document is invented: placeholder names, a synthetic
Bates prefix (``SYN``) and boilerplate visit notes. Nothing leaves the
machine.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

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
    out.mkdir(parents=True, exist_ok=True)
    target = out / (source.stem + ".md")
    environment = dict(os.environ if env is None else env)
    if data_dir is not None:
        environment["DOC2MD_DATA_DIR"] = str(data_dir)
    command = [sys.executable, "-m", "doc2md", "-v", "convert", str(source), "-o", str(target),
               "--overwrite", *extra]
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


def bench(out: Path, kinds=KINDS, pages=None, extra=(), dpi=200, reuse=False) -> list:
    """Build each synthetic PDF in ``out`` (unless it exists and ``reuse``) and time it."""
    from .snapshot import ensure_outside_repository, make_private_dirs
    out = Path(out).expanduser().resolve()
    ensure_outside_repository(out)
    make_private_dirs(out)
    pages = pages or {"text": 3000, "scanned": 300, "mixed": 1000}
    rows = []
    for kind in kinds:
        count = pages[kind] if isinstance(pages, dict) else int(pages)
        source = out / f"synthetic-{kind}-{count}.pdf"
        if not (reuse and source.is_file()):
            build(kind, count, source, dpi=dpi)
        data = out / f"data-{kind}"
        result = run_cli(source, out / f"out-{kind}", extra=extra, data_dir=data)
        result.update(kind=kind, pages=count, source_mb=round(source.stat().st_size / 2**20, 1),
                      pages_per_s=round(count / result["seconds"], 2) if result["seconds"] else None)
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
    rows = bench(folder, kinds, {k: int(v) for k, v in spec.items()} or None, reuse=True)
    print(format_rows(rows))
    print(json.dumps(rows, indent=1))
