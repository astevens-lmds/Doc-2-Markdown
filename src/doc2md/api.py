"""The core API: ``convert()`` and ``inspect()``.

``convert`` takes typed options and returns a typed result. It never writes an
output file: publishing is the caller's job (see ``doc2md.export.publish_output``
and the CLI). The heavy reader modules are imported on first call.
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import shutil
import stat
import time
from pathlib import Path
from typing import Callable, Optional

from . import _safe_files as fs
from . import _clone
from .errors import (
    Cancelled, CloudDisabled, ConversionFailed, CorruptDocument, Doc2MdError, DocumentNotFound,
    EncryptedDocument, InvalidOptions, MissingDependency, SourceUnreadable, UnsupportedFormat,
)
from .options import ConvertOptions
from .progress import CancelToken, ProgressEvent
from .results import ConversionResult, InspectReport, PageInfo, PageReport, SourceInfo, Usage

if False:  # pragma: no cover - typing only
    from .engine import Execution

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = (".tif", ".tiff", ".jpg", ".jpeg", ".png")
SUPPORTED_EXTENSIONS = (".pdf", ".docx", ".txt", ".msg", ".eml", ".epub", ".mobi") + IMAGE_EXTENSIONS
_NOFOLLOW = fs.NOFOLLOW
_METHODS = {".docx": "python-docx", ".txt": "text", ".msg": "extract-msg", ".eml": "email",
            ".epub": "ebooklib", ".mobi": "mobi"}


class _Fingerprint:
    """SHA-256 and size from one read of the source, plus its stat signature.

    With ``copy_to`` (a file name in a private folder), the bytes read are
    also written there in the same pass, exclusively and never through a
    link, and the signature is the copy's: the readers then convert exactly
    the bytes that were hashed, whatever happens to the original meanwhile.
    """

    def __init__(self, path: Path, copy_to: Optional[Path] = None):
        digest, size, sink = hashlib.sha256(), 0, None
        self.cloned = False
        try:
            with fs.read_source(path) as stream:
                before = fs.fstat(stream.fileno())
                if copy_to is not None:
                    if not stat.S_ISREG(before.st_mode):
                        raise DocumentNotFound(f"Not a file: {path}")
                    # APFS: an instant copy-on-write clone, then hash the clone
                    # itself, so the digest still describes exactly the bytes
                    # converted. Elsewhere: hash while streaming a copy.
                    if _clone.clone_fd(stream.fileno(), copy_to):
                        self.cloned = True
                        stream = open(copy_to, "rb")
                        try:
                            fs.fchmod(stream.fileno(), 0o400)
                            before = fs.fstat(stream.fileno())
                            for block in iter(lambda: stream.read(1 << 20), b""):
                                digest.update(block)
                                size += len(block)
                        finally:
                            stream.close()
                    else:
                        sink = os.fdopen(fs.open(copy_to, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
                                                 0o600), "wb")
                if not self.cloned:
                    for block in iter(lambda: stream.read(1 << 20), b""):
                        digest.update(block)
                        size += len(block)
                        if sink is not None:
                            sink.write(block)
                if sink is not None:
                    sink.flush()
                    fs.fchmod(sink.fileno(), 0o400)
                    before = fs.fstat(sink.fileno())
        except FileNotFoundError as error:
            raise DocumentNotFound(f"File not found: {path}") from error
        except IsADirectoryError as error:
            raise DocumentNotFound(f"Not a file: {path}") from error
        except OSError as error:
            raise SourceUnreadable(f"Cannot read {path.name}: {error.strerror or type(error).__name__}") from error
        finally:
            if sink is not None:
                sink.close()
        self.sha256, self.size = digest.hexdigest(), size
        if fs.WINDOWS and copy_to is not None:
            # NTFS updates last-write time when the write handle closes.
            before = os.stat(copy_to)
        self.signature = self._signature(before)

    @staticmethod
    def _signature(st):
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns

    def check_unchanged(self, path: Path, shown: Optional[Path] = None):
        """The readers saw the bytes that were hashed, or this raises."""
        name = (shown or path).name
        try:
            now = self._signature(os.stat(path))
        except OSError as error:
            raise SourceUnreadable(f"{name} was moved or removed during conversion") from error
        if now != self.signature or self.size != self.signature[2]:
            raise SourceUnreadable(f"{name} changed during conversion. Convert it again.")


@contextlib.contextmanager
def _private_copy(path: Path):
    """Read ``path`` once into a private 0700 temporary folder (same file
    name, so the output is unchanged) and yield ``(copy, fingerprint)``. The
    folder is removed afterwards, whatever happens."""
    folder = Path(fs.mkdtemp(prefix="doc2md-"))
    try:
        copy = folder / path.name
        fingerprint = _Fingerprint(path, copy_to=copy)
        with fs.protect_copy(copy):
            yield copy, fingerprint
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _source_info(path: Path, fingerprint: _Fingerprint, page_count=None) -> SourceInfo:
    return SourceInfo(path=str(path), name=path.name, format=path.suffix.lower().lstrip("."),
                      size_bytes=fingerprint.size, sha256=fingerprint.sha256, page_count=page_count)


def _check_source(path) -> Path:
    path = Path(path)
    try:
        fs.validate(path, missing=True)
        exists, is_file = path.exists(), path.is_file()
    except OSError as error:
        if error.strerror == fs.UNSUPPORTED_FOLDER:
            raise SourceUnreadable(error.strerror) from error
        raise SourceUnreadable(f"Cannot read {path.name}") from error
    if not exists:
        raise DocumentNotFound(f"File not found: {path}")
    if not is_file:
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


def _map_error(error: Exception, cancel: Optional[CancelToken], copy=None, path=None) -> Exception:
    """Translate the legacy readers' exceptions into typed doc2md errors.

    Messages name the caller's ``path``, never the private ``copy``."""
    if isinstance(error, Doc2MdError):
        return error
    message = str(error)
    if copy is not None:
        message = message.replace(str(copy), str(path))
    if (cancel is not None and cancel.cancelled) or message == "Conversion cancelled":
        return Cancelled("Conversion cancelled")
    if isinstance(error, PermissionError) and getattr(error, "errno", None) is None:
        if "password" in message.lower():
            return EncryptedDocument(message)
        if "Cloud providers are disabled" in message:
            return CloudDisabled(message)
    if isinstance(error, (FileNotFoundError, PermissionError)) and getattr(error, "errno", None) is not None:
        return SourceUnreadable("Cannot read the source during conversion")
    if isinstance(error, ImportError):
        return MissingDependency(message)
    if isinstance(error, ValueError) and ("Unable to open PDF" in message or "PDF has no pages" in message):
        return CorruptDocument(message)
    if isinstance(error, ValueError) and message.startswith(("AI requires", "Select an AI", "Custom prompt")):
        return InvalidOptions(message)
    return ConversionFailed(message or type(error).__name__)


def _run_readers(path: Path, copy: Path, options: ConvertOptions, progress, cancel):
    """Convert the private ``copy`` of ``path`` with the v2 readers."""
    ext = path.suffix.lower()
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
                      "check_cancel", "checkpoint_store"))}

    from .readers import DocumentConverter
    from .readers.pdf import _library_output_to_log
    logger.debug("convert start: format=%s", ext)
    try:
        # PyMuPDF messages go to logging while this runs, then back to the
        # caller's stream.
        with _library_output_to_log():
            content, metrics = DocumentConverter().convert_to_markdown(copy, **kwargs)
    except Exception as error:
        raise _map_error(error, cancel, copy, path) from error
    if cancel is not None and cancel.cancelled:
        raise Cancelled("Conversion cancelled")
    return content, metrics


def _run_engine(path: Path, copy: Path, options: ConvertOptions, execution, progress, cancel, sha256):
    """Convert the private ``copy`` of a PDF with the page-window engine."""
    from .engine import Execution, convert_pdf_pages
    from .readers.pdf import _library_output_to_log
    logger.debug("convert start: format=.pdf engine=page-window")
    try:
        with _library_output_to_log():
            pageset = convert_pdf_pages(copy, path.name, options, execution or Execution(),
                                        progress, cancel, sha256)
    except Exception as error:
        raise _map_error(error, cancel, copy, path) from error
    if cancel is not None and cancel.cancelled:
        pageset.release()
        raise Cancelled("Conversion cancelled")
    return pageset


def _run_image_engine(path: Path, copy: Path, options: ConvertOptions, execution, progress, cancel, sha256):
    """Convert the private ``copy`` of an image (TIFF/JPG/PNG) through Tier 1 preprocessing + Docling."""
    from .engine import Execution
    from .engine.image_engine import convert_image_pages
    from .readers.pdf import _library_output_to_log
    logger.debug("convert start: format=%s engine=image", path.suffix.lower())
    try:
        with _library_output_to_log():
            pageset = convert_image_pages(copy, path.name, options, execution or Execution(),
                                          progress, cancel, sha256)
    except Exception as error:
        raise _map_error(error, cancel, copy, path) from error
    if cancel is not None and cancel.cancelled:
        pageset.release()
        raise Cancelled("Conversion cancelled")
    return pageset


def convert(path, options: Optional[ConvertOptions] = None, *,
            progress: Optional[Callable[[ProgressEvent], None]] = None,
            cancel: Optional[CancelToken] = None, execution: "Optional[Execution]" = None) -> ConversionResult:
    """Convert one document to Markdown and return a :class:`ConversionResult`.

    Raises a :class:`doc2md.Doc2MdError` subclass on failure. Writes nothing:
    no output, no data folder, no checkpoint. AI chunk state goes only to a
    caller-owned ``options.checkpoint_store`` and page checkpoints only to a
    caller-owned ``execution.page_store``. (The readers work on a private
    read-only copy of the source in a 0700 temporary folder that is removed
    before this returns; local Tesseract OCR uses pytesseract's self-deleting
    temporary image files. Without a page store, PDF pages spool to a private
    0700 temporary folder that :meth:`ConversionResult.release` or garbage
    collection removes.)

    PDFs without AI or Tika go through the page-window engine
    (:mod:`doc2md.engine`): windows of pages, optionally in parallel worker
    processes (``execution.workers``), checkpointed and resumable. The output
    is byte-identical to the whole-document readers.
    """
    started = time.monotonic()
    options = options or ConvertOptions()
    path = _check_source(path)
    ext = path.suffix.lower()
    if options.ai and (ext not in (".pdf", ".epub") or (options.ai.vision and ext != ".pdf")):
        raise InvalidOptions("AI requires PDF or EPUB. Vision requires PDF.")
    from .engine import eligible
    is_image = ext in IMAGE_EXTENSIONS
    paged = (ext == ".pdf" and eligible(options)) or is_image
    if options.page_range and not paged:
        raise InvalidOptions("A page range needs a PDF or multi-page image without AI or Tika.")
    if cancel is not None:
        cancel.raise_if_cancelled()
    # The source is read once: hashed and copied (cloned on APFS) into a
    # private folder in the same pass. The readers convert that copy, so the
    # hash describes exactly the bytes converted even if the original changes.
    with _private_copy(path) as (copy, fingerprint):
        if is_image:
            pageset = _run_image_engine(path, copy, options, execution, progress, cancel, fingerprint.sha256)
            try:
                fingerprint.check_unchanged(copy, path)
            except Exception:
                pageset.release()
                raise
        elif paged:
            pageset = _run_engine(path, copy, options, execution, progress, cancel, fingerprint.sha256)
            try:
                fingerprint.check_unchanged(copy, path)
            except Exception:
                pageset.release()
                raise
        else:
            content, metrics = _run_readers(path, copy, options, progress, cancel)
            fingerprint.check_unchanged(copy, path)

    if paged:
        page_count = pageset.page_count
        if fs.WINDOWS and any("TesseractNotFoundError" in w for w in pageset.warnings):
            from .results import TESSERACT_HELP
            pageset.warnings.append(TESSERACT_HELP)
        pages = tuple(
            PageReport(
                n,
                pageset.statuses[n],
                triage=pageset.triages.get(n) or None,
                engine=pageset.engines.get(n) or None,
                fallback=bool(pageset.fallbacks.get(n)),
                **pageset.audits.get(n, {}),
            )
            for n in range(1, page_count + 1)
        )
        usage = Usage(output_tokens=(pageset.chars + 3) // 4, estimated=True)
        result = ConversionResult(
            source=_source_info(path, fingerprint, page_count), pages=pages, warnings=tuple(pageset.warnings),
            method=pageset.method, usage=usage, elapsed_s=round(time.monotonic() - started, 3), body=pageset)
        if progress is not None:
            progress(ProgressEvent(1, 1, "Done"))
        logger.debug("convert done: format=.pdf status=%s pages=%d warnings=%d",
                     result.status, len(pages), len(result.warnings))
        return result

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
        markdown=content, source=_source_info(path, fingerprint, page_count), pages=pages,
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
    try:
        fs.validate(path, missing=True)
        is_file = path.is_file()
    except OSError as error:
        raise SourceUnreadable(f"Cannot read {path.name}") from error
    if not is_file:
        raise DocumentNotFound(f"File not found: {path}")
    ext = path.suffix.lower()
    supported = ext in SUPPORTED_EXTENSIONS
    if ext in IMAGE_EXTENSIONS:
        with _private_copy(path) as (copy, fingerprint):
            from .engine.image_engine import inspect_image
            report = inspect_image(copy, _source_info(path, fingerprint))
            fingerprint.check_unchanged(copy, path)
            return report
    if ext != ".pdf":
        return InspectReport(source=_source_info(path, _Fingerprint(path)), supported=supported)
    # Like convert(): read once into a private copy and inspect those bytes.
    with _private_copy(path) as (copy, fingerprint):
        return _inspect_pdf(path, copy, fingerprint)


def _inspect_pdf(path: Path, copy: Path, fingerprint: _Fingerprint) -> InspectReport:
    from .readers.pdf import _library_output_to_log
    with _library_output_to_log():
        return _inspect_open_pdf(path, copy, fingerprint)


def _inspect_open_pdf(path: Path, copy: Path, fingerprint: _Fingerprint) -> InspectReport:
    from .engine.assemble import collapse_ranges
    from .engine.triage import detect_mixed_orientations, triage_pdf_page
    from .readers import DocumentConverter
    converter = DocumentConverter()
    try:
        doc = converter.fitz.open(str(copy))
    except Exception as error:
        if isinstance(error, FileNotFoundError):
            raise SourceUnreadable(f"{path.name} was moved or removed during inspection") from error
        raise CorruptDocument(f"Unable to open PDF (file may be corrupt): {path}") from error
    try:
        with doc:
            if doc.is_encrypted:
                fingerprint.check_unchanged(copy, path)
                return InspectReport(source=_source_info(path, fingerprint), supported=True, encrypted=True,
                                     warnings=("PDF is password-protected.",))
            page_infos = []
            dims = {}
            for page in doc:
                tr = triage_pdf_page(page, converter.fitz)
                num = page.number + 1
                dims[num] = (float(page.rect.width), float(page.rect.height))
                page_infos.append(PageInfo(
                    number=num,
                    chars=len(page.get_text().strip()),
                    images=len(page.get_images()),
                    kind=tr.kind,
                    triage=tr.triage,
                    scan_table=tr.kind in ("scan", "faint") and "table_grid" in tr.reasons,
                ))
            pages = tuple(page_infos)
            metadata = {k: v for k, v in (doc.metadata or {}).items() if v}
    except Doc2MdError:
        raise
    except Exception as error:
        raise CorruptDocument(f"Unable to read PDF pages: {path.name}") from error
    fingerprint.check_unchanged(copy, path)
    warnings = []
    if not pages:
        warnings.append("PDF has no pages.")
    mixed = detect_mixed_orientations(dims)
    if mixed:
        warnings.append(f"Mixed page orientation detected on page(s) {collapse_ranges(mixed)}.")
    return InspectReport(source=_source_info(path, fingerprint, len(pages)), supported=True, pages=pages,
                         metadata=metadata, warnings=tuple(warnings))
