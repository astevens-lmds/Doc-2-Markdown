"""Typed conversion options. Defaults reproduce v2.4.3 output exactly."""
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Literal, Optional

TableEngine = Literal["auto", "pdfplumber", "tabula", "off"]
TABLE_ENGINES = ("auto", "pdfplumber", "tabula", "off")
OcrEngine = Literal["auto", "docling", "tesseract"]
OCR_ENGINES = ("auto", "docling", "tesseract")
LOCAL_URL = "http://127.0.0.1:11434/v1"  # same value as doc2md.config.LOCAL_URL


@dataclass(frozen=True)
class AiOptions:
    """Optional AI cleanup or vision transcription.

    The default provider is the loopback-only ``local`` server (Ollama, LM
    Studio and similar). Cloud providers raise :class:`doc2md.CloudDisabled`
    unless ``DOC2MD_ALLOW_CLOUD=1`` is set, which nothing in doc2md does.
    """

    model: str
    provider: str = "local"
    base_url: str = LOCAL_URL
    vision: bool = False          # send page images (PDF only) instead of text
    prompt: Optional[str] = None  # custom prompt; must contain "{text}"
    api_key: str = ""             # cloud providers only

    def __repr__(self):  # never print a key
        key = "set" if self.api_key else ""
        return (f"AiOptions(model={self.model!r}, provider={self.provider!r}, "
                f"base_url={self.base_url!r}, vision={self.vision}, api_key={key!r})")


@dataclass(frozen=True)
class ConvertOptions:
    """Options for :func:`doc2md.convert`.

    ``force_ocr``      OCR every PDF page (scanned pages are OCR'd regardless).
    ``tables``         PDF table detection on the per-page path.
    ``fast_path``      Use PyMuPDF4LLM when every page has a usable text layer.
    ``use_tika``       Local Apache Tika text extraction (needs the [java] extra).
    ``detect_headers`` Infer headings from font sizes on the per-page path.
    ``include_metadata`` Prepend YAML front matter (title, pages, source...).
    ``wrap_xml``       Wrap the output in ``<document name="...">``.
    ``keep_pleading_numbers`` Preserve a full column of margin numbers.
    ``strip_repeated_headers_footers`` Remove later copies of unprotected repeated margin lines.
    ``bates_prefix``   Additional literal prefix for stamps ending in digits.
    ``ai``             Optional :class:`AiOptions`.
    ``checkpoint_store`` Caller-owned AI checkpoint store (``load``/``save``,
                       see :mod:`doc2md.checkpoints`). The core itself never
                       writes; without a store, AI progress is not persisted.
    ``page_range``     ``(first, last)``: convert only these PDF pages (1-based,
                       inclusive). Markers keep the original page numbers;
                       the other pages are reported as ``skipped``.

    How the work is run (workers, windows, page checkpoints) is not an option:
    see :class:`doc2md.Execution`. It never changes the output.
    """

    force_ocr: bool = False
    tables: TableEngine = "auto"
    ocr_engine: OcrEngine = "auto"
    fast_path: bool = True
    use_tika: bool = False
    detect_headers: bool = True
    include_metadata: bool = True
    wrap_xml: bool = False
    ai: Optional[AiOptions] = None
    checkpoint_store: Optional[object] = None
    page_range: Optional[tuple] = None
    keep_pleading_numbers: bool = False
    strip_repeated_headers_footers: bool = False
    bates_prefix: str = ""

    def __post_init__(self):
        import re
        if self.bates_prefix and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", self.bates_prefix):
            raise ValueError("Use a Bates prefix of up to 32 letters, digits, underscores or hyphens")
        if self.tables not in TABLE_ENGINES:
            raise ValueError(f"tables must be one of {', '.join(TABLE_ENGINES)}")
        if self.ocr_engine not in OCR_ENGINES:
            raise ValueError(f"ocr_engine must be one of {', '.join(OCR_ENGINES)}")
        if self.page_range is not None:
            first, last = self.page_range
            if type(first) is not int or type(last) is not int or not 1 <= first <= last:
                raise ValueError("page_range must be (first, last) with 1 <= first <= last")
            object.__setattr__(self, "page_range", (first, last))

    def legacy_kwargs(self) -> dict:
        """Keyword arguments for ``DocumentConverter.convert_to_markdown``."""
        kwargs = {
            "use_ocr": self.force_ocr,
            "use_tables": self.tables != "off",
            "use_tabula": self.tables == "tabula",
            "use_pymupdf4llm": self.fast_path,
            "use_tika": self.use_tika,
            "detect_headers": self.detect_headers,
            "include_metadata": self.include_metadata,
            "wrap_xml": self.wrap_xml,
        }
        if self.checkpoint_store is not None:
            kwargs["checkpoint_store"] = self.checkpoint_store
        return kwargs

    @classmethod
    def from_legacy(cls, **kwargs) -> "ConvertOptions":
        """Build options from v2 ``convert_file`` keyword arguments."""
        mapping = {"use_ocr": "force_ocr", "use_pymupdf4llm": "fast_path", "use_tika": "use_tika",
                   "detect_headers": "detect_headers", "include_metadata": "include_metadata",
                   "wrap_xml": "wrap_xml"}
        values = {}
        folder = kwargs.pop("checkpoint_dir", None)
        # v2 treated a falsy checkpoint_dir as "no checkpoints"; an empty
        # string never means the working directory.
        if folder is not None and not (isinstance(folder, (str, bytes)) and not folder.strip()):
            from .checkpoints import FileCheckpointStore
            values["checkpoint_store"] = FileCheckpointStore(folder)
        use_tables, use_tabula = kwargs.pop("use_tables", True), kwargs.pop("use_tabula", False)
        values["tables"] = "off" if not use_tables else "tabula" if use_tabula else "auto"
        for key, value in kwargs.items():
            if key not in mapping:
                raise TypeError(f"Unsupported legacy option: {key}")
            values[mapping[key]] = value
        return cls(**values)

    def to_dict(self) -> dict:
        data = {f.name: getattr(self, f.name) for f in fields(self)}
        data["ai"] = None if self.ai is None else {
            "model": self.ai.model, "provider": self.ai.provider, "base_url": self.ai.base_url,
            "vision": self.ai.vision, "custom_prompt": self.ai.prompt is not None}
        data["checkpoint_store"] = type(self.checkpoint_store).__name__ if self.checkpoint_store else None
        return data
