"""Progress events and cooperative cancellation."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class ProgressEvent:
    """``current`` of ``total`` steps. ``phase`` names the page-window engine's
    step: ``classify`` (page triage), ``estimate`` (one event with the
    preflight estimate in ``message``) or ``extract`` (pages converted);
    empty for the whole-document readers."""

    current: int
    total: int
    message: str
    phase: str = ""

    @property
    def fraction(self) -> float:
        return min(1.0, self.current / self.total) if self.total else 0.0


class CancelToken:
    """Thread-safe, cooperative cancellation with an optional deadline.

    The PDF reader checks the token between pages and between AI chunks (page
    workers stop within about a second), and
    :func:`doc2md.convert` checks it before and after the reader runs. A single
    blocking call (one Tesseract page, one HTTP request) is not interrupted.
    """

    def __init__(self, timeout: Optional[float] = None):
        self._event = threading.Event()
        self._deadline = time.monotonic() + timeout if timeout else None

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set() or (self._deadline is not None and time.monotonic() >= self._deadline)

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            from .errors import Cancelled
            raise Cancelled("Conversion cancelled")
