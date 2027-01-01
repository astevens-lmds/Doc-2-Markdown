"""Data model shared by the orchestrator, the page engines and the checkpoints."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Protocol

from .. import __version__

# Bump the suffix whenever a page engine's output for the same input changes:
# checkpoints from another engine version are never reused.
ENGINE_FORMAT = 4
ENGINE_VERSION = f"{__version__}/pw{ENGINE_FORMAT}"
PAGE_STATUSES = ("ok", "blank", "failed", "skipped")
# The page warning every failed OCR attempt leaves (readers/pdf.py ``_page_text``).
OCR_FAILED = ": local OCR failed ("


def ocr_failed(warnings) -> bool:
    return any(OCR_FAILED in warning for warning in warnings)


@dataclass
class PageResult:
    """One page's converted body (without its ``[[PAGE_START]]`` marker).

    ``headers`` lists ``[offset, font_size]`` for every heading the fast path
    found: the ``#`` prefix is inserted at assembly time, once the heading
    sizes of the whole document are known (pymupdf4llm ranks heading levels
    over all parsed pages, so a window alone cannot know them).
    """

    number: int                      # 1-based, in the original document
    status: str                      # ok | blank | failed | skipped
    engine: str
    text: str = ""
    headers: list = field(default_factory=list)
    nonempty: bool = True            # body has visible text (fast-path validity rule)
    warnings: list = field(default_factory=list)
    kind: str = ""                   # legacy coarse kind: text | scan | faint | blank
    triage: str = ""                 # digital_clean | digital_complex | scan_standard | scan_hard | blank
    tier: str = ""                   # tier0 | tier1 | tier1_fallback | legacy
    bates: Optional[str] = None
    fallback: bool = False           # Tier 1 fell back to local OCR
    retry: bool = False              # OCR or Docling failed/fell back: redo on resume
    audit: dict = field(default_factory=dict)
    raw_ocr: Optional[str] = None    # worker only, cleared before checkpointing

    def to_json(self) -> dict:
        data = {"n": self.number, "s": self.status, "e": self.engine, "t": self.text, "k": self.kind}
        if self.audit:
            data["audit"] = self.audit
        if self.triage:
            data["tc"] = self.triage
        if self.tier:
            data["tr"] = self.tier
        if self.headers:
            data["h"] = self.headers
        if not self.nonempty:
            data["ne"] = False
        if self.warnings:
            data["w"] = self.warnings
        if self.bates:
            data["b"] = self.bates
        if self.fallback:
            data["fb"] = True
        if self.retry:
            data["r"] = True
        return data

    @classmethod
    def from_json(cls, data) -> "PageResult":
        if not isinstance(data, dict):
            raise ValueError("page")
        number, status, engine, text = data.get("n"), data.get("s"), data.get("e"), data.get("t")
        headers, warnings = data.get("h", []), data.get("w", [])
        if (type(number) is not int or number < 1 or status not in PAGE_STATUSES
                or not isinstance(engine, str) or not isinstance(text, str)
                or not isinstance(headers, list) or not isinstance(warnings, list)
                or not all(isinstance(w, str) for w in warnings)):
            raise ValueError("page")
        clean = []
        for item in headers:
            if (not isinstance(item, list) or len(item) != 2 or type(item[0]) is not int
                    or type(item[1]) is not int or not 0 <= item[0] <= len(text)):
                raise ValueError("page")
            clean.append(item)
        audit = data.get("audit", {})
        if not isinstance(audit, dict):
            raise ValueError("audit")
        bates = data.get("b")
        fallback = data.get("fb") is True
        return cls(number=number, status=status, engine=engine, text=text, headers=clean,
                   nonempty=data.get("ne", True) is not False, warnings=list(warnings),
                   kind=str(data.get("k", "")), triage=str(data.get("tc", "")),
                   tier=str(data.get("tr", "")), bates=bates if isinstance(bates, str) else None,
                   fallback=fallback, audit=audit,
                   # Checkpoints written before the flag existed still record the OCR error.
                   retry=data.get("r") is True or fallback or ocr_failed(warnings))


@dataclass
class WindowContext:
    """Everything a page engine needs, picklable for worker processes."""

    path: str                        # the private copy of the PDF or image
    source_kind: str = "pdf"         # pdf | image
    force_ocr: bool = False
    tables: str = "auto"             # auto | pdfplumber | tabula | off
    detect_headers: bool = True
    ocr_engine: str = "auto"         # auto | docling | tesseract
    models_dir: str = ""             # resolved Docling artifacts path (inherited by workers)
    kinds: dict = field(default_factory=dict)       # page number -> legacy kind
    triages: dict = field(default_factory=dict)     # page number -> Phase 3b triage class
    keep_pleading_numbers: bool = False
    strip_repeated_headers_footers: bool = False
    bates_prefix: str = ""
    untrusted: set = field(default_factory=set)
    mixed_orientations: set = field(default_factory=set)
    preflight: dict = field(default_factory=dict)   # page number -> (text, error) from blank-back OCR


@dataclass
class WindowOutput:
    pages: list                      # [PageResult]
    warnings: list = field(default_factory=list)    # window-level (table pass), shown once
    fast_path_ok: bool = True        # False: the fast path could not handle this window
    fallback_pages: list = field(default_factory=list)
    fallback_reason: str = ""


class PageEngine(Protocol):
    """A page-level engine. 3b/3c register Docling and Granite Docling here."""

    name: str

    def run_window(self, ctx: WindowContext, pages: list, check_cancel, page_done) -> WindowOutput:
        """Convert ``pages`` (1-based numbers, consecutive) and return one
        :class:`PageResult` per page, in order. Call ``check_cancel()``
        between pages (it raises when cancelled) and ``page_done(n)`` after
        each page."""
        ...
