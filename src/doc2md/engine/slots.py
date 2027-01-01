"""Cross-process CPU slots: a machine-wide cap on busy page workers.

A slot is an advisory ``flock`` on one of ``count`` files in a private
folder (:func:`shared_slots`: one folder in the data directory, shared by the CLI,
MCP and the web app; processes with different ``DOC2MD_DATA_DIR`` values have
separate budgets, and concurrent jobs started with different counts share the
largest).
A page-worker pool reserves its slots before it spawns, sized to what is
free, and an in-process conversion takes a slot per window, so the page
workers alive and busy across all conversions never exceed ``count``. The
OS releases a slot when its holder exits, even on SIGKILL.
"""
from __future__ import annotations

import logging
import math
import os
import time
from pathlib import Path

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_LOGGER = logging.getLogger(__name__)
_MIN_MEMORY_GB = 0.5
_MAX_MEMORY_GB = 4096.0


# Docling memory budgeting constants (models + PyTorch runtime + page buffers):
# Each Docling worker holds Heron layout + TableFormer (~1.5–2 GB RSS) plus
# rendered page buffers and MPS unified memory headroom.
DOCLING_OS_RESERVE_GB = 4
DOCLING_PER_WORKER_GB = 6
DOCLING_MAX_DEFAULT_WORKERS = 4


def default_workers(reserve: int = 2, *, docling: bool = False) -> int:
    """Page workers by default. ``DOC2MD_PAGE_WORKERS`` always overrides. At least 1.

    Without Docling (``docling=False``):
        ``max(1, min(cores - reserve, total_ram // 4 GiB))`` (4 on a 16 GB Mac).

    With Docling active (``docling=True``):
        Models cost ~1.5–2 GB per worker process, plus page-image and MPS
        headroom, so workers are lowered via:
        ``max(1, min(4, (cores - reserve) // 2, (total_ram - 4 GiB) // 6 GiB))``
        (1 on 8 GB, 2 on 16 GB, 3 on 24 GB, 4 on 32+ GB).
    """
    value = os.environ.get("DOC2MD_PAGE_WORKERS")
    if value:
        try:
            return max(1, int(value))
        except ValueError:
            pass
    cores = os.cpu_count() or 2
    if docling:
        cpu_cap = max(1, (cores - reserve) // 2)
        mem_cap = _docling_memory_workers()
        return max(1, min(DOCLING_MAX_DEFAULT_WORKERS, cpu_cap, mem_cap))
    return max(1, min(cores - reserve, _memory_workers()))


def detected_memory_gb() -> float | None:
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
    try:
        import psutil
        total = psutil.virtual_memory().total
    except Exception:
        return 2   # conservative default when memory size is unknown
    usable = total - (DOCLING_OS_RESERVE_GB << 30)
    if usable <= 0:
        return 1
    return max(1, int(usable // (DOCLING_PER_WORKER_GB << 30)))


def shared_slots(count=None) -> "SlotPool":
    """The machine-wide slot pool every front end shares (CLI, MCP and web): one folder
    in the data directory, so concurrent conversions draw on one worker budget."""
    from ..config import DATA_DIR
    return SlotPool(Path(DATA_DIR) / "page-slots", count or default_workers())


class SlotPool:
    def __init__(self, folder, count: int):
        self.folder, self.count = str(folder), max(1, int(count))

    def _ensure(self):
        path = Path(self.folder)
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
        if (path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise PermissionError("Slot folder must be private")

    def acquire(self, cancelled=lambda: False, poll=0.05):
        """Block until a slot is free; return its descriptor (or None if cancelled)."""
        import fcntl
        self._ensure()
        while True:
            for index in range(self.count):
                fd = os.open(os.path.join(self.folder, f"slot-{index}"),
                             os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return fd
                except OSError:
                    os.close(fd)
            if cancelled():
                return None
            time.sleep(poll)

    def reserve(self, wanted: int, cancelled=lambda: False) -> list:
        """Wait for one slot, then take up to ``wanted`` in all without waiting.

        A page-worker pool reserves its budget before it spawns, so the worker
        processes alive across all conversions never exceed the slot count.
        Returns the held descriptors ([] if cancelled while waiting).
        """
        import fcntl
        first = self.acquire(cancelled)
        if first is None:
            return []
        held = [first]
        for index in range(self.count):
            if len(held) >= wanted:
                break
            fd = os.open(os.path.join(self.folder, f"slot-{index}"), os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(fd)
            except OSError:
                os.close(fd)   # held by another conversion (or by us already)
        return held

    @staticmethod
    def release(fd):
        if fd is not None:
            os.close(fd)
