#!/usr/bin/env python3
"""Compatibility shim: batch conversion now lives in ``doc2md.batch``.

Prefer the ``doc2md batch`` command. ``python batch_convert.py DIR`` keeps
working with the v2 options. This shim is removed in v4.0.
"""
import sys
from pathlib import Path

try:
    import doc2md  # noqa: F401
except ImportError:  # running from a source checkout
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from doc2md import _compat  # noqa: E402

_compat.install(__name__, ["doc2md.batch", "doc2md._deps"])

if __name__ == '__main__':
    from doc2md.batch import main
    sys.exit(main())
