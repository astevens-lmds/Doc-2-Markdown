"""The core API: ``convert()`` and ``inspect()``.

``convert`` takes typed options and returns a typed result. It never writes an
output file: publishing is the caller's job (see ``doc2md.export.publish_output``
and the CLI). The heavy reader modules are imported on first call.
"""
from __future__ import annotations

import hashlib
import logging
import time
from pathlib import Path
from typing import Callable, Optional

from .errors import (
    Cancelled, CloudDisabled, ConversionFailed, CorruptDocument, Doc2MdError, DocumentNotFound,
    EncryptedDocument, InvalidOptions, MissingDependency, UnsupportedFormat,
)
from .options import ConvertOptions
from .progress import CancelToken, ProgressEvent
from .results import ConversionResult, InspectReport, PageInfo, PageReport, SourceInfo, Usage

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = (".pdf", ".docx", ".txt", ".msg", ".eml", ".epub", ".mobi")
_METHODS = {".docx": "python-docx", ".txt": "text", ".msg": "extract-msg", ".eml": "email",
            ".epub": "ebooklib", ".mobi": "mobi"}


def _source_info(path: Path, page_count=None) -> SourceInfo:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return SourceInfo(path=str(path), name=path.name, format=path.suffix.lower().lstrip("."),
                      size_bytes=path.stat().st_size, sha256=digest.hexdigest(), page_count=page_count)


def _check_source(path) -> Path:
    path = Path(path)
    if not path.exists():
        raise DocumentNotFound(f"File not found: {path}")
    if not path.is_file():
        raise DocumentNotFound(f"Not a file: {path}")
    if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise UnsupportedFormat(f"Unsupported file format: {path.suffix or '(none)'}")
    return path


def _ai_client(ai):
    from .providers import ClientFactory
    try:
        return ClientFactory.get_client(ai.provider, ai.api_key, ai.base_url)
    except PermissionError as error:
        raise CloudDisabled("Cloud providers are disabled. Use the local provider.") from error
    except ValueError as error:
        raise InvalidOptions(str(error)) from error


def _map_error(error: Exception, cancel: Optional[CancelToken]) -> Exception:
    """Translate the legacy readers' exceptions into typed doc2md errors."""
    message = str(error)
    if isinstance(error, Doc2MdError):
        return error
    if (cancel is not None and cancel.cancelled) or message == "Conversion cancelled":
        return Cancelled("Conversion cancelled")
    if isinstance(error, PermissionError) and getattr(error, "errno", None) is None:
        if "password" in message.lower():
            return EncryptedDocument(message)
        if "Cloud providers are disabled" in message:
            return CloudDisabled(message)
    if isinstance(error, ImportError):
        return MissingDependency(message)
    if isinstance(error, ValueError) and ("Unable to open PDF" in message or "PDF has no pages" in message):
        return CorruptDocument(message)
    if isinstance(error, ValueError) and message.startswith(("AI requires", "Select an AI", "Custom prompt")):
        return InvalidOptions(message)
    return ConversionFailed(message or type(error).__name__)


def convert(path, options: Optional[ConvertOptions] = None, *,
            progress: Optional[Callable[[ProgressEvent], None]] = None,
            cancel: Optional[CancelToken] = None) -> ConversionResult:
    """Convert one document to Markdown and return a :class:`ConversionResult`.

    Raises a :class:`doc2md.Doc2MdError` subclass on failure. Writes nothing:
    no output, no data folder, no checkpoint. AI chunk state goes only to a
    caller-owned ``options.checkpoint_store``. (Local Tesseract OCR uses
    pytesseract's self-deleting temporary image files.)
    """
    started = time.monotonic()
    options = options or ConvertOptions()
    path = _check_source(path)
    ext = path.suffix.lower()
    if options.ai and (ext not in (".pdf", ".epub") or (options.ai.vision and ext != ".pdf")):
        raise InvalidOptions("AI requires PDF or EPUB. Vision requires PDF.")
    if cancel is not None:
        cancel.raise_if_cancelled()

    kwargs = options.legacy_kwargs()
    if progress is not None:
        kwargs["progress_callback"] = lambda current, total, message: progress(
            ProgressEvent(int(current), int(total), str(message)))
    if cancel is not None:
        kwargs["check_cancel"] = lambda: cancel.cancelled
    if options.ai:
        kwargs.update(use_ai=True, ai_client=_ai_client(options.ai), ai_model=options.ai.model,
                      custom_prompt=options.ai.prompt)
        if options.ai.vision:
            kwargs.update(use_vision=True, vision_model=options.ai.model)
    if ext != ".pdf":
        # Only the PDF and EPUB readers take options; v2 dropped them silently
        # for the other formats and so does this wrapper.
        kwargs = {k: v for k, v in kwargs.items()
                  if k == "wrap_xml" or (ext == ".epub" and k in (
                      "use_ai", "ai_client", "ai_model", "custom_prompt", "progress_callback",
                      "checkpoint_store"))}

    from .readers import DocumentConverter
    logger.debug("convert start: format=%s", ext)
    try:
        content, metrics = DocumentConverter().convert_to_markdown(path, **kwargs)
    except Exception as error:
        raise _map_error(error, cancel) from error
    if cancel is not None and cancel.cancelled:
        raise Cancelled("Conversion cancelled")

    page_count = metrics.get("page_count")
    failed, blank = set(metrics.get("failed_pages") or ()), set(metrics.get("blank_pages") or ())
    pages = tuple(PageReport(n, "failed" if n in failed else "blank" if n in blank else "ok")
                  for n in range(1, (page_count or 0) + 1))
    usage = Usage(input_tokens=int(metrics.get("input_tokens") or 0),
                  output_tokens=int(metrics.get("output_tokens") or 0),
                  estimated=bool(metrics.get("estimated_tokens")),
                  cost_usd=float(metrics.get("cost") or 0),
                  provider=options.ai.provider if options.ai else None,
                  model=options.ai.model if options.ai else None)
    result = ConversionResult(
        markdown=content, source=_source_info(path, page_count), pages=pages,
        warnings=tuple(metrics.get("warnings") or ()),
        method=metrics.get("method") or _METHODS.get(ext, ext.lstrip(".")),
        usage=usage, elapsed_s=round(time.monotonic() - started, 3))
    if progress is not None:
        progress(ProgressEvent(1, 1, "Done"))
    logger.debug("convert done: format=%s status=%s pages=%d warnings=%d",
                 ext, result.status, len(pages), len(result.warnings))
    return result


def inspect(path) -> InspectReport:
    """Describe a document without converting it: pages, text layer, scans."""
    path = Path(path)
    if not path.is_file():
        raise DocumentNotFound(f"File not found: {path}")
    ext = path.suffix.lower()
    supported = ext in SUPPORTED_EXTENSIONS
    if ext != ".pdf":
        return InspectReport(source=_source_info(path), supported=supported)

    from .readers import DocumentConverter
    converter = DocumentConverter()
    try:
        doc = converter.fitz.open(str(path))
    except Exception as error:
        raise CorruptDocument(f"Unable to open PDF (file may be corrupt): {path}") from error
    with doc:
        if doc.is_encrypted:
            return InspectReport(source=_source_info(path), supported=True, encrypted=True,
                                 warnings=("PDF is password-protected.",))
        pages = tuple(PageInfo(number=page.number + 1, chars=len(page.get_text().strip()),
                               images=len(page.get_images()), kind=converter._page_kind(page))
                      for page in doc)
        metadata = {k: v for k, v in (doc.metadata or {}).items() if v}
    warnings = []
    if not pages:
        warnings.append("PDF has no pages.")
    return InspectReport(source=_source_info(path, len(pages)), supported=True, pages=pages,
                         metadata=metadata, warnings=tuple(warnings))
