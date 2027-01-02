"""Folder containment by filesystem identity, not by spelling.

On macOS's default case-insensitive, normalisation-insensitive volumes
``Demo``, ``demo`` and a decomposed ``Démo`` can name one folder. String or
``Path.resolve()`` comparisons miss that; comparing ``(st_dev, st_ino)`` of the
existing folder and of every existing ancestor of a prospective path does not.
"""
from __future__ import annotations

import os
from pathlib import Path

from . import _safe_files as fs


APPLEDOUBLE_MAGIC = b"\x00\x05\x16\x07"


def is_appledouble(name, dir_fd=None):
    """True for a macOS ``._name`` metadata companion (AppleDouble header verified).

    macOS writes one beside every file it copies to exFAT, FAT or SMB volumes to
    hold extended attributes. It is not a document: ``._record.pdf`` must not be
    converted as input. A file merely named ``._*`` without the header is kept.
    """
    if not os.path.basename(os.fspath(name)).startswith("._"):
        return False
    try:
        # O_NONBLOCK: opening a FIFO named ._x.pdf must never wait for a writer.
        fd = fs.open(name, os.O_RDONLY | fs.NONBLOCK | fs.NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        return False
    try:
        import stat as _stat
        info = fs.fstat(fd)
        # Checked on the open descriptor: a link added after any earlier path check
        # still stops the read.
        if not _stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
        return os.read(fd, 4) == APPLEDOUBLE_MAGIC
    except OSError:
        return False
    finally:
        fs.close(fd)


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
