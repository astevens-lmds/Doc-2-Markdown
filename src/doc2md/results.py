"""Typed conversion results."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal, Optional

TESSERACT_HELP = "Install Tesseract OCR with English language data and add it to PATH."

PageStatus = Literal["ok", "blank", "failed", "skipped"]


def trust_summary_for_pages(pages) -> dict:
    """Aggregate per-page trust counts and validated Bates ranges for a document."""
    from .engine.pdf_engines import bates_ranges

    pages = list(pages)
    totals = {key: sum(getattr(p, key, 0) for p in pages)
              for key in ("source_chars", "lost_chars", "lost_digits", "pleading_numbers_removed", "running_lines_removed")}
    selected = [p for p in pages if getattr(p, "status", None) != "skipped"]
    labeled = [p for p in selected if getattr(p, "bates", None)]
    return dict(**totals, lost_ratio=totals["lost_chars"] / max(1, totals["source_chars"]),
                pages_with_loss=sum(bool(getattr(p, "lost_chars", 0)) for p in pages),
                bates_ranges=bates_ranges(p.bates[0] for p in labeled),
                pages_with_bates=len(labeled), bates_total_pages=len(selected),
                bates_range_incomplete=bool(labeled and (not selected[0].bates or not selected[-1].bates)),
                first_bates=labeled[0].bates[0] if labeled else None,
                last_bates=labeled[-1].bates[-1] if labeled else None)


@dataclass(frozen=True)
class PageReport:
    number: int                     # 1-based
    status: PageStatus              # ok | blank | failed | skipped (outside a requested page range)
    triage: Optional[str] = None    # digital_clean | digital_complex | scan_standard | scan_hard | blank
    engine: Optional[str] = None    # pymupdf4llm | docling | pymupdf
    fallback: bool = False          # True when Tier 1 fell back to local OCR
    source_chars: int = 0
    lost_chars: int = 0
    lost_ratio: float = 0
    pleading_numbers_removed: int = 0
    running_lines_removed: int = 0
    bates: list = field(default_factory=list)
    needs_review: bool = False
    reasons: list = field(default_factory=list)
    reason_codes: list = field(default_factory=list)
    lost_digits: int = 0

    def review(self):
        return {key: value for key, value in asdict(self).items()
                if key not in ("number", "status", "triage", "engine", "fallback")}


@dataclass(frozen=True)
class SourceInfo:
    path: str
    name: str
    format: str            # extension without the dot: pdf, docx, ...
    size_bytes: int
    sha256: str
    page_count: Optional[int] = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    estimated: bool = False
    cost_usd: float = 0.0
    provider: Optional[str] = None
    model: Optional[str] = None


class TextBody:
    """Markdown held in memory (non-PDF formats and the whole-document readers)."""

    def __init__(self, text: str):
        self._text = text

    def text(self) -> str:
        return self._text

    @property
    def chars(self) -> int:
        return len(self._text)

    def iter_markdown(self, volume=None, volumes=0):
        if self._text:
            yield self._text

    def write(self, stream, volume=None, volumes=0) -> int:
        stream.write(self._text.encode("utf-8"))
        return len(self._text)

    def write_with_page_map(self, stream, volume=None, volumes=0):
        return self.write(stream, volume, volumes), None

    def segments(self, pages_per_segment: int = 100):
        yield 0, 0, self._text

    def release(self):
        pass


def outcome(ok: int, failed: int) -> str:
    """``failed`` (pages failed, none converted), ``partial`` (some failed) or ``ok``."""
    if failed and not ok:
        return "failed"
    return "partial" if failed else "ok"


def ranges(numbers) -> str:
    """[1, 2, 3, 5] -> '1–3, 5'."""
    numbers, parts = sorted(numbers), []
    for n in numbers:
        if parts and n == parts[-1][1] + 1:
            parts[-1][1] = n
        else:
            parts.append([n, n])
    return ", ".join(f"{a}" if a == b else f"{a}–{b}" for a, b in parts)


@dataclass(frozen=True, init=False)
class ConversionResult:
    """The outcome of :func:`doc2md.convert`.

    ``markdown`` is assembled on demand. For PDFs converted by the page-window
    engine the page texts stay in private checkpoints on disk: use
    :meth:`write_markdown` or :meth:`iter_markdown` to stream them, and
    :meth:`release` once the result has been published.
    """

    source: SourceInfo
    pages: tuple = ()      # tuple[PageReport, ...]; empty for unpaginated formats
    warnings: tuple = ()   # tuple[str, ...]
    method: str = ""
    usage: Usage = field(default_factory=Usage)
    elapsed_s: float = 0.0
    body: object = field(default=None, repr=False, compare=False)

    def __init__(self, markdown: Optional[str] = None, source: Optional[SourceInfo] = None, pages=(),
                 warnings=(), method="", usage: Optional[Usage] = None, elapsed_s=0.0, body=None):
        if markdown is not None or body is None:
            body = TextBody(markdown or "")
        for name, value in (("source", source), ("pages", tuple(pages)), ("warnings", tuple(warnings)),
                            ("method", method), ("usage", usage or Usage()), ("elapsed_s", elapsed_s),
                            ("body", body)):
            object.__setattr__(self, name, value)

    @property
    def markdown(self) -> str:
        return self.body.text()

    @property
    def markdown_chars(self) -> int:
        return self.body.chars

    def iter_markdown(self):
        return self.body.iter_markdown()

    def write_markdown(self, stream) -> int:
        """Write the Markdown as UTF-8 to a binary stream; return characters written."""
        return self.body.write(stream)

    def write_markdown_with_map(self, stream):
        """Write UTF-8 Markdown and return ``(chars, page_map_entries or None)``."""
        if hasattr(self.body, "write_with_page_map"):
            return self.body.write_with_page_map(stream)
        return self.body.write(stream), None

    def release(self) -> None:
        """Delete page checkpoints behind this result (after publishing it)."""
        self.body.release()

    @property
    def status(self) -> str:
        """``partial`` when any page failed, otherwise ``ok``."""
        return "partial" if self.failed_pages else "ok"

    @property
    def failed_pages(self) -> list:
        return [p.number for p in self.pages if p.status == "failed"]

    @property
    def blank_pages(self) -> list:
        return [p.number for p in self.pages if p.status == "blank"]

    @property
    def skipped_pages(self) -> list:
        return [p.number for p in self.pages if p.status == "skipped"]

    def page_counts(self) -> dict:
        counts = {"ok": 0, "blank": 0, "failed": 0, "skipped": 0}
        for page in self.pages:
            counts[page.status] += 1
        return counts

    @property
    def outcome(self) -> str:
        """What the CLI, MCP and web app report: ``failed`` when pages failed and
        none produced text, ``partial`` when some pages failed, otherwise ``ok``.
        (:attr:`status` keeps its v3.0 meaning, ``partial`` for any failure.)"""
        counts = self.page_counts()
        return outcome(counts["ok"], counts["failed"])

    def all_failed(self):
        """:class:`AllPagesFailed` for this result, with its page accounting."""
        from .errors import AllPagesFailed
        failed = self.failed_pages
        advice = "Nothing was written; review the original (is OCR installed?)."
        if TESSERACT_HELP in self.warnings:
            advice = "Nothing was written. " + TESSERACT_HELP
        return AllPagesFailed(f"No page could be converted: pages {ranges(failed)} failed. {advice}",
                              dict(failed_pages=failed, failed_ranges=ranges(failed),
                                   page_counts=self.page_counts(), trust_summary=self.trust_summary()))

    def accounting(self) -> str:
        """One line that accounts for every page, failed ranges collapsed."""
        if not self.pages:
            return ""
        counts = self.page_counts()
        line = (f"{len(self.pages)} pages: ok {counts['ok']}, blank {counts['blank']}, "
                f"failed {counts['failed']}, skipped {counts['skipped']}")
        if counts["failed"]:
            line += f" (failed: {ranges(self.failed_pages)})"
        return line

    def trust_summary(self) -> dict:
        return trust_summary_for_pages(self.pages)

    def to_dict(self, include_markdown: bool = True) -> dict:
        pages_data = []
        for p in self.pages:
            item = {"number": p.number, "status": p.status}
            if p.triage:
                item["triage"] = p.triage
            if p.engine:
                item["engine"] = p.engine
            if p.fallback:
                item["fallback"] = True
            item.update(p.review())
            pages_data.append(item)
        data = {"source": asdict(self.source) if self.source else None,
                "trust_summary": self.trust_summary(), "pages": pages_data, "warnings": list(self.warnings),
                "method": self.method, "usage": asdict(self.usage), "elapsed_s": self.elapsed_s,
                "status": self.status, "page_counts": self.page_counts(),
                "failed_ranges": ranges(self.failed_pages)}
        if any(p.triage for p in self.pages):
            triage_counts = {}
            for p in self.pages:
                if p.triage:
                    triage_counts[p.triage] = triage_counts.get(p.triage, 0) + 1
            data["triage_counts"] = triage_counts
        if include_markdown:
            data["markdown"] = self.markdown
        else:
            data["markdown_chars"] = self.markdown_chars
        return data


@dataclass(frozen=True)
class PageInfo:
    number: int
    chars: int
    images: int
    kind: str              # legacy coarse kind: text | scan | faint | blank
    triage: str = ""       # digital_clean | digital_complex | scan_standard | scan_hard | blank
    scan_table: bool = False


@dataclass(frozen=True)
class InspectReport:
    source: SourceInfo
    supported: bool
    encrypted: bool = False
    pages: tuple = ()      # tuple[PageInfo, ...]
    metadata: dict = field(default_factory=dict)
    warnings: tuple = ()

    def triage_counts(self) -> dict:
        from .engine.triage import TRIAGE_CLASSES
        counts = {cls: 0 for cls in TRIAGE_CLASSES}
        for p in self.pages:
            cls = p.triage or (
                "blank" if p.kind == "blank"
                else "scan_hard" if p.kind == "faint"
                else "scan_standard" if p.kind == "scan"
                else "digital_clean"
            )
            counts[cls] = counts.get(cls, 0) + 1
        return counts

    def estimate(self, workers: Optional[int] = None, window_pages: int = 32, *, min_parallel_windows=3) -> dict:
        """Preflight estimate for a long job: page mix and expected time.

        ``workers`` is the cap; the estimate uses what the execution planner would
        actually run (no more workers than windows, one for short documents).
        """
        from .engine.run import Execution, estimate_seconds, describe_estimate
        from .engine.triage import TIER1_CLASSES
        from . import models
        kinds = [p.kind for p in self.pages]
        triages = [p.triage or p.kind for p in self.pages]
        uses_docling = any(t in TIER1_CLASSES for t in triages) and models.models_ready()
        windows = -(-len(kinds) // max(1, window_pages))
        execution = Execution(window_pages=window_pages, min_parallel_windows=min_parallel_windows,
                              max_workers=workers if uses_docling else None,
                              workers=None if uses_docling else workers)
        planned_workers = execution.worker_count(windows, docling=uses_docling)
        timing = dict(docling=uses_docling, isolated=min_parallel_windows <= 1,
                      scan_tables=sum(p.scan_table for p in self.pages))
        counts = {kind: kinds.count(kind) for kind in ("text", "scan", "faint", "blank")}
        scanned = counts["scan"] + counts["faint"]
        return {"pages": len(kinds), "text_pages": counts["text"], "scanned_pages": scanned,
                "blank_pages": counts["blank"],
                "scanned_share": round(scanned / len(kinds), 3) if kinds else 0.0,
                "workers": planned_workers, "est_seconds": round(estimate_seconds(triages, planned_workers, **timing), 1),
                "summary": describe_estimate(triages, planned_workers, **timing) if kinds else ""}

    @property
    def scanned_pages(self) -> list:
        return [p.number for p in self.pages if p.kind == "scan"]

    def to_dict(self) -> dict:
        data = asdict(self)
        data["pages"] = [asdict(p) for p in self.pages]
        data["warnings"] = list(self.warnings)
        data["scanned_pages"] = self.scanned_pages
        if self.pages:
            data["triage_counts"] = self.triage_counts()
            data["estimate"] = self.estimate()
        return data
