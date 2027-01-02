"""No-follow file operations shared by the converters, publishers and servers.

POSIX uses the original *at operations. Windows pins every directory component
without delete sharing, checks reparse tags without following links, and
checks the final handle path before handing a binary descriptor to Python.
Only single components are accepted relative to a pin. No process-wide patches.
"""
from __future__ import annotations

import errno
import hashlib
import os
import re
import secrets
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

WINDOWS = os.name == "nt"
DIRECTORY = getattr(os, "O_DIRECTORY", 1 << 29)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
NONBLOCK = getattr(os, "O_NONBLOCK", 0)

if WINDOWS:
    import ctypes
    import msvcrt
    import pywintypes
    import win32api
    import win32con as wc
    import win32file as wf
    import win32security as ws
else:
    import fcntl


_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CLOCK\$|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)


def valid_windows_name(name):
    return bool(name and not name.endswith((" ", "."))
                and not re.search(r'[\x00-\x1f<>:"/\\|?*]', name)
                and not _DEVICE.fullmatch(name.partition(".")[0].rstrip()))


def local_data():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Doc-2-Markdown"


def _unsafe_reparse(attributes, tag):
    # MS-FSCC: IO_REPARSE_TAG_CLOUD and CLOUD_1 through CLOUD_F vary
    # only in bits 12..15. Unknown/missing tags fail closed. In particular
    # never accept a name surrogate (symlink, junction or volume mount).
    if not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return not isinstance(tag, int) or bool(tag & 0x20000000) or (tag & ~0xF000) != 0x9000001A


def reparse(info):
    """Whether a directory entry must be excluded from a no-follow walk."""
    return _unsafe_reparse(getattr(info, "st_file_attributes", 0), getattr(info, "st_reparse_tag", 0))


def _handle_tag(handle):
    # FileAttributeTagInfo (9) is two DWORDs. Query the actual open object,
    # never a second lookup by path that could refer to a different file.
    info = (ctypes.c_uint32 * 2)()
    if not ctypes.windll.kernel32.GetFileInformationByHandleEx(
            ctypes.c_void_p(int(handle)), 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError()
    return info[1]


def linked(path):
    if not WINDOWS:
        return path.is_symlink()
    try:
        return reparse(os.lstat(path))
    except FileNotFoundError:
        return False


def _absolute(path):
    # Reject device namespaces, ADS and ambiguous Win32 names *before*
    # normalization. Only this module introduces extended-length prefixes.
    p = Path(path)
    if (p.drive.startswith(("\\\\?", "\\\\."))
            or bool(p.drive) != bool(p.root)
            or any(not valid_windows_name(n) for n in p.parts[bool(p.anchor):])):
        raise PermissionError(errno.EACCES, "Unsafe Windows path", str(p))
    return p.absolute()


def _extended(path):
    name = str(path)
    if name.startswith("\\\\"):
        return "\\\\?\\UNC\\" + name[2:]
    return "\\\\?\\" + name


def _call(fn, *args):
    try:
        return fn(*args)
    except pywintypes.error as exc:
        raise ctypes.WinError(exc.winerror) from None


def _retry(fn, *args):
    for delay in (0.025, 0.075, 0.15, None):
        try:
            return fn(*args)
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            if delay is None:
                raise PermissionError(errno.EACCES, "File in use or access denied. Check permissions and close other programs before retrying.",
                                      str(args[0])) from exc
            time.sleep(delay)


def _user():
    token = ws.OpenProcessToken(win32api.GetCurrentProcess(), wc.TOKEN_QUERY)
    try:
        return ws.GetTokenInformation(token, ws.TokenUser)[0]
    finally:
        token.Close()


def _attributes(directory=False):
    sid = ws.ConvertSidToStringSid(_user())
    inherit = "OICI" if directory else ""
    sa = pywintypes.SECURITY_ATTRIBUTES()
    sa.bInheritHandle = False
    sa.SECURITY_DESCRIPTOR = ws.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:{sid}D:P(A;{inherit};FA;;;{sid})", ws.SDDL_REVISION_1)
    return sa


def _handle(ref):
    return ref.handles[-1] if isinstance(ref, _Directory) else msvcrt.get_osfhandle(ref)


def _access(ref, private):
    mask = wc.OWNER_SECURITY_INFORMATION | wc.DACL_SECURITY_INFORMATION
    sd = _call(ws.GetSecurityInfo, _handle(ref), ws.SE_FILE_OBJECT, mask)
    user = _user()
    if sd.GetSecurityDescriptorOwner() != user:
        return False
    if not private:
        return True
    acl = sd.GetSecurityDescriptorDacl()
    if acl is None or acl.GetAceCount() != 1:
        return False
    (kind, flags), rights, sid = acl.GetAce(0)
    return (kind == 0 and sid == user and rights & wf.FILE_ALL_ACCESS == wf.FILE_ALL_ACCESS
            and (not isinstance(ref, _Directory) or flags & 3 == 3))


def private(ref, info, *, forbidden=0o077):
    if WINDOWS:
        return _access(ref, True)
    return info.st_uid == os.geteuid() and not info.st_mode & forbidden


def owned(path, info):
    if not WINDOWS:
        return info.st_uid == os.geteuid()
    if reparse(info):
        return False
    ref = open(path, DIRECTORY if stat.S_ISDIR(info.st_mode) else os.O_RDONLY)
    try:
        return _access(ref, False)
    finally:
        close(ref)


UNSUPPORTED_FOLDER = ("Windows could not verify this path. Links, junctions, mount points and unknown "
                      "reparse tags are refused. Copy the file to a local folder.")
PRIVATE_FOLDER_HINT = ("Use a new folder on local NTFS and let doc2md create it with owner-only permissions. "
                       "If the folder was created in advance, close doc2md and rename it first. Keep its contents.")


def _check(handle, path, directory, *, anchor=False):
    attributes = _call(wf.GetFileInformationByHandle, handle)[0]
    if attributes & wc.FILE_ATTRIBUTE_REPARSE_POINT and _unsafe_reparse(attributes, _handle_tag(handle)):
        raise PermissionError(errno.EACCES, UNSUPPORTED_FOLDER, str(path))
    if directory is not None and bool(attributes & wc.FILE_ATTRIBUTE_DIRECTORY) != directory:
        raise PermissionError(errno.EACCES, "Refusing a link or unexpected file type", str(path))
    final = _call(wf.GetFinalPathNameByHandle, handle, 0)
    if os.path.normcase(final.rstrip("\\")) == os.path.normcase(_extended(path).rstrip("\\")):
        return path
    # A mapped drive may name a subfolder of a share, and SUBST can
    # name a local subfolder. Only a drive anchor can change namespaces.
    # An 8.3 component may expand, but must name the very same object.
    if (anchor and not path.drive.startswith("\\\\")) or "~" in path.name:
        try:
            if final.startswith("\\\\?\\") and os.path.samefile(final, _extended(path)):
                name = "\\\\" + final[8:] if final[:8].upper() == "\\\\?\\UNC\\" else final[4:]
                resolved = Path(name)
                if resolved.is_absolute() and (anchor or resolved.parent == path.parent):
                    return _absolute(resolved)
        except OSError:
            pass
    raise PermissionError(errno.EACCES, UNSUPPORTED_FOLDER, str(path))


class _Directory:
    """Parent and child share references to handles until both pins close."""

    def __init__(self, path, parent=None):
        path = _absolute(path)
        self.handles = list(parent.handles) if parent else []
        # Resolve the anchor just once. All subsequent opens, creates and
        # renames use the pinned spelling, even if the letter is reassigned.
        self.path = parent.path if parent else Path(path.anchor)
        parts = [path.name] if parent else path.parts
        for index, name in enumerate(parts):
            anchor = parent is None and index == 0
            part = self.path if anchor else self.path / name
            # FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES. Holding only metadata
            # access would not participate in Windows sharing checks.
            # A rename opens the destination parent for adding a child.
            # Allow that write, but never share DELETE on a pinned directory.
            handle = _call(wf.CreateFile, _extended(part), 0x81 | wc.READ_CONTROL,
                           wc.FILE_SHARE_READ | wc.FILE_SHARE_WRITE, None, wc.OPEN_EXISTING,
                           wc.FILE_FLAG_BACKUP_SEMANTICS | wf.FILE_FLAG_OPEN_REPARSE_POINT, None)
            self.handles.append(handle)
            self.path = _check(handle, part, True, anchor=anchor)

    def child(self, name):
        if not self.handles or not valid_windows_name(str(name)):
            raise PermissionError(errno.EACCES, "Expected a plain file name", str(name))
        return self.path / name


@contextmanager
def pin(path):
    if not WINDOWS:
        yield None
        return
    ref = _Directory(path)
    try:
        yield ref
    finally:
        close(ref)


def stable_path(path):
    """Freeze a Windows drive mapping across multi-step publication."""
    if not WINDOWS:
        return path
    absolute = _absolute(path)
    with pin(absolute.anchor) as root:
        if root.path != Path(absolute.anchor):
            return root.path.joinpath(*absolute.parts[1:])
    return path


def resolved_directory(path):
    """Resolve an approved root through a no-follow directory walk."""
    if WINDOWS:
        with pin(path) as ref:
            return ref.path
    return path.resolve(strict=True)


def entry_info(path):
    """Classify the entry itself in the same namespace as its handle."""
    return os.lstat(_extended(_absolute(path))) if WINDOWS else path.lstat()


def checked_path(path, *, missing=False):
    """Resolve the existing prefix without a second, following realpath on SMB.

    Pin every parent. For an existing leaf use a metadata handle, which
    neither reads a placeholder nor needs to open an export for data access.
    A missing suffix is allowed only after all components pass _absolute.
    """
    if not WINDOWS:
        return path.resolve(strict=not missing)
    path = _absolute(path)
    if path == path.parent:
        return resolved_directory(path)
    parent = _Directory(path.anchor)
    try:
        for index, name in enumerate(path.parts[1:-1], 1):
            try:
                parent = _Directory(parent.child(name), parent)
            except FileNotFoundError:
                if missing:
                    return parent.path.joinpath(*path.parts[index:])
                raise
        leaf = parent.child(path.name)
        try:
            handle = _call(wf.CreateFile, _extended(leaf), 0x80,
                           wc.FILE_SHARE_READ | wc.FILE_SHARE_WRITE | wc.FILE_SHARE_DELETE,
                           None, wc.OPEN_EXISTING,
                           wc.FILE_FLAG_BACKUP_SEMANTICS | wf.FILE_FLAG_OPEN_REPARSE_POINT, None)
        except FileNotFoundError:
            if missing:
                return leaf
            raise
        try:
            return _check(handle, leaf, None)
        finally:
            handle.Close()
    finally:
        close(parent)


def map_root(path, aliases):
    """Translate only configured aliases, without probing an untrusted drive."""
    for alias, resolved in aliases.items():
        if alias != resolved and path.is_relative_to(alias):
            return resolved / path.relative_to(alias)
    return path


def validate(path, *, missing=False):
    """Reject unsafe spellings and any existing reparse ancestor before resolve()."""
    if WINDOWS:
        p = _absolute(path)
        for part in [*reversed(p.parents), p]:
            try:
                if reparse(os.lstat(_extended(part))):
                    raise PermissionError(errno.EACCES, UNSUPPORTED_FOLDER, str(part))
            except FileNotFoundError:
                if missing:
                    break
                raise
    return path


@contextmanager
def _parent(path, dir_fd):
    if dir_fd is not None:
        yield dir_fd.child(path)
    else:
        path = _absolute(path)
        with pin(path.parent) as parent:
            yield parent.child(path.name)


def open(path, flags, mode=0o777, *, dir_fd=None):
    if not WINDOWS:
        return os.open(path, flags, mode, dir_fd=dir_fd)
    if flags & DIRECTORY:
        return _Directory(dir_fd.child(path), dir_fd) if dir_fd else _Directory(path)
    write = flags & (os.O_WRONLY | os.O_RDWR)
    access = wc.GENERIC_WRITE if write else wc.GENERIC_READ
    if flags & os.O_RDWR:
        access |= wc.GENERIC_READ
    create = flags & os.O_CREAT
    disposition = (wc.CREATE_NEW if flags & os.O_EXCL else wc.OPEN_ALWAYS) if create else wc.OPEN_EXISTING
    with _parent(path, dir_fd) as target:
        try:
            handle = _call(wf.CreateFile, _extended(target), access | wc.READ_CONTROL,
                           wc.FILE_SHARE_READ | wc.FILE_SHARE_WRITE | wc.FILE_SHARE_DELETE,
                           _attributes() if create else None, disposition, wf.FILE_FLAG_OPEN_REPARSE_POINT, None)
        except PermissionError as error:
            # CREATE_NEW can report ACCESS_DENIED for a directory at a lock
            # path. Report the collision so the caller classifies it by lstat.
            if disposition == wc.CREATE_NEW and os.path.lexists(_extended(target)):
                raise FileExistsError(errno.EEXIST, "File exists", str(target)) from error
            raise
        try:
            _check(handle, target, False)
            if create and not flags & os.O_EXCL and _call(wf.GetFileInformationByHandle, handle)[7] != 1:
                raise PermissionError("Refusing a multiply linked private file")
            fd = msvcrt.open_osfhandle(int(handle), os.O_BINARY | (flags & (os.O_APPEND | os.O_RDWR | os.O_WRONLY)))
            handle.Detach()
            return fd
        except BaseException:
            handle.Close()
            raise


def close(ref):
    if isinstance(ref, _Directory):
        ref.handles.clear()
    else:
        os.close(ref)


def fstat(ref):
    return os.stat(_extended(ref.path), follow_symlinks=False) if isinstance(ref, _Directory) else os.fstat(ref)


def stat_at(name, *, dir_fd, follow_symlinks=False):
    if not WINDOWS:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
    info = os.lstat(_extended(dir_fd.child(name)))
    return info


def listdir(ref):
    return os.listdir(_extended(ref.path) if isinstance(ref, _Directory) else ref)


def scandir(ref):
    return os.scandir(_extended(ref.path) if isinstance(ref, _Directory) else ref)


def fwalk(top, *, dir_fd):
    if not WINDOWS:
        yield from os.fwalk(top, dir_fd=dir_fd)
        return
    dirs, files = [], []
    with scandir(dir_fd) as entries:
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if reparse(info) and stat.S_ISDIR(info.st_mode):
                continue
            (dirs if stat.S_ISDIR(info.st_mode) else files).append(entry.name)
    yield top, dirs, files, dir_fd
    for name in dirs:
        try:
            child = open(name, DIRECTORY, dir_fd=dir_fd)
        except OSError:
            continue
        try:
            yield from fwalk(os.path.join(top, name), dir_fd=child)
        finally:
            close(child)


def mkdir(path, mode=0o777, *, dir_fd=None, private=True):
    if not WINDOWS:
        return os.mkdir(path, mode, dir_fd=dir_fd)
    with _parent(path, dir_fd) as target:
        _call(wf.CreateDirectory, _extended(target), _attributes(directory=True) if private else None)


def makedirs(path, *, private=True):
    path = Path(path)
    if not WINDOWS:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return
    path = _absolute(path)
    if not path.is_dir():
        if path == path.parent:
            raise FileNotFoundError(str(path))
        makedirs(path.parent, private=private)
        try:
            mkdir(path, 0o700, private=private)
        except FileExistsError:
            pass
    with pin(path):
        pass


def export_acl(path, identity, *, directory=False, private=False, restore=None):
    """Change only the renamed NTFS object. Return its old descriptor for rollback.

    Same-volume moves retain the source DACL. Unprotecting an empty DACL
    discards stage permissions and inherits the destination's entries. Members
    of a volume set start protected and must each be reset separately.
    """
    with _parent(path, None) as target:
        handle = _call(wf.CreateFile, _extended(target), wc.READ_CONTROL | wc.WRITE_DAC | 0x81,
                       wc.FILE_SHARE_READ | wc.FILE_SHARE_WRITE, None, wc.OPEN_EXISTING,
                       wc.FILE_FLAG_BACKUP_SEMANTICS | wf.FILE_FLAG_OPEN_REPARSE_POINT, None)
        try:
            _check(handle, target, directory)
            info = os.lstat(_extended(target))
            if (info.st_dev, info.st_ino) != identity or (not directory and info.st_nlink != 1):
                raise PermissionError(errno.EACCES, "Export changed before setting permissions", str(path))
            old = _call(ws.GetSecurityInfo, handle, ws.SE_FILE_OBJECT, ws.DACL_SECURITY_INFORMATION)
            if restore is not None:
                acl = restore.GetSecurityDescriptorDacl()
                protected = restore.GetSecurityDescriptorControl()[0] & ws.SE_DACL_PROTECTED
            elif private:
                acl = _attributes().SECURITY_DESCRIPTOR.GetSecurityDescriptorDacl()
                protected = True
            else:
                acl = ws.ACL()
                protected = False
            flag = (ws.PROTECTED_DACL_SECURITY_INFORMATION if protected
                    else ws.UNPROTECTED_DACL_SECURITY_INFORMATION)
            _call(ws.SetSecurityInfo, handle, ws.SE_FILE_OBJECT, ws.DACL_SECURITY_INFORMATION | flag,
                  None, None, acl, None)
            return old
        finally:
            handle.Close()


def chmod(path, mode, **kwargs):
    if not WINDOWS:
        return os.chmod(path, mode, **kwargs)
    ref = open(path, DIRECTORY if mode == 0o700 else os.O_RDONLY)
    try:
        fchmod(ref, mode)
    finally:
        close(ref)


def fchmod(ref, mode):
    if not WINDOWS:
        return os.fchmod(ref, mode)
    if not _access(ref, True):
        raise PermissionError("Expected a private owner-only ACL")


def replace(source, target, *, src_dir_fd=None, dst_dir_fd=None):
    if not WINDOWS:
        if src_dir_fd is None and dst_dir_fd is None:
            return os.replace(source, target)
        return os.rename(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
    with _parent(source, src_dir_fd) as src, _parent(target, dst_dir_fd) as dst:
        _retry(os.replace, _extended(src), _extended(dst))


def replace_claim(source, target, intact):
    """Pin both parents before checking an SMB claim. Recheck on every retry."""
    with _parent(source, None) as src, _parent(target, None) as dst:
        def move(source_name, target_name):
            if not intact(dst):
                raise FileExistsError(errno.EEXIST, "Output appeared while publishing", str(dst))
            os.replace(source_name, target_name)

        _retry(move, _extended(src), _extended(dst))


def unlink(name, *, dir_fd=None):
    if not WINDOWS:
        return os.unlink(name, dir_fd=dir_fd)
    with _parent(name, dir_fd) as path:
        _retry(os.unlink, _extended(path))


def rmdir(name, *, dir_fd=None):
    if not WINDOWS:
        return os.rmdir(name, dir_fd=dir_fd)
    with _parent(name, dir_fd) as path:
        _retry(os.rmdir, _extended(path))


def lock(fd, *, wait=True, unlock=False):
    if not WINDOWS:
        return fcntl.flock(fd, fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
    # Lock beyond the owner JSON. Windows byte-range locks also block reads.
    ov = pywintypes.OVERLAPPED()
    ov.Offset = 1 << 20
    if unlock:
        return _call(wf.UnlockFileEx, _handle(fd), 1, 0, ov)
    try:
        wf.LockFileEx(_handle(fd), 2 if wait else 3, 1, 0, ov)
    except pywintypes.error as exc:
        if exc.winerror == 33:
            raise BlockingIOError(errno.EAGAIN, "Lock is held") from None
        raise ctypes.WinError(exc.winerror) from None


def mkdtemp(*, prefix, dir=None):
    if not WINDOWS:
        return tempfile.mkdtemp(prefix=prefix, dir=dir)
    folder = Path(dir or tempfile.gettempdir()) / (prefix + secrets.token_hex(12))
    mkdir(folder, 0o700)
    return str(folder)


def mkstemp(*, dir, prefix, suffix=""):
    if not WINDOWS:
        return tempfile.mkstemp(dir=dir, prefix=prefix, suffix=suffix)
    path = Path(dir) / (prefix + secrets.token_hex(12) + suffix)
    return open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600), str(path)


def read_source(path):
    if not WINDOWS:
        return Path(path).open("rb")
    return os.fdopen(open(path, os.O_RDONLY), "rb")


@contextmanager
def protect_copy(path):
    """Deny writes and renames for the duration of a Windows reader."""
    if not WINDOWS:
        yield
        return
    with _parent(path, None) as target:
        handle = _call(wf.CreateFile, _extended(target), wc.GENERIC_READ, wc.FILE_SHARE_READ,
                       None, wc.OPEN_EXISTING, wf.FILE_FLAG_OPEN_REPARSE_POINT, None)
        try:
            _check(handle, target, False)
            yield
        finally:
            handle.Close()


_RENAME_UNSUPPORTED = set() if WINDOWS else {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS}


def rename_noreplace(source, target):
    """Atomically rename, failing with FileExistsError if ``target`` exists.

    True on success, False if this platform or filesystem cannot do it.
    """
    if WINDOWS:
        with _parent(source, None) as src, _parent(target, None) as dst:
            try:
                _retry(os.rename, _extended(src), _extended(dst))
            except PermissionError as error:
                if os.path.lexists(_extended(dst)):
                    raise FileExistsError(errno.EEXIST, "Output exists", str(dst)) from error
                raise
        return True
    import ctypes
    import sys
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "darwin":
            call = libc.renamex_np
            args = (os.fsencode(source), os.fsencode(target), ctypes.c_uint(0x4))   # RENAME_EXCL
        elif sys.platform.startswith("linux"):
            call = libc.renameat2
            args = (-100, os.fsencode(source), -100, os.fsencode(target), ctypes.c_uint(1))  # NOREPLACE
        else:
            return False
    except (OSError, AttributeError):
        return False
    if call(*args) == 0:
        return True
    code = ctypes.get_errno()
    if code in (errno.EEXIST, errno.ENOTEMPTY):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(target))
    if code in _RENAME_UNSUPPORTED:
        return False
    raise OSError(code, os.strerror(code), str(source))


def remove_verified(path, digest, *, identity=None):
    """On Windows, hash and mark the very same file for deletion under a deny-write handle."""
    with _parent(path, None) as target:
        handle = _call(wf.CreateFile, _extended(target), wc.GENERIC_READ | wc.DELETE,
                       wc.FILE_SHARE_READ, None, wc.OPEN_EXISTING, wf.FILE_FLAG_OPEN_REPARSE_POINT, None)
        try:
            _check(handle, target, False)
            if _call(wf.GetFileInformationByHandle, handle)[7] != 1:
                handle.Close()
                return False
            fd = msvcrt.open_osfhandle(int(handle), os.O_BINARY | os.O_RDONLY)
            handle.Detach()
        except BaseException:
            handle.Close()
            raise
        with os.fdopen(fd, "rb") as stream:
            if identity is not None:
                info = fstat(fd)
                if (info.st_dev, info.st_ino) != identity:
                    return False
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                return False
            _call(wf.SetFileInformationByHandle, _handle(fd), wf.FileDispositionInfo, True)
            return True
