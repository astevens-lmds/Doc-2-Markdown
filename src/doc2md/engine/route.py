"""Which page engine converts which page.

3a keeps the v3.0 rule exactly: the fast path (``pymupdf4llm``) for the whole
document when every page has a usable text layer, otherwise the per-page path
(``pymupdf``) for every page. Phase 3b replaces :meth:`Router.document_route`
with per-page triage (``route_pages``) and adds Docling; 3c adds the Granite
Docling hard-page tier. Because the orchestrator groups consecutive pages with
the same engine into windows, a per-page router needs no other change.
"""
from __future__ import annotations

FAST, PER_PAGE = "pymupdf4llm", "pymupdf"


class Router:
    def __init__(self, options, has_fast_path: bool):
        self.automatic = bool(options.fast_path and has_fast_path and not (options.use_tika or options.force_ocr))

    def wants_preflight(self, kinds) -> bool:
        """v3.0: confirm possible blank backs by OCR before choosing the extractor."""
        kinds = list(kinds)
        return self.automatic and "faint" in kinds and "scan" not in kinds

    def document_route(self, kinds) -> str:
        return FAST if self.automatic and "scan" not in set(kinds) else PER_PAGE

    def route_pages(self, kinds: dict) -> dict:
        """Engine per page (3b hook). Today every page gets the document route."""
        route = self.document_route(kinds.values())
        return {number: route for number in kinds}

    @staticmethod
    def fallback_route(route: str) -> str:
        """v3.0: if the fast path fails or leaves a non-blank page empty, the
        whole document goes through the per-page path."""
        return PER_PAGE
