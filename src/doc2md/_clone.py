"""Copy-on-write clones for private source snapshots.

On APFS a clone (``fclonefileat``) is instant and takes no extra space until
either file changes, yet it is a separate file: later writes to the original
never reach it. doc2md hashes the clone itself, so the digest still describes
exactly the bytes that are converted. Anywhere else (another volume, exFAT,
Linux) :func:`clone_fd` returns False and the caller falls back to a
streaming copy.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys

_AT_FDCWD = -2            # macOS <sys/fcntl.h>
_CLONE_NOFOLLOW = 0x0001
_CLONE_NOOWNERCOPY = 0x0002
_fclonefileat = None


def _disabled() -> bool:
    """``DOC2MD_NO_CLONE=1`` forces the streaming copy (tests, other volumes)."""
    return os.environ.get("DOC2MD_NO_CLONE") == "1"


def _function():
    global _fclonefileat
    if _fclonefileat is None:
        _fclonefileat = False
        if sys.platform == "darwin":
            try:
                libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
                function = libc.fclonefileat
                function.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
                function.restype = ctypes.c_int
                _fclonefileat = function
            except (OSError, AttributeError):
                _fclonefileat = False
    return _fclonefileat


def available() -> bool:
    return not _disabled() and bool(_function())


def clone_fd(source_fd: int, destination) -> bool:
    """Clone the open regular file ``source_fd`` to the new path ``destination``.

    Returns True on success. Returns False when cloning is unsupported here
    (not macOS, not APFS, another volume); the destination is then absent.
    The clone never replaces an existing file (EEXIST raises).
    """
    function = _function()
    if _disabled() or not function:
        return False
    result = function(source_fd, _AT_FDCWD, os.fsencode(destination), _CLONE_NOFOLLOW | _CLONE_NOOWNERCOPY)
    if result == 0:
        return True
    error = ctypes.get_errno()
    import errno
    if error == errno.EEXIST:
        raise FileExistsError(error, os.strerror(error), str(destination))
    return False
