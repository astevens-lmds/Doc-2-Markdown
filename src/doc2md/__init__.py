"""doc2md: local-first conversion of legal and medical documents to Markdown.

Importing this package is cheap: it loads no PDF engine, OCR, Tk, chromadb or
torch. Heavy modules load on first use.

    from doc2md import convert, ConvertOptions
    result = convert("record.pdf", ConvertOptions())
    print(result.status, [p.status for p in result.pages])
"""
import os as _os
# Local-only: ONNX Runtime (pulled in by PyMuPDF layout and ChromaDB) enables
# Microsoft 1DS telemetry by default on macOS. It must be off before any import
# that can load onnxruntime. Set unconditionally; do not let callers re-enable it.
_os.environ["ORT_DISABLE_TELEMETRY"] = "1"
# Hugging Face Hub / Transformers (Docling, sentence-transformers, rag-local)
# must never make registry, update, or telemetry requests. Models must already be on disk.
_os.environ["HF_HUB_OFFLINE"] = "1"
_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_DISABLE_UPDATE_CHECK"] = "1"
_os.environ["TRANSFORMERS_OFFLINE"] = "1"
_os.environ["DO_NOT_TRACK"] = "1"
_os.environ["OTEL_SDK_DISABLED"] = "true"

import logging

__version__ = "3.2.0a2"
__version_date__ = "2026-12-31"

logging.getLogger(__name__).addHandler(logging.NullHandler())

from .errors import (  # noqa: E402
    Cancelled, CloudDisabled, ConversionFailed, CorruptDocument, Doc2MdError, DocumentNotFound,
    EncryptedDocument, InvalidOptions, MissingDependency, ProviderError, SourceUnreadable,
    UnsupportedFormat,
)
from .options import AiOptions, ConvertOptions  # noqa: E402
from .progress import CancelToken, ProgressEvent  # noqa: E402
from .results import ConversionResult, InspectReport, PageReport, SourceInfo, Usage  # noqa: E402
from .api import IMAGE_EXTENSIONS, SUPPORTED_EXTENSIONS, convert, inspect  # noqa: E402
from .engine.run import Execution  # noqa: E402

__all__ = [
    "__version__", "convert", "inspect", "IMAGE_EXTENSIONS", "SUPPORTED_EXTENSIONS",
    "ConvertOptions", "AiOptions", "ConversionResult", "PageReport", "SourceInfo", "Usage",
    "InspectReport", "ProgressEvent", "CancelToken", "Execution",
    "Doc2MdError", "DocumentNotFound", "UnsupportedFormat", "EncryptedDocument", "CorruptDocument",
    "MissingDependency", "Cancelled", "CloudDisabled", "ConversionFailed", "ProviderError",
    "InvalidOptions", "SourceUnreadable",
]
