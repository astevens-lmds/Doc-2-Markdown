"""Page-window engine for large PDFs (Phase 3a).

A PDF is processed in windows of consecutive pages. Each window is handled by
one *page engine* (``pymupdf4llm`` for clean text layers, ``pymupdf`` for the
per-page path with OCR and tables) in this process or in a pool of worker
processes. After every window its per-page results are written to a private
checkpoint, so a crash, cancel or kill resumes from the last finished window.
The final Markdown is assembled in page order by streaming the checkpoints, as
one file or as volumes with an index.

Extension points for Phases 3b/3c:

* :class:`doc2md.engine.model.PageEngine` and :data:`ENGINES`: register a new
  engine (Docling, Granite Docling) by name. Engines run per window, in worker
  processes, and return one :class:`PageResult` per page.
* :class:`doc2md.engine.route.Router`: decides the engine per page from the
  page triage (today the v3.0 document-level rule). Windows never mix
  engines, so a per-page router needs no other change.
"""
from .model import ENGINE_VERSION, PageResult, PAGE_STATUSES  # noqa: F401
from .run import Execution, convert_pdf_pages, eligible  # noqa: F401
from .assemble import PageSet, collapse_ranges  # noqa: F401
from .store import PageCheckpointStore  # noqa: F401
