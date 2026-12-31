"""Compatibility shim: the code now lives in the ``doc2md`` package (src/doc2md).

``import pdf_to_markdown`` keeps working for the Flask app, the desktop app
and the tests. ``python pdf_to_markdown.py`` still starts the desktop app.
This shim is removed in v4.0.
"""
import sys
from pathlib import Path

try:
    import doc2md  # noqa: F401
except ImportError:  # running from a source checkout or the app bundle
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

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
