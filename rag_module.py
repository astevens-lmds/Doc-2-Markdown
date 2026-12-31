"""Compatibility shim: the RAG code now lives in ``doc2md.rag`` (install the [rag] extra).

Removed in v4.0.
"""
import sys
from pathlib import Path

try:
    import doc2md  # noqa: F401
except ImportError:  # running from a source checkout or the app bundle
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from doc2md import _compat  # noqa: E402

_compat.install(__name__, ["doc2md.rag"])
