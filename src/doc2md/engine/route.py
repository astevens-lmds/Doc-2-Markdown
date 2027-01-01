"""Per-page routing: maps each page's triage class to a tier and page engine.

* Tier 0 (``pymupdf4llm``): ``digital_clean`` pages stay on PyMuPDF4LLM, unchanged.
* Tier 1 (``docling``): ``digital_complex`` and ``scan_standard`` go to Docling.
* ``scan_hard`` also routes to Docling in Phase 3b, through the clean
  :meth:`Router.hard_page_route` hook that Phase 3c swaps to Granite Docling.
* Legacy (``pymupdf``): explicit ``--no-fast-path``, ``--ocr-engine tesseract``,
  or ``--tables tabula`` keep the legacy per-page Tesseract + pdfplumber/tabula path.
"""
from __future__ import annotations

from .triage import BLANK, DIGITAL_CLEAN, DIGITAL_COMPLEX, SCAN_HARD, SCAN_STANDARD

FAST, DOCLING, PER_PAGE = "pymupdf4llm", "docling", "pymupdf"
TIER0, TIER1, LEGACY = "tier0", "tier1", "legacy"


class Router:
    def __init__(self, options, has_fast_path: bool):
        self.options = options
        self.has_fast_path = bool(has_fast_path)
        self.ocr_engine = getattr(options, "ocr_engine", "auto")
        self.legacy_ocr = self.ocr_engine == "tesseract"
        self.legacy_only = (
            not options.fast_path
            or options.tables == "tabula"
            or options.use_tika
        )
        self.automatic = bool(not self.legacy_only and self.has_fast_path and not options.force_ocr)

    def wants_preflight(self, kinds) -> bool:
        """Confirm faint blank-back candidates by OCR before routing when no other page is a scan."""
        kinds = list(kinds)
        return self.automatic and "faint" in kinds and "scan" not in kinds

    def hard_page_route(self) -> tuple[str, str]:
        """Hook for Phase 3c (Granite Docling V2 MLX) escalation on ``scan_hard`` pages.

        Phase 3b routes ``scan_hard`` through Tier 1 Docling with aggressive
        preprocessing (300 DPI, deskew, auto-rotate, fax contrast cleanup).
        """
        return (TIER1, DOCLING)

    def route_page(self, triage: str) -> tuple[str, str]:
        """Return ``(tier, engine)`` for a single page's triage class."""
        if self.legacy_only:
            return (LEGACY, PER_PAGE)
        if self.legacy_ocr:
            if self.options.force_ocr or triage in (SCAN_STANDARD, SCAN_HARD):
                return (LEGACY, PER_PAGE)
            return (TIER0, FAST) if self.has_fast_path else (LEGACY, PER_PAGE)
        if self.options.force_ocr:
            if triage == BLANK:
                return (TIER0, FAST) if self.has_fast_path else (TIER1, DOCLING)
            return (TIER1, DOCLING)
        if self.ocr_engine == "docling":
            if triage == BLANK:
                return (TIER1, DOCLING)
            return (TIER1, DOCLING)
        # Automatic Phase 3b per-page triage routing:
        if triage == DIGITAL_CLEAN:
            return (TIER0, FAST) if self.has_fast_path else (LEGACY, PER_PAGE)
        if triage in (DIGITAL_COMPLEX, SCAN_STANDARD):
            return (TIER1, DOCLING)
        if triage == SCAN_HARD:
            return self.hard_page_route()
        if triage == BLANK:
            return (TIER0, FAST) if self.has_fast_path else (LEGACY, PER_PAGE)
        return (TIER1, DOCLING)

    def route_pages(self, triages: dict[int, str]) -> dict[int, tuple[str, str]]:
        """Return ``{page_number: (tier, engine)}`` for all selected pages.

        Blank pages adjacent to Tier 0 pages stay in Tier 0 so clean digital
        documents with blank separator pages keep a single ``pymupdf4llm``
        window (byte-identical to main). Blank pages inside all-Docling runs
        stay with Docling so they don't split a Docling window unnecessarily.
        """
        if self.legacy_only:
            return {n: (LEGACY, PER_PAGE) for n in triages}
        if self.legacy_ocr:
            # Match main's exact whole-document rule: pymupdf4llm when every page
            # is digital/blank, otherwise per-page pymupdf + Tesseract for the whole doc.
            has_scan = any(tc in (SCAN_STANDARD, SCAN_HARD) for tc in triages.values())
            if self.automatic and not has_scan:
                return {n: (TIER0, FAST) for n in triages}
            return {n: (LEGACY, PER_PAGE) for n in triages}

        routes = {n: self.route_page(tc) for n, tc in triages.items()}
        ordered = sorted(triages)
        non_blank_engines = {routes[n][1] for n in ordered if triages[n] != BLANK}
        if non_blank_engines == {DOCLING}:
            for n in ordered:
                if triages[n] == BLANK:
                    routes[n] = (TIER1, DOCLING)
        return routes

    def document_route(self, kinds) -> str:
        """Backward-compatible document summary route."""
        if self.legacy_only:
            return PER_PAGE
        kind_set = set(kinds)
        if self.automatic and kind_set <= {"text", "blank", DIGITAL_CLEAN, BLANK}:
            return FAST
        return DOCLING

    @staticmethod
    def fallback_route(route: str) -> str:
        """Fallback engine if a window's primary engine fails."""
        if route == FAST:
            return DOCLING
        return PER_PAGE


def plan_windows(selected: list[int], page_routes: dict[int, tuple[str, str]],
                 window_pages: int) -> list[tuple[int, int, str, str]]:
    """Group consecutive selected pages with the same ``(tier, engine)`` into windows.

    Returns ``[(first, last, tier, engine), ...]``.
    """
    if not selected:
        return []
    limit = max(1, int(window_pages))
    windows: list[tuple[int, int, str, str]] = []
    start = selected[0]
    prev = selected[0]
    cur_tier, cur_eng = page_routes[selected[0]]
    count = 1
    for num in selected[1:]:
        tier, eng = page_routes[num]
        if num == prev + 1 and (tier, eng) == (cur_tier, cur_eng) and count < limit:
            prev = num
            count += 1
        else:
            windows.append((start, prev, cur_tier, cur_eng))
            start = prev = num
            cur_tier, cur_eng = tier, eng
            count = 1
    windows.append((start, prev, cur_tier, cur_eng))
    return windows
