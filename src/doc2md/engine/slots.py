"""Cross-process CPU and Docling slots: machine-wide caps on busy page workers.

A slot is a kernel lock (flock or LockFileEx) on one of ``count`` files in a private
folder (:func:`shared_slots`: one folder in the data directory, shared by the CLI,
MCP and the web app; processes with different ``DOC2MD_DATA_DIR`` values have
separate budgets, and concurrent jobs started with different counts share the
largest).

Docling workers use a dedicated machine-wide slot pool (``docling-slots``) in
addition to the generic CPU slot pool (``page-slots``), so concurrent CLI, MCP,
and web jobs can never exceed the RAM-safe Docling worker cap:

* Generic workers (``docling=False``): ``max(1, min(cores - reserve, total_ram // 4 GiB))``
* Docling workers (``docling=True``):
  ``max(1, min(4, max(1, cores - reserve), max(1, (total_ram - 4 GiB) // 6 GiB)))``
  which yields **1 on 8 GB, 2 on 16 GB, 3 on 24 GB, and 4 on 32 GB or more**
  (for machines with at least 6 CPU cores; bounded by ``cores - reserve`` on smaller CPUs).

A page-worker pool reserves its slots before it spawns (acquiring Docling slots
before generic slots so lock ordering is strictly acyclic and deadlock-free),
and an in-process conversion takes a slot per window. The OS releases a slot
when its holder exits, even on SIGKILL.
"""
from __future__ import annotations

import logging
import math
import os
import time
from pathlib import Path
from typing import Optional

from .. import _safe_files as fs

_NOFOLLOW = fs.NOFOLLOW
_LOGGER = logging.getLogger(__name__)
_MIN_MEMORY_GB = 0.5
_MAX_MEMORY_GB = 4096.0
_CLIP_LOGGED: set[tuple[str, int, int]] = set()


# Docling memory budgeting constants (CPU mode: Heron layout + TableFormer + page buffers):
# Each Docling worker uses ~3.5–4.0 GB physical footprint on CPU; reserving 4 GiB
# for the OS and allocating 6 GiB per worker keeps peak tree memory safely under
# 10 GB on a 16 GB Mac (2 workers -> ~7.5 GB) and allows 1/2/3/4 on 8/16/24/32+ GB.
DOCLING_OS_RESERVE_GB = 4
DOCLING_PER_WORKER_GB = 6
DOCLING_MAX_DEFAULT_WORKERS = 4


def clip_docling_workers(requested: int, *, source: str = "DOC2MD_PAGE_WORKERS") -> int:
    """Cap a requested worker count to the RAM-safe Docling worker limit; log once if clipped."""
    requested = max(1, int(requested))
    cap = _docling_memory_workers()
    if requested > cap:
        key = (source, requested, cap)
        if key not in _CLIP_LOGGED:
            _CLIP_LOGGED.add(key)
            gb = detected_memory_gb()
            mem_note = f" on {gb:.0f} GiB RAM" if gb is not None else ""
            _LOGGER.warning(
                "Clipping %s=%d to %d Docling worker%s%s (~4 GB per Docling worker)",
                source, requested, cap, "s" if cap != 1 else "", mem_note,
            )
        return cap
    return requested


def default_workers(reserve: int = 2, *, docling: bool = False) -> int:
    """Page workers by default. ``DOC2MD_PAGE_WORKERS`` overrides, clipped to the RAM-safe
    Docling cap when ``docling=True``. At least 1.

    Without Docling (``docling=False``):
        ``max(1, min(cores - reserve, total_ram // 4 GiB))`` (4 on a 16 GB Mac).

    With Docling active (``docling=True``):
        ``max(1, min(4, max(1, cores - reserve), max(1, (total_ram - 4 GiB) // 6 GiB)))``
        (1 on 8 GB, 2 on 16 GB, 3 on 24 GB, 4 on 32+ GB).
    """
    value = os.environ.get("DOC2MD_PAGE_WORKERS")
    if value:
        try:
            requested = max(1, int(value))
        except ValueError:
            requested = None
        if requested is not None:
            return clip_docling_workers(requested, source="DOC2MD_PAGE_WORKERS") if docling else requested
    cores = os.cpu_count() or 2
    if docling:
        cpu_cap = max(1, cores - reserve)
        mem_cap = _docling_memory_workers()
        return max(1, min(DOCLING_MAX_DEFAULT_WORKERS, cpu_cap, mem_cap))
    return max(1, min(cores - reserve, _memory_workers()))


def detected_memory_gb() -> Optional[float]:
    """Detected physical RAM in GiB, or ``DOC2MD_MEMORY_GB`` when overridden (e.g. testing 16 GiB Macs)."""
    override = os.environ.get("DOC2MD_MEMORY_GB")
    if override is not None and override.strip() != "":
        try:
            gb = float(override)
        except ValueError:
            gb = None
        if gb is not None and math.isfinite(gb) and _MIN_MEMORY_GB <= gb <= _MAX_MEMORY_GB:
            return gb
        _LOGGER.warning(
            "Ignoring invalid DOC2MD_MEMORY_GB=%r (expected finite number between %.1f and %.0f)",
            override, _MIN_MEMORY_GB, _MAX_MEMORY_GB,
        )
    try:
        import psutil
        total = round(psutil.virtual_memory().total / (1 << 30), 2)
        return total if math.isfinite(total) and total > 0 else None
    except Exception:
        return None


def _memory_workers() -> int:
    gb = detected_memory_gb()
    if gb is None or not math.isfinite(gb) or gb <= 0:
        return 1 << 16   # unknown: cores decide
    return max(1, int(gb // 4))


def _docling_memory_workers() -> int:
    gb = detected_memory_gb()
    if gb is None or not math.isfinite(gb) or gb <= 0:
        return 2   # conservative default when memory size is unknown
    usable = gb - DOCLING_OS_RESERVE_GB
    if usable <= 0:
        return 1
    return max(1, int(usable // DOCLING_PER_WORKER_GB))


def shared_slots(count=None, *, docling_count=None) -> "SlotPool":
    """The machine-wide slot pool every front end shares (CLI, MCP and web): one folder
    in the data directory, so concurrent conversions draw on one generic CPU budget and
    one dedicated Docling memory budget."""
    from ..config import DATA_DIR
    base = Path(DATA_DIR)
    generic = count if count is not None else default_workers(docling=False)
    docling_budget = docling_count if docling_count is not None else default_workers(docling=True)
    return SlotPool(
        base / "page-slots",
        generic,
        docling_folder=base / "docling-slots",
        docling_count=docling_budget,
    )


class SlotPool:
    def __init__(self, folder, count: int, *, docling_folder=None, docling_count: Optional[int] = None):
        self.folder, self.count = str(folder), max(1, int(count))
        self.docling_folder = str(docling_folder) if docling_folder is not None else None
        self.docling_count = max(1, int(docling_count)) if docling_count is not None else self.count

    @staticmethod
    def _ensure_dir(folder: str):
        path = Path(folder)
        fs.makedirs(path)
        info = path.lstat()
        with fs.pin(path) as ref:
            safe = not fs.linked(path) and fs.private(ref, info)
        if not safe:
            raise PermissionError("Slot folder must be private"
                                  + (f" ({path}). {fs.PRIVATE_FOLDER_HINT}" if fs.WINDOWS else ""))

    def _ensure(self):
        self._ensure_dir(self.folder)

    @classmethod
    def _acquire_one(cls, folder: str, count: int, cancelled=lambda: False, poll=0.05):
        cls._ensure_dir(folder)
        while True:
            for index in range(count):
                fd = fs.open(os.path.join(folder, f"slot-{index}"),
                             os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)
                try:
                    fs.lock(fd, wait=False)
                    return fd
                except OSError as exc:
                    fs.close(fd)
                    if fs.WINDOWS and not isinstance(exc, BlockingIOError):
                        raise
            if cancelled():
                return None
            time.sleep(poll)

    @classmethod
    def _reserve_from(cls, folder: str, count: int, wanted: int, cancelled=lambda: False) -> list:
        wanted = max(1, min(int(wanted), count))
        first = cls._acquire_one(folder, count, cancelled)
        if first is None:
            return []
        held = [first]
        for index in range(count):
            if len(held) >= wanted:
                break
            fd = fs.open(os.path.join(folder, f"slot-{index}"), os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)
            try:
                fs.lock(fd, wait=False)
                held.append(fd)
            except OSError as exc:
                fs.close(fd)   # held by another conversion (or by us already)
                if fs.WINDOWS and not isinstance(exc, BlockingIOError):
                    for other in held:
                        fs.close(other)
                    raise
        return held

    def acquire(self, cancelled=lambda: False, poll=0.05, *, docling: bool = False):
        """Block until a slot is free; return its handle (or None if cancelled).

        When ``docling=True`` and a Docling slot pool is configured, acquires
        one Docling slot first and then one generic slot (acyclic lock order).
        """
        if docling and self.docling_folder is not None:
            d_fd = self._acquire_one(self.docling_folder, self.docling_count, cancelled, poll)
            if d_fd is None:
                return None
            g_fd = self._acquire_one(self.folder, self.count, cancelled, poll)
            if g_fd is None:
                fs.close(d_fd)
                return None
            return (d_fd, g_fd)
        return self._acquire_one(self.folder, self.count, cancelled, poll)

    def reserve(self, wanted: int, cancelled=lambda: False, *, docling: bool = False) -> list:
        """Wait for one slot, then take up to ``wanted`` in all without waiting.

        A page-worker pool reserves its budget before it spawns, so the worker
        processes alive across all conversions never exceed the slot count
        (or the Docling memory budget when ``docling=True``).
        Returns the held handles ([] if cancelled while waiting).
        """
        if docling and self.docling_folder is not None:
            d_held = self._reserve_from(self.docling_folder, self.docling_count, wanted, cancelled)
            if not d_held:
                return []
            g_held = self._reserve_from(self.folder, self.count, len(d_held), cancelled)
            if not g_held:
                for fd in d_held:
                    fs.close(fd)
                return []
            # Release any extra Docling slots that could not be paired with generic slots.
            for fd in d_held[len(g_held):]:
                fs.close(fd)
            return list(zip(d_held[:len(g_held)], g_held))
        return self._reserve_from(self.folder, self.count, wanted, cancelled)

    @staticmethod
    def release(slot):
        if slot is None:
            return
        if isinstance(slot, (tuple, list)):
            for fd in slot:
                if fd is not None:
                    try:
                        fs.close(fd)
                    except OSError:
                        pass
        else:
            try:
                fs.close(slot)
            except OSError:
                pass
