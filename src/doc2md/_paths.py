"""Folder containment by filesystem identity, not by spelling.

On macOS's default case-insensitive, normalisation-insensitive volumes
``Demo``, ``demo`` and a decomposed ``Démo`` can name one folder. String or
``Path.resolve()`` comparisons miss that; comparing ``(st_dev, st_ino)`` of the
existing folder and of every existing ancestor of a prospective path does not.
"""
from __future__ import annotations

import os
from pathlib import Path


def identity(path):
    st = os.stat(path)
    return st.st_dev, st.st_ino


def _chain(path):
    """``path`` with existing links resolved, then each of its ancestors."""
    start = Path(path).expanduser().resolve()
    return [start, *start.parents]


def is_within(path, root) -> bool:
    """True if ``path`` (existing or not) is ``root`` or lies inside it.

    ``root`` is compared by identity when it exists, so case and Unicode
    aliases and symbolic links are caught. A missing ``root`` falls back to
    comparing resolved paths.
    """
    try:
        root_id = identity(root)
    except OSError:
        resolved = Path(root).expanduser().resolve()
        return any(folder == resolved for folder in _chain(path))
    for folder in _chain(path):
        try:
            if identity(folder) == root_id:
                return True
        except OSError:
            continue
    return False


def same_folder(a, b) -> bool:
    return is_within(a, b) and is_within(b, a)
