"""Optional-dependency discovery and lazy imports (moved from pdf_to_markdown.py)."""
import platform
import shutil
import subprocess

# Monkey patch subprocess.Popen to suppress console window on Windows
if platform.system() == "Windows":
    _original_Popen = subprocess.Popen

    class NoConsolePopen(_original_Popen):
        def __init__(self, args, **kwargs):
            if 'startupinfo' not in kwargs:
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = subprocess.SW_HIDE
                kwargs['startupinfo'] = startupinfo
            super().__init__(args, **kwargs)
    
    subprocess.Popen = NoConsolePopen
# ============================================================================
# LAZY IMPORT SYSTEM - Performance Optimization
# Heavy dependencies are imported only when needed to speed up app startup
# ============================================================================

# Availability flags (checked at startup, imports deferred)
HAS_PDFPLUMBER = False
HAS_TESSERACT = False
HAS_DOCX = False
HAS_MSG = False
HAS_DND = False
HAS_TIKA = False
HAS_TABULA = False
HAS_PYMUPDF4LLM = False
HAS_TIKTOKEN = False
HAS_EPUB = False
HAS_MOBI = False
HAS_RAG = False
HAS_CHROMADB = False
HAS_NUMPY = False

# Lazy-loaded module cache
_lazy_modules = {}

def _lazy_import(module_name, package=None):
    """Lazy import a module only when first accessed."""
    cache_key = f"{package}.{module_name}" if package else module_name
    if cache_key not in _lazy_modules:
        import importlib
        try:
            if package:
                _lazy_modules[cache_key] = importlib.import_module(module_name, package)
            else:
                _lazy_modules[cache_key] = importlib.import_module(module_name)
        except ImportError:
            _lazy_modules[cache_key] = None
    return _lazy_modules[cache_key]

# Quick availability checks (fast - no heavy imports)
def _check_availability():
    """Quick check which optional packages are available."""
    global HAS_PDFPLUMBER, HAS_TESSERACT, HAS_DOCX, HAS_MSG, HAS_DND
    global HAS_TIKA, HAS_TABULA, HAS_PYMUPDF4LLM, HAS_TIKTOKEN
    global HAS_EPUB, HAS_MOBI, HAS_RAG, HAS_CHROMADB, HAS_NUMPY

    import importlib.util

    HAS_PDFPLUMBER = importlib.util.find_spec("pdfplumber") is not None
    HAS_TESSERACT = importlib.util.find_spec("pytesseract") is not None
    HAS_DOCX = importlib.util.find_spec("docx") is not None
    HAS_MSG = importlib.util.find_spec("extract_msg") is not None
    try:
        HAS_DND = importlib.util.find_spec("tkinterdnd2") is not None
    except (ValueError, ModuleNotFoundError):
        HAS_DND = False
    HAS_TIKA = importlib.util.find_spec("tika") is not None
    HAS_TABULA = importlib.util.find_spec("tabula") is not None
    HAS_PYMUPDF4LLM = importlib.util.find_spec("pymupdf4llm") is not None
    HAS_TIKTOKEN = importlib.util.find_spec("tiktoken") is not None
    HAS_EPUB = importlib.util.find_spec("ebooklib") is not None
    HAS_MOBI = importlib.util.find_spec("mobi") is not None
    HAS_NUMPY = importlib.util.find_spec("numpy") is not None

    HAS_RAG = importlib.util.find_spec("doc2md.rag") is not None
    HAS_CHROMADB = importlib.util.find_spec("chromadb") is not None

# Run availability check at startup (fast)
_check_availability()

# Lazy import functions for heavy modules (called only when needed)
def get_pdfplumber():
    """Get pdfplumber module (lazy loaded)."""
    return _lazy_import("pdfplumber") if HAS_PDFPLUMBER else None

def get_pytesseract():
    """Get pytesseract module (lazy loaded)."""
    return _lazy_import("pytesseract") if HAS_TESSERACT else None

def get_pil_image():
    """Get PIL.Image module (lazy loaded)."""
    if HAS_TESSERACT:
        return _lazy_import("PIL.Image")
    return None

def get_docx():
    """Get python-docx Document class (lazy loaded)."""
    if HAS_DOCX:
        docx = _lazy_import("docx")
        return docx.Document if docx else None
    return None

def get_extract_msg():
    """Get extract_msg module (lazy loaded)."""
    return _lazy_import("extract_msg") if HAS_MSG else None

def get_tika_parser():
    """Get tika parser (lazy loaded)."""
    if HAS_TIKA:
        tika = _lazy_import("tika")
        if tika:
            from tika import parser
            return parser
    return None

def get_tabula():
    """Get tabula module (lazy loaded)."""
    return _lazy_import("tabula") if HAS_TABULA else None

def get_pymupdf4llm():
    """Get pymupdf4llm module (lazy loaded)."""
    return _lazy_import("pymupdf4llm") if HAS_PYMUPDF4LLM else None

def get_tiktoken():
    """Get tiktoken module (lazy loaded)."""
    return _lazy_import("tiktoken") if HAS_TIKTOKEN else None

def get_ebooklib():
    """Get ebooklib module (lazy loaded)."""
    return _lazy_import("ebooklib") if HAS_EPUB else None

def get_mobi():
    """Get mobi module (lazy loaded)."""
    return _lazy_import("mobi") if HAS_MOBI else None

def get_rag_module():
    """Get RAG module components (lazy loaded)."""
    if HAS_RAG:
        try:
            from .rag import (
                RAGChunker, EmbeddingClient, VectorStore, SimpleVectorStore,
                HybridRetriever, get_vector_store, vectorize_markdown_file
            )
            return {
                'RAGChunker': RAGChunker,
                'EmbeddingClient': EmbeddingClient,
                'VectorStore': VectorStore,
                'SimpleVectorStore': SimpleVectorStore,
                'HybridRetriever': HybridRetriever,
                'get_vector_store': get_vector_store,
                'vectorize_markdown_file': vectorize_markdown_file
            }
        except ImportError:
            pass
    return None

def check_dependencies():
    """Check required dependencies."""
    import importlib.util
    required = {"pymupdf": "PyMuPDF", "PIL": "Pillow", "docx": "python-docx",
                "extract_msg": "extract-msg", "ebooklib": "ebooklib", "mobi": "mobi",
                "pytesseract": "pytesseract"}
    missing = [package for name, package in required.items()
               if importlib.util.find_spec(name) is None]
    if not shutil.which("tesseract"):
        missing.append("Tesseract OCR executable")
    return missing

