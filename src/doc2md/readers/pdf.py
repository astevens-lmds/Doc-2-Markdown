"""PDF reader: PyMuPDF4LLM fast path, per-page OCR, tables, Tika and vision.

Moved verbatim from ``DocumentConverter`` in pdf_to_markdown.py; the methods
are mixed back into :class:`doc2md.readers.converter.DocumentConverter`.
"""
import base64
import builtins
import contextlib
import importlib.abc
import importlib.machinery
import logging
import re
import sys
import threading
from pathlib import Path

from .._deps import (
    HAS_PDFPLUMBER, HAS_PYMUPDF4LLM, HAS_TABULA, get_pdfplumber, get_pil_image,
    get_pymupdf4llm, get_pytesseract, get_tabula, get_tika_parser,
)
from ..config import require_cloud
from ..errors import OcrFailed, ProviderError
from ..export import new_images_directory, publish_output
from ..providers import DatalabClient, LocalClient, OpenRouterClient, validated_text

logger = logging.getLogger(__name__)


def _canonical_tempdir():
    """Make pytesseract's page images use a canonical temp path.

    Leptonica (inside Tesseract) rewrites any path that begins with ``/tmp/``
    to the per-user Darwin temp folder, so an image saved under ``/tmp/...``
    (a ``/tmp`` data folder, or ``TMPDIR=/tmp/...``) is not found. The real
    path, ``/private/tmp/...``, is left alone.
    """
    import os
    import tempfile
    current = tempfile.gettempdir()
    real = os.path.realpath(current)
    if real != current:
        tempfile.tempdir = real


class _LogStream:
    """File-like object that sends whatever a library prints to a logger."""

    def __init__(self, log):
        self.log = log

    def write(self, text):
        text = text.rstrip()
        if text:
            self.log.debug("%s", text)
        return len(text)

    def flush(self):
        pass


_library_log = _LogStream(logging.getLogger("doc2md.pymupdf"))
_LIBRARY = "pymupdf4llm"


def _library_print(*args, sep=" ", end="\n", file=None, flush=False):
    """``print`` as seen by pymupdf4llm's modules: stdout goes to logging.

    Only that library's own ``print`` calls are redirected; ``sys.stdout``
    itself is never replaced, so other threads (an MCP stdio server, the CLI's
    ``--json``) keep writing to the real stream while extraction runs.
    """
    if file is None or file is sys.stdout or file is sys.__stdout__:
        _library_log.write((sep or " ").join(str(arg) for arg in args))
        return
    builtins.print(*args, sep=sep, end=end, file=file, flush=flush)


class _QuietSourceLoader(importlib.machinery.SourceFileLoader):
    def exec_module(self, module):
        module.print = _library_print  # in place before module-level prints run
        super().exec_module(module)


class _QuietLibraryFinder(importlib.abc.MetaPathFinder):
    """Give pymupdf4llm modules imported from now on the logging ``print``."""

    def find_spec(self, name, path=None, target=None):
        if name != _LIBRARY and not name.startswith(_LIBRARY + "."):
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path, target)
        if spec is not None and type(spec.loader) is importlib.machinery.SourceFileLoader:
            spec.loader = _QuietSourceLoader(spec.loader.name, spec.loader.path)
        return spec


def _install_library_sink():
    if not any(isinstance(finder, _QuietLibraryFinder) for finder in sys.meta_path):
        sys.meta_path.insert(0, _QuietLibraryFinder())
    for name, module in list(sys.modules.items()):
        if (name == _LIBRARY or name.startswith(_LIBRARY + ".")) and module is not None:
            if module.__dict__.get("print") is not _library_print:
                module.print = _library_print


_install_library_sink()


_sink_lock = threading.Lock()
_sink_depth = 0
_saved_messages = None


@contextlib.contextmanager
def _library_output_to_log():
    """Keep stdout clean (MCP stdio, ``--json``) without touching ``sys.stdout``.

    pymupdf4llm prints a parser banner and notices; its modules get a
    ``print`` that logs at DEBUG instead (see :func:`_library_print`), and
    PyMuPDF's own messages go to the same logger, only while an extraction
    runs: the caller's PyMuPDF message stream is restored when the last
    concurrent extraction finishes.
    """
    global _sink_depth, _saved_messages
    try:
        import pymupdf
    except ImportError:
        pymupdf = None
    scoped = pymupdf is not None and hasattr(pymupdf, "_g_out_message") and hasattr(pymupdf, "set_messages")
    with _sink_lock:
        if scoped and _sink_depth == 0:
            _saved_messages = pymupdf._g_out_message
            pymupdf.set_messages(stream=_library_log)
        _sink_depth += 1
    try:
        _install_library_sink()  # modules loaded before this module was imported
        yield
    finally:
        with _sink_lock:
            _sink_depth -= 1
            if scoped and _sink_depth == 0:
                pymupdf._g_out_message = _saved_messages
                _saved_messages = None


class PdfReader:
    def extract_metadata(self, pdf_path):
        """Extract PDF metadata."""
        if not Path(pdf_path).exists():
            raise FileNotFoundError(pdf_path)
        doc = self.fitz.open(str(pdf_path))
        metadata = doc.metadata
        page_count = len(doc)
        doc.close()

        return {
            'title': metadata.get('title', ''),
            'author': metadata.get('author', ''),
            'subject': metadata.get('subject', ''),
            'creator': metadata.get('creator', ''),
            'creation_date': metadata.get('creationDate', ''),
            'modification_date': metadata.get('modDate', ''),
            'page_count': page_count
        }

    def extract_tables_pdfplumber(self, pdf_path, progress_callback=None, check_cancel=None, warnings=None,
                                  pages=None):
        """Extract tables using pdfplumber with optimized parameters (2025 best practices).

        Uses tuned table detection settings for higher accuracy:
        - snap_x_tolerance: Improved column boundary detection
        - snap_y_tolerance: Better row alignment
        - join_x_tolerance/join_y_tolerance: Handle cell spanning
        - intersection_x/y_tolerance: Better grid detection
        """
        if not HAS_PDFPLUMBER:
            return {}

        # Optimized table detection settings (based on 2025 research showing 96% accuracy)
        table_settings = {
            "vertical_strategy": "lines_strict",  # Prioritize explicit lines
            "horizontal_strategy": "lines_strict",
            "snap_x_tolerance": 5,  # Key parameter for column alignment
            "snap_y_tolerance": 5,
            "join_x_tolerance": 5,
            "join_y_tolerance": 5,
            "edge_min_length": 10,
            "min_words_vertical": 1,
            "min_words_horizontal": 1,
            "intersection_x_tolerance": 5,
            "intersection_y_tolerance": 5,
        }

        # Fallback settings for tables without explicit borders
        fallback_settings = {
            "vertical_strategy": "text",
            "horizontal_strategy": "text",
            "snap_x_tolerance": 8,
            "snap_y_tolerance": 8,
            "join_x_tolerance": 8,
            "join_y_tolerance": 8,
            "min_words_vertical": 2,
            "min_words_horizontal": 1,
        }

        tables_by_page = {}
        try:
            _pdfplumber = get_pdfplumber()
            # ``pages``: 0-based indices of one window; pdfplumber then parses
            # only those pages. Keys stay 0-based indices in the document.
            selection = None if pages is None else [index + 1 for index in pages]
            with _pdfplumber.open(str(pdf_path), pages=selection) as pdf:
                total_pages = len(pdf.pages)
                for position, page in enumerate(pdf.pages):
                    page_num = position if pages is None else page.page_number - 1
                    if check_cancel and check_cancel():
                        return {}

                    if progress_callback:
                        progress_callback(page_num + 1, total_pages, f"Detecting tables (Page {page_num + 1}/{total_pages})...")

                    # Try strict line-based detection first
                    tables = page.extract_tables(table_settings)

                    # If no tables found, try text-based detection
                    if not tables:
                        tables = page.extract_tables(fallback_settings)

                    if tables:
                        # Filter out empty or single-cell "tables"
                        valid_tables = []
                        for table in tables:
                            if table and len(table) > 1 and any(len(row) > 1 for row in table if row):
                                valid_tables.append(table)
                        if valid_tables:
                            tables_by_page[page_num] = valid_tables
        except Exception:
            if warnings is not None:
                warnings.append("PDF table extraction stopped early. Check the original tables.")
        return tables_by_page

    def extract_text_tika(self, pdf_path):
        """Extract text using Apache Tika."""
        parser = get_tika_parser()
        if not parser:
            raise ImportError("Install tika and start a local server on port 9998")
        # Never start/download a JAR or inherit an external Tika endpoint.
        from tika import tika
        tika.TikaClientOnly = True
        parsed = parser.from_buffer(
            Path(pdf_path).read_bytes(), serverEndpoint="http://127.0.0.1:9998",
            requestOptions={"timeout": (3, 60), "allow_redirects": False,
                            "proxies": {"http": "", "all": ""}})
        if not (parsed.get("content") or "").strip():
            raise ValueError("Local Tika returned no text")
        return re.sub(r'\n{3,}', '\n\n', parsed["content"]).strip()

    def extract_tables_tabula(self, pdf_path, total_pages, progress_callback=None, check_cancel=None, warnings=None,
                              pages=None):
        """Extract tables using Tabula-py (``pages``: 0-based indices of one window)."""
        if not HAS_TABULA:
            return {}
        
        tables_by_page = {}
        try:
            for page_num in (range(1, total_pages + 1) if pages is None else [i + 1 for i in pages]):
                if check_cancel and check_cancel():
                    return {}
                    
                if progress_callback:
                    progress_callback(page_num, total_pages, f"Tabula: Scanning page {page_num}...")
                
                try:
                    # lattice=True is often better for grid tables, stream=True for whitespace
                    # We accept defaults or try lattice
                    _tabula = get_tabula()
                    tables = _tabula.read_pdf(str(pdf_path), pages=str(page_num), multiple_tables=True, silent=True)
                    
                    if tables:
                        # Convert DataFrames to list of lists for consistency with pdfplumber
                        page_tables = []
                        for df in tables:
                            # Replace NaNs with empty string
                            df = df.fillna('')
                            # Get header
                            header = df.columns.tolist()
                            # Get values
                            values = df.values.tolist()
                            # Combine
                            clean_table = [header] + values
                            page_tables.append(clean_table)
                        
                        if page_tables:
                            tables_by_page[page_num - 1] = page_tables
                except Exception:
                    if warnings is not None:
                        warnings.append(f"Page {page_num}: Tabula could not extract tables.")
        except Exception:
            if warnings is not None:
                warnings.append("Tabula table extraction stopped early. Check the original tables.")
        return tables_by_page

    def table_to_markdown(self, table):
        """Convert a table to markdown format."""
        if not table or len(table) < 1:
            return ""

        # Clean up cells
        cleaned = []
        for row in table:
            cleaned_row = [str(cell).replace('\n', ' ').strip() if cell else '' for cell in row]
            cleaned.append(cleaned_row)

        if not cleaned:
            return ""

        # Build markdown table
        md_lines = []

        # Header row
        header = cleaned[0]
        md_lines.append('| ' + ' | '.join(header) + ' |')
        md_lines.append('| ' + ' | '.join(['---'] * len(header)) + ' |')

        # Data rows
        for row in cleaned[1:]:
            # Pad row if necessary
            while len(row) < len(header):
                row.append('')
            md_lines.append('| ' + ' | '.join(row[:len(header)]) + ' |')

        return '\n'.join(md_lines)

    def ocr_page(self, page, dpi=300):
        """Render in memory and bound the local Tesseract process."""
        engine = get_pytesseract()
        if not engine:
            raise RuntimeError("Tesseract OCR is unavailable")
        pix = page.get_pixmap(dpi=dpi, colorspace=self.fitz.csRGB, alpha=False)
        _canonical_tempdir()
        with get_pil_image().frombytes("RGB", (pix.width, pix.height), pix.samples) as image:
            try:
                return engine.image_to_string(image, timeout=60)
            except UnicodeDecodeError:
                # pytesseract decodes Tesseract's stderr as text; when Tesseract
                # cannot open the image it can echo binary bytes there instead.
                raise OcrFailed("Tesseract failed on this page and its error output "
                                "was not readable text") from None

    def page_to_base64(self, page, dpi=150):
        """Convert page to base64 encoded image."""
        pix = page.get_pixmap(dpi=dpi)
        img_bytes = pix.tobytes("png")
        return base64.b64encode(img_bytes).decode('utf-8')

    def extract_with_pymupdf4llm(self, pdf_path, output_path=None, extract_images=False,
                                  embed_images=False, image_dpi=150, image_format="png",
                                  page_chunks=False, progress_callback=None):
        """Extract PDF to Markdown using PyMuPDF4LLM (2025 best practice for LLM/RAG).

        PyMuPDF4LLM provides superior markdown extraction with:
        - Proper table detection and formatting
        - Header detection based on font size
        - Image extraction/embedding options
        - Reading order preservation
        - Page chunking for RAG applications

        Args:
            pdf_path: Path to PDF file
            output_path: Optional output path for images
            extract_images: Save images to disk
            embed_images: Embed images as base64 in markdown
            image_dpi: Resolution for image extraction (default 150)
            image_format: Image format (png, jpg)
            page_chunks: Return list of page chunks with metadata
            progress_callback: Progress callback function

        Returns:
            dict with 'markdown' (str or list), 'images' (list), 'metadata' (dict)
        """
        if not HAS_PYMUPDF4LLM:
            return None

        try:
            pdf_path = Path(pdf_path)
            images_dir = None

            if extract_images and output_path:
                images_dir = new_images_directory(Path(output_path))

            if progress_callback:
                progress_callback(0, 1, "Extracting with PyMuPDF4LLM...")

            # Build extraction options
            extract_options = {
                "page_chunks": page_chunks,
                "use_ocr": False,
                "write_images": extract_images,
                "embed_images": embed_images,
                "dpi": image_dpi,
                "image_format": image_format,
            }

            if images_dir:
                extract_options["image_path"] = str(images_dir)

            # Extract markdown using PyMuPDF4LLM
            _pymupdf4llm = get_pymupdf4llm()
            with _library_output_to_log():
                result = _pymupdf4llm.to_markdown(str(pdf_path), **extract_options)

            if progress_callback:
                progress_callback(1, 1, "PyMuPDF4LLM extraction complete")

            # Handle page_chunks mode vs single string
            if page_chunks and isinstance(result, list):
                # Each chunk has: text, metadata (page, images, tables, etc.)
                markdown_parts = []
                all_images = []
                for page_num, chunk in enumerate(result):
                    if isinstance(chunk, dict):
                        text = chunk.get('text', '')
                        images = chunk.get('images', [])
                        # Add page marker for citation support
                        markdown_parts.append(f"[[PAGE_START: {page_num + 1}]]\n\n{text}")
                        all_images.extend(images)
                    else:
                        markdown_parts.append(str(chunk))

                return {
                    'markdown': "\n\n---\n\n".join(markdown_parts),
                    'chunks': result,
                    'images': all_images,
                    'method': 'pymupdf4llm'
                }
            else:
                return {
                    'markdown': result if isinstance(result, str) else str(result),
                    'chunks': None,
                    'images': [],
                    'method': 'pymupdf4llm'
                }

        except Exception as e:
            logger.warning("PyMuPDF4LLM extraction failed (%s); using the per-page extractor.",
                           type(e).__name__)
            return None

    def extract_text_from_page(self, page):
        """Extract text from a PDF page with formatting."""
        blocks = page.get_text("dict")["blocks"]
        markdown_content = []

        for block in blocks:
            if block["type"] == 0:
                for line in block.get("lines", []):
                    line_text = ""
                    for span in line.get("spans", []):
                        text = span["text"]
                        flags = span["flags"]
                        is_bold = flags & 16
                        is_italic = flags & 2
                        if is_bold and is_italic:
                            text = f"***{text}***"
                        elif is_bold:
                            text = f"**{text}**"
                        elif is_italic:
                            text = f"*{text}*"
                        line_text += text
                    if line_text.strip():
                        markdown_content.append(line_text)

        return "\n".join(markdown_content)

    def detect_headers(self, page):
        """Detect potential headers based on font size analysis."""
        blocks = page.get_text("dict")["blocks"]
        font_sizes = []

        for block in blocks:
            if block["type"] == 0:
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        if span["text"].strip():
                            font_sizes.append(span["size"])

        if not font_sizes:
            return ""

        avg_size = sum(font_sizes) / len(font_sizes)
        max_size = max(font_sizes)

        markdown_lines = []
        for block in blocks:
            if block["type"] == 0:
                for line in block.get("lines", []):
                    line_text = ""
                    line_size = 0

                    for span in line.get("spans", []):
                        text = span["text"]
                        font_size = span["size"]
                        line_size = max(line_size, font_size)
                        flags = span["flags"]

                        is_bold = flags & 16
                        is_italic = flags & 2

                        if is_bold and is_italic:
                            text = f"***{text}***"
                        elif is_bold:
                            text = f"**{text}**"
                        elif is_italic:
                            text = f"*{text}*"

                        line_text += text

                    if line_text.strip():
                        if line_size >= max_size * 0.95:
                            line_text = f"# {line_text.strip('*')}"
                        elif line_size >= avg_size * 1.4:
                            line_text = f"## {line_text.strip('*')}"
                        elif line_size >= avg_size * 1.2:
                            line_text = f"### {line_text.strip('*')}"
                        markdown_lines.append(line_text)

        return "\n".join(markdown_lines)

    def is_scanned_pdf(self, pdf_path):
        """Check if PDF appears to be scanned (image-based)."""
        doc = self.fitz.open(str(pdf_path))
        text_chars = 0
        image_count = 0

        for page in doc:
            text_chars += len(page.get_text())
            image_count += len(page.get_images())

        doc.close()

        # If very little text but has images, likely scanned
        return text_chars < 100 and image_count > 0

    def _page_kind(self, page):
        text = page.get_text().strip()
        if text:
            return "scan" if len(text) < 50 and page.get_images() else "text"
        if not page.get_bboxlog():
            return "blank"
        # Some scanners store a white raster on the reverse side. Only skip
        # OCR for a uniformly white rendering. Faint marks still get OCR.
        pix = page.get_pixmap(colorspace=self.fitz.csGRAY, alpha=False)
        if pix.is_unicolor and pix.pixel(0, 0) == (255,):
            return "blank"
        return "faint" if min(pix.samples) >= 245 else "scan"

    def _try_ocr(self, page):
        try:
            return self.ocr_page(page).strip(), None
        except Exception as error:
            return "", type(error).__name__

    def _page_text(self, page, number, kind, page_text, *, use_ocr, use_vision, detect_headers, use_ai,
                   preflight, warnings, progress_callback=None, total_pages=None):
        """The per-page path for one non-blank page, after any vision attempt.

        Shared by the whole-document loop and the page-window engine so both
        produce identical text. Returns ``(text, status)``: ``ok``,
        ``failed`` (OCR failed on a scan; the text carries a review marker)
        or ``blank`` (a faint page whose OCR found nothing).
        """
        status = "ok"
        needs_scan = kind in ("scan", "faint")
        if not page_text and (use_vision or use_ocr or needs_scan):
            if progress_callback:
                progress_callback(number, total_pages, "Running local OCR...")
            page_text, error = preflight or self._try_ocr(page)
            if error:
                warnings.append(f"Page {number}: local OCR failed ({error}).")
            if not page_text and needs_scan:
                if not error and kind == "faint":
                    status = "blank"
                elif error or (use_vision and not page.get_text().strip()):
                    status = "failed"
                    page_text = f"[Page {number} extraction failed. Review the original.]\n{page.get_text()}"
                elif not page.get_text().strip():
                    warnings.append(f"Page {number}: no OCR text. Check visible content.")
        if not page_text:
            page_text = (self.detect_headers(page) if detect_headers and not use_ai
                         else self.extract_text_from_page(page))
            if not page_text.strip():
                page_text = page.get_text()
        return page_text, status

    def _with_tables(self, page_text, tables):
        if tables:
            table_md = "\n\n".join([self.table_to_markdown(t) for t in tables])
            if table_md:
                page_text += f"\n\n{table_md}"
        return page_text

    def convert_pdf_to_markdown(self, pdf_path, output_path=None, extract_images=False,
                                 detect_headers=True, progress_callback=None,
                                 use_ai=False, ai_client=None, ai_model=None,
                                 use_ocr=False, use_tables=True, use_vision=False,
                                 vision_model=None, custom_prompt=None,
                                 include_metadata=True, check_cancel=None,
                                 use_tika=False, use_tabula=False,
                                 use_pymupdf4llm=True, embed_images=False,
                                 checkpoint_dir=None, _publish=True, checkpoint_store=None):
        """Convert a PDF file to Markdown format with all features.

        2025 Best Practices Applied:
        - PyMuPDF4LLM for superior LLM/RAG-optimized extraction (default)
        - Enhanced table detection with tuned pdfplumber parameters
        - Image embedding option for self-contained markdown
        - Page markers for citation support
        """
        pdf_path = Path(pdf_path)
        cost_info = {'cost': 0, 'input_tokens': 0, 'output_tokens': 0}

        if not pdf_path.exists():
            raise FileNotFoundError(f"PDF file not found: {pdf_path}")

        # Validate file is a real PDF and not corrupt/password-protected
        try:
            _test_doc = self.fitz.open(str(pdf_path))
            if _test_doc.is_encrypted:
                _test_doc.close()
                raise PermissionError(
                    f"PDF is password-protected and cannot be opened: {pdf_path}. "
                    "Please provide an unprotected version of the file."
                )
            _page_count = len(_test_doc)
            try:
                kinds = [self._page_kind(page) for page in _test_doc]
            finally:
                _test_doc.close()
            
            if _page_count == 0:
                raise ValueError(f"PDF has no pages: {pdf_path}")
        except PermissionError:
            raise
        except ValueError:
            raise
        except Exception as e:
            if "encrypted" in str(e).lower() or "password" in str(e).lower():
                raise PermissionError(
                    f"PDF is password-protected: {pdf_path}. "
                    "Please provide an unprotected version of the file."
                ) from e
            raise ValueError(
                f"Unable to open PDF (file may be corrupt): {pdf_path}. Error: {e}"
            ) from e

        if output_path is None:
            output_path = pdf_path.with_suffix('.md')
        else:
            output_path = Path(output_path)

        if use_ai or use_vision:
            if not ai_client or not (vision_model if use_vision else ai_model):
                raise ValueError("Select an AI provider and model")
            if isinstance(ai_client, OpenRouterClient) and not isinstance(ai_client, LocalClient):
                require_cloud()
            if isinstance(ai_client, DatalabClient):
                content = ai_client.process_document(pdf_path, force_ocr=use_ocr)["content"]
                if _publish:
                    publish_output(pdf_path, output_path, content)
                cost_info.update(method='datalab', page_count=_page_count)
                return content, str(output_path), cost_info

        # Delegate local non-AI / non-Tika / non-image-extraction PDF conversions to
        # the Phase 3b page-window engine so legacy callers (DocumentConverter.convert_file)
        # get identical per-page triage, preprocessing, and Docling routing.
        if not (use_ai or use_vision or use_tika or extract_images or embed_images):
            from ..engine.pdf_engines import use_converter
            from ..engine.run import Execution, convert_pdf_pages
            from ..options import ConvertOptions
            from ..progress import CancelToken

            tables = "off" if not use_tables else ("tabula" if use_tabula else "auto")
            opts = ConvertOptions(
                force_ocr=bool(use_ocr),
                tables=tables,
                fast_path=bool(use_pymupdf4llm),
                use_tika=False,
                detect_headers=bool(detect_headers),
                include_metadata=bool(include_metadata),
                wrap_xml=False,
            )
            token = CancelToken()

            def _cb(event):
                if check_cancel and check_cancel():
                    token.cancel()
                if progress_callback:
                    progress_callback(event.current, event.total, event.message)

            with use_converter(self):
                pageset = convert_pdf_pages(
                    pdf_path,
                    pdf_path.name,
                    opts,
                    Execution(workers=1),
                    progress=_cb if (progress_callback or check_cancel) else None,
                    cancel=token,
                )
            try:
                content = pageset.text()
                failed = [n for n, s in pageset.statuses.items() if s == "failed"]
                blanks = [n for n, s in pageset.statuses.items() if s == "blank"]
                cost_info.update(
                    method=pageset.method,
                    page_count=pageset.page_count,
                    failed_pages=sorted(failed),
                    blank_pages=sorted(blanks),
                    warnings=list(pageset.warnings),
                    output_tokens=self.count_tokens(content),
                    estimated_tokens=True,
                )
            finally:
                pageset.release()
            if _publish:
                publish_output(pdf_path, output_path, content)
            return content, str(output_path), cost_info

        # Try PyMuPDF4LLM first (2025 best practice for LLM/RAG).
        # Skipped when the caller asked for OCR/vision/tika — those paths
        # need the per-page extraction loop further down.
        pymupdf4llm_result = None
        automatic = use_pymupdf4llm and HAS_PYMUPDF4LLM and not (use_tika or use_vision or use_ocr)
        preflight_ocr = {}
        if automatic and "faint" in kinds and "scan" not in kinds:
            # Confirm possible blank backs before choosing the document extractor.
            # Keep any text or error so a nonblank page never needs a second OCR pass.
            with self.fitz.open(str(pdf_path)) as probe:
                for i, kind in enumerate(kinds):
                    if kind == "faint":
                        preflight_ocr[i] = self._try_ocr(probe[i])
                        kinds[i] = "blank" if preflight_ocr[i] == ("", None) else "scan"
        blank_pages = [n for n, kind in enumerate(kinds, 1) if kind == "blank"]
        if automatic and "scan" not in kinds:
            if progress_callback:
                progress_callback(0, 1, "Using PyMuPDF4LLM (optimized for LLM/RAG)...")

            pymupdf4llm_result = self.extract_with_pymupdf4llm(
                pdf_path,
                output_path=output_path,
                extract_images=extract_images,
                embed_images=embed_images,
                page_chunks=True,  # Enable for page markers
                progress_callback=progress_callback
            )

            chunks = (pymupdf4llm_result or {}).get("chunks") or []
            if len(chunks) != _page_count or not all(
                    isinstance(chunk, dict) and (kind == "blank" or (chunk.get("text") or "").strip())
                    for chunk, kind in zip(chunks, kinds)):
                pymupdf4llm_result = None

        # Fallback to traditional extraction method
        doc = self.fitz.open(str(pdf_path))
        total_pages = len(doc)

        # Extract metadata
        metadata = None
        if include_metadata:
            metadata = self.extract_metadata(pdf_path)

        # Extract tables
        warnings = []
        tables_by_page = {}
        if use_tables and not pymupdf4llm_result:
            if use_tabula and HAS_TABULA:
                if progress_callback:
                    progress_callback(0, total_pages, "Detecting tables with Tabula...")
                tables_by_page = self.extract_tables_tabula(
                    pdf_path, total_pages, progress_callback, check_cancel, warnings)
            elif HAS_PDFPLUMBER:
                if progress_callback:
                    progress_callback(0, total_pages, "Detecting tables...")
                tables_by_page = self.extract_tables_pdfplumber(
                    pdf_path, progress_callback, check_cancel, warnings)

        # Create images directory if extracting images
        images_dir = None
        if extract_images and not pymupdf4llm_result:
            images_dir = new_images_directory(output_path)

        # Extract text from all pages
        all_text_parts = []
        total_input_tokens = 0
        total_output_tokens = 0

        failed_pages = []
        # Tika Logic
        tika_content = None
        if use_tika:
            if progress_callback:
                progress_callback(0, total_pages, "Extracting text with Tika...")
            tika_content = self.extract_text_tika(pdf_path)
            if use_vision:
                warnings.append("Vision AI skipped because Tika supplied the document text.")

        for page_num, page in enumerate(doc):
            if pymupdf4llm_result:
                break
            if check_cancel and check_cancel():
                doc.close()
                raise Exception("Conversion cancelled")

            if progress_callback:
                progress_callback(page_num + 1, total_pages, "Extracting text...")
                if check_cancel and check_cancel():
                    doc.close()
                    raise Exception("Conversion cancelled")

            page_text = ""
            number = page_num + 1
            if not tika_content and kinds[page_num] != "blank":
                if use_vision:
                    try:
                        result = ai_client.process_with_vision(self.page_to_base64(page), model=vision_model)
                        page_text = validated_text(result["content"])
                        total_input_tokens += result.get("input_tokens", 0)
                        total_output_tokens += result.get("output_tokens", 0)
                    except PermissionError:
                        raise
                    except Exception as error:
                        reason = str(error) if isinstance(error, ProviderError) else type(error).__name__
                        warnings.append(f"Page {number}: vision failed ({reason}). Trying local OCR.")
                page_text, status = self._page_text(
                    page, number, kinds[page_num], page_text, use_ocr=use_ocr, use_vision=use_vision,
                    detect_headers=detect_headers, use_ai=use_ai, preflight=preflight_ocr.get(page_num),
                    warnings=warnings, progress_callback=progress_callback, total_pages=total_pages)
                if status == "blank":
                    blank_pages.append(number)
                elif status == "failed":
                    failed_pages.append(number)

            # Insert tables from pdfplumber
            page_text = self._with_tables(page_text, tables_by_page.get(page_num))

            # Prepend page tag for citation support
            page_content_with_tag = f"[[PAGE_START: {page_num + 1}]]\n\n{page_text}"
            all_text_parts.append(page_content_with_tag)

            # Extract images if requested
            if extract_images and images_dir:
                image_list = page.get_images()
                for img_idx, img in enumerate(image_list):
                    try:
                        xref = img[0]
                        base_image = doc.extract_image(xref)
                        image_bytes = base_image["image"]
                        image_ext = base_image["ext"]
                        image_filename = f"page{page_num + 1}_img{img_idx + 1}.{image_ext}"
                        image_path = images_dir / image_filename
                        with open(image_path, "xb") as img_file:
                            img_file.write(image_bytes)
                    except Exception:
                        warnings.append(f"Page {number}: could not extract image {img_idx + 1}.")

        doc.close()

        if pymupdf4llm_result:
            markdown_content = pymupdf4llm_result["markdown"]
        else:
            markdown_content = tika_content or "\n\n---\n\n".join(all_text_parts)

        # Vision already produces Markdown. Preserve failed page markers verbatim.
        if use_ai and failed_pages:
            warnings.append(f"AI enhancement skipped for failed pages {failed_pages}."
                            if use_vision else f"AI enhancement skipped because pages {failed_pages} failed.")
        elif use_ai and len(blank_pages) == total_pages:
            warnings.append("AI enhancement skipped because all pages are blank.")
        elif use_ai and not use_vision:
            parts, total_input_tokens, total_output_tokens = self._run_ai_chunks(
                self._split_text(markdown_content), ai_client, ai_model, custom_prompt,
                check_cancel=check_cancel, progress_callback=progress_callback,
                total_pages=total_pages, checkpoint_dir=checkpoint_dir,
                checkpoint_store=checkpoint_store)
            markdown_content = "\n\n".join(parts)

        # Add metadata header
        if metadata and include_metadata:
            meta_lines = ["---"]
            if metadata['title']:
                meta_lines.append(f"title: {metadata['title']}")
            if metadata['author']:
                meta_lines.append(f"author: {metadata['author']}")
            if metadata['creation_date']:
                meta_lines.append(f"date: {metadata['creation_date']}")
            meta_lines.append(f"pages: {metadata['page_count']}")
            if pymupdf4llm_result:
                meta_lines.append("extraction_method: pymupdf4llm")
            meta_lines.append(f"source: {pdf_path.name}")
            meta_lines.append("---\n")
            markdown_content = "\n".join(meta_lines) + "\n" + markdown_content

        # Add image references
        if extract_images and images_dir:
            image_refs = []
            for img_file in sorted(images_dir.glob("*")):
                rel_path = f"{images_dir.name}/{img_file.name}"
                image_refs.append(f"![Image]({rel_path})")
            if image_refs:
                markdown_content += "\n\n## Images\n\n" + "\n\n".join(image_refs)

        # Clean up excessive newlines
        markdown_content = re.sub(r'\n{3,}', '\n\n', markdown_content)

        # Calculate cost
        cost = 0
        if ai_client and (total_input_tokens > 0 or total_output_tokens > 0):
            model_for_cost = vision_model if use_vision else ai_model
            cost = ai_client.calculate_cost(total_input_tokens, total_output_tokens, model_for_cost or ai_model)

        cost_info = {
            'cost': cost,
            'method': ('pymupdf4llm' if pymupdf4llm_result else 'tika' if tika_content
                       else 'vision' if use_vision else 'pymupdf'),
            'page_count': total_pages,
            'failed_pages': failed_pages,
            'blank_pages': sorted(blank_pages),
            'warnings': warnings,
            'input_tokens': total_input_tokens,
            'output_tokens': total_output_tokens
        }

        # Save to file
        if _publish:
            if failed_pages and output_path.exists():
                raise ValueError("Incomplete conversion. Existing output preserved.")
            publish_output(pdf_path, output_path, markdown_content)

        return markdown_content, output_path, cost_info

