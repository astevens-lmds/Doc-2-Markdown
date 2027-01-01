"""Compatibility shim: the code now lives in the ``doc2md`` package (src/doc2md).

``import pdf_to_markdown`` keeps working for the Flask app, the desktop app
and the tests. ``python pdf_to_markdown.py`` still starts the desktop app.
This shim is removed in v4.0.
"""
import os as _os
# Local-only: ONNX Runtime (pulled in by PyMuPDF layout and ChromaDB) enables
# Microsoft 1DS telemetry by default on macOS. It must be off before any import
# that can load onnxruntime. Set unconditionally; do not let callers re-enable it.
_os.environ["ORT_DISABLE_TELEMETRY"] = "1"
# Hugging Face Hub (sentence-transformers, rag-local) makes registry and telemetry
# requests even with local_files_only=True. Models must already be on disk.
_os.environ["HF_HUB_OFFLINE"] = "1"
_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_DISABLE_UPDATE_CHECK"] = "1"
_os.environ["TRANSFORMERS_OFFLINE"] = "1"
_os.environ["DO_NOT_TRACK"] = "1"
_os.environ["OTEL_SDK_DISABLED"] = "true"

import sys
from pathlib import Path

# Prefer the package beside this file. A wheel of another version installed in
# the same interpreter would otherwise supply the code and a different data
# folder (settings from one place, jobs from another).
_SRC = Path(__file__).resolve().parent / "src"
if (_SRC / "doc2md" / "__init__.py").is_file():
    _loaded = sys.modules.get("doc2md")
    if _loaded is not None and Path(getattr(_loaded, "__file__", "") or "").resolve().parent != _SRC / "doc2md":
        raise ImportError(f"A different doc2md is already imported ({_loaded.__file__}). "
                          f"Start this checkout's app in a fresh interpreter.")
    if str(_SRC) not in sys.path[:1]:
        sys.path.insert(0, str(_SRC))

from doc2md import _compat  # noqa: E402

_compat.install(__name__, [
    "doc2md",
    "doc2md._deps",
    "doc2md.config",
    "doc2md.errors",
    "doc2md.providers",
    "doc2md.export",
    "doc2md.index",
    "doc2md.readers.converter",
    "doc2md.readers.pdf",
    "doc2md.gui.tk_app",
])

if __name__ == "__main__":
    from doc2md.gui.tk_app import main
    main()
