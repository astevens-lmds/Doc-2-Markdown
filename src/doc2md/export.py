"""No-clobber atomic publishing and Markdown export (moved from pdf_to_markdown.py)."""
import datetime
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from . import _safe_files as fs
from ._deps import get_docx
from .errors import Doc2MdError

if not fs.WINDOWS:
    fcntl = fs.fcntl  # exposed to POSIX lock probes


def numbered_paths(target):
    yield target
    number = 2
    while True:
        yield target.with_name(f"{target.stem} ({number}){target.suffix}")
        number += 1


def new_images_directory(output_path):
    for folder in numbered_paths(output_path.with_name(output_path.stem + "_images")):
        try:
            folder.mkdir(parents=True)
            return folder
        except FileExistsError:
            continue


_CURRENT = object()


def file_identity(path):
    """``(st_dev, st_ino)`` of whatever is at ``path`` (a link itself, not its
    target), or None if nothing is there."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino


def require_replaceable(path):
    """Raise unless ``path`` is absent or a regular file.

    ``--overwrite`` replaces a previous output file only: never a folder, a
    link or anything else that happens to sit at the output path.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if fs.reparse(st) or not stat.S_ISREG(st.st_mode):
        raise FileExistsError(errno.EEXIST, "Existing output is not a regular file; it was kept", str(path))


def _is_regular(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


class ExportPermissionsError(Doc2MdError, PermissionError):
    code = "EXPORT_PERMISSIONS"


RECOVERY_HINT = (" If an interrupted export is owner-only, use Explorer > Properties > Security > Advanced "
                 "> Enable inheritance. If the export was not recorded, rename it and run the conversion again."
                 if fs.WINDOWS else "")


@dataclass
class ExportRecord:
    """Manifest proof for the prior file and hash of the bytes we actually staged.

    After an overwrite, ``backup`` is where the replaced file now is (see
    :func:`publish_output`); None if nothing was replaced.
    """
    prior: str | None = None
    digest: str | None = None
    backup: Path | None = None
    # Only when this very folder owns the manifest (single-file CLI/MCP).
    commit_here: bool = False
    recorded: bool = False

    def matches(self, path):
        if not self.prior:
            return False
        try:
            fd = fs.open(path, os.O_RDONLY | fs.NOFOLLOW | fs.NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = fs.fstat(fd)
                return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        and hashlib.file_digest(stream, "sha256").hexdigest() == self.prior)
        except OSError:
            return False


# Every name doc2md derives from an output name has to fit the filesystem's
# NAME_MAX (255 on APFS and exFAT): " (n)" for a numbered name,
# ".replaced-<date>T<time> (n)" for a backup, ".new-" for the staged copy. An
# output name that leaves no room for them is refused before any work.
_NAME_ROOM = 40


def check_name(folder, name):
    """Raise ValueError if ``name`` leaves no room under NAME_MAX for doc2md's derived names."""
    try:
        limit = 255 if fs.WINDOWS else os.pathconf(folder, "PC_NAME_MAX")
    except (OSError, ValueError):
        limit = 255
    if fs.WINDOWS and not fs.valid_windows_name(name):
        raise ValueError("Invalid Windows output name")
    size = len(os.fsencode(name))
    if size + _NAME_ROOM > limit:
        raise ValueError(f"The output name is too long ({size} bytes): doc2md needs room for numbered and "
                         f"backup names. Use a name of at most {limit - _NAME_ROOM} bytes.")


def publish_output(source, target, content, output_format="markdown", *, overwrite=False, unique=False,
                   expected=_CURRENT, record=None):
    """Publish a complete file atomically, refusing collisions by default.

    With ``overwrite``, only the file the caller checked is replaced:
    ``expected`` is its :func:`file_identity` from before the conversion
    (None: nothing was there, so the file is created exclusively). A file
    created or swapped in meanwhile is kept and ``FileExistsError`` is raised.
    Without ``expected`` the identity is taken now. CLI and MCP supply an
    ExportRecord to require a matching digest as well as filesystem identity.
    The replaced file is never deleted or written over: it is renamed (the same
    file, with anything written to it meanwhile) into ``.doc2md-replaced/``
    beside the output under a dated name, which ``record.backup`` reports.

    The file is written in full in a private stage folder beside the output,
    flushed to disk and hashed there. Bytes are never written under the final
    name: the finished file is moved there by one rename (see
    :func:`_install`) while this process holds the destination's publish lock.
    """
    source, target = Path(source), fs.stable_path(Path(target))
    if source.resolve() == target.resolve() or (target.exists() and source.samefile(target)):
        raise ValueError("Input and output refer to the same file")
    if isinstance(content, str):
        if not content.strip():
            raise ValueError("Conversion produced no content")
    elif not hasattr(content, "iter_markdown"):
        raise ValueError("Conversion produced no content")
    if fs.WINDOWS:
        fs.makedirs(target.parent, private=False)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
    check_name(target.parent, target.name)
    _report(recover(target.parent))   # a placeholder a killed publish left must not block this name
    if overwrite:
        require_replaceable(target)
        if (expected is not None and record is not None and os.path.lexists(target)
                and not record.matches(target)):
            raise FileExistsError(errno.EEXIST, "Not an unmodified doc2md export", str(target))
    elif not unique and os.path.lexists(target):
        raise FileExistsError(errno.EEXIST, "Output exists", str(target))
    stage = _Stage.create(target.parent)
    try:
        staged = stage / (".new-" + target.name)
        digest = _write_stage(staged, content, output_format)
        stage.keep(staged, digest)
        if record is not None:
            record.digest = digest
        with destination_lock(target.parent):
            _report(_sweep_stages(target.parent, stage))
            if overwrite:
                require_replaceable(target)
                if expected is _CURRENT:
                    expected = file_identity(target)
                _replace_verified(staged, target, expected, stage, record)
                return target
            # A preflight existence check alone races concurrent writers.
            for candidate in numbered_paths(target):
                try:
                    _publish(stage, staged, candidate, record=record)
                    return candidate
                except FileExistsError:
                    if not unique:
                        raise
    finally:
        _report(stage.cleanup())


def _report(kept):
    for path in kept:
        _log.warning("Kept a file from an interrupted publish for review: %s", path)


def _write_output(staged, content, output_format):
    if output_format == "markdown":
        # A Windows process running elevated can default to Administrators
        # ownership even under a private folder. Set the user SID at creation.
        opener = fs.open if fs.WINDOWS else None
        if isinstance(content, str):
            with open(staged, "x", encoding="utf-8", newline="", opener=opener) as stream:
                stream.write(content)
        else:
            # Streamed from page checkpoints: the whole text is never in memory.
            with open(staged, "xb", opener=opener) as stream:
                visible = False
                for chunk in content.iter_markdown():
                    stream.write(chunk.encode("utf-8"))
                    visible = visible or bool(chunk.strip())
            if not visible:
                raise ValueError("Conversion produced no content")
    else:
        text = content if isinstance(content, str) else "".join(content.iter_markdown())
        export = {"html": ExportManager.to_html, "txt": ExportManager.to_txt,
                  "docx": ExportManager.to_docx}[output_format]
        if fs.WINDOWS and output_format == "docx":
            # Give the DOCX zip writer an exclusive file instead of a truncating open.
            fd = fs.open(staged, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                success = export(text, stream)
        else:
            success = export(text, str(staged))
        if not success:
            raise ValueError("Export failed")
    if not staged.stat().st_size or (output_format != "docx" and not _has_text(staged)):
        raise ValueError("Export produced an empty file")
    _fsync(staged)


def _fsync(path):
    fd = fs.open(path, (os.O_RDWR if fs.WINDOWS else os.O_RDONLY) | _NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        fs.close(fd)


def _fsync_dir(path):
    try:
        _fsync(path)
    except OSError:
        pass   # not every filesystem syncs a folder; the files themselves were synced


# -- the destination's publish lock -------------------------------------------
#
# Publication into one folder is serialized across processes and threads by a
# lock file created with O_EXCL. Exclusive creation is atomic on APFS, HFS+,
# exFAT and SMB, unlike flock, which exFAT and some SMB servers emulate or
# ignore. The file names its owner (host, process ID and process start time).
# A lock is broken only when its owner is provably gone: same host, and that
# process no longer exists (or the ID now belongs to a newer process). A lock
# from another computer is never broken automatically; after the timeout the
# error names the file so a person can remove it. Breaking itself is
# serialized by a second O_EXCL file, so two waiters never both break one lock
# and remove a newer one. flock is still taken where it works, as a fast
# liveness hint, never as the only evidence. Anything at a lock path that is
# not a regular file (a FIFO, link, folder, socket or device) is never read,
# followed or removed: publication stops with an error naming it.

PUBLISH_LOCK = ".doc2md-publish.lock"
PUBLISH_LOCK_TIMEOUT = 300.0
# A lock or stage folder whose owner was killed before it wrote its record is
# treated as abandoned only after this many seconds.
ABANDONED_AGE = 60.0
_NOFOLLOW = fs.NOFOLLOW
_log = logging.getLogger(__name__)
_HOST = socket.gethostname()


class LockPathError(OSError):
    """Something other than a regular file sits at a lock path; it is left alone."""


_KINDS = ((stat.S_ISFIFO, "a FIFO (named pipe)"), (stat.S_ISLNK, "a symbolic link"),
          (stat.S_ISDIR, "a folder"), (stat.S_ISSOCK, "a socket"),
          (stat.S_ISCHR, "a device"), (stat.S_ISBLK, "a device"))


def _refuse_special(path, mode):
    kind = next((name for test, name in _KINDS if test(mode)), "not a regular file")
    raise LockPathError(errno.EEXIST, f"The lock path is {kind}, not a doc2md lock file. doc2md does not read "
                        "or remove it; move it out of the way by hand", str(path))


def _process_started(pid):
    try:
        import psutil
        return psutil.Process(pid).create_time()
    except Exception:
        return None


def _owner_record(**extra):
    return dict(extra, pid=os.getpid(), host=_HOST, started=_process_started(os.getpid()))


def _owner_gone(owner):
    """True only if ``owner`` (a lock's JSON) names a process on this host that has exited."""
    if not isinstance(owner, dict) or owner.get("host") != _HOST or type(owner.get("pid")) is not int:
        return False
    pid = owner["pid"]
    if pid == os.getpid():
        return False   # another thread of this process: alive
    try:
        import psutil
        if not psutil.pid_exists(pid):
            return True
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return True   # killed, not yet reaped by its parent
        started = process.create_time()
    except Exception as error:
        return type(error).__name__ == "NoSuchProcess"
    recorded = owner.get("started")
    return isinstance(recorded, (int, float)) and abs(started - recorded) > 1.0   # ID reused


def _read_owner(path):
    """``(identity, raw bytes, owner dict or None, age seconds, flock held)`` of a lock file, or None.

    The path is classified with lstat before it is opened: anything but a
    regular file raises :class:`LockPathError` and is never opened.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if fs.reparse(info) or not stat.S_ISREG(info.st_mode):
        _refuse_special(path, info.st_mode)
    try:
        fd = fs.open(path, os.O_RDONLY | _NOFOLLOW | fs.NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        return (None, b"", None, 0.0, True)   # unreadable: treat as live
    try:
        opened = fs.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            return (None, b"", None, 0.0, True)   # swapped while it was opened: treat as live
        raw = os.read(fd, 4096)
        held = False
        try:
            fs.lock(fd, wait=False)
            fs.lock(fd, unlock=True)
        except BlockingIOError:
            held = True
        except OSError:
            pass   # flock unsupported here: the owner record decides
    finally:
        fs.close(fd)
    try:
        owner = json.loads(raw)
    except ValueError:
        owner = None
    return (opened.st_dev, opened.st_ino), raw, owner, time.time() - opened.st_mtime, held


def _lock_is_stale(found):
    identity, raw, owner, age, held = found
    if held or identity is None:
        return False
    if owner is None:
        return not raw and age > ABANDONED_AGE   # created, then killed before its owner was written
    return _owner_gone(owner)


def _create_lock_file(path, owner):
    fd = fs.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    try:
        os.write(fd, json.dumps(owner).encode("utf-8"))
        try:
            fs.lock(fd, wait=False)
        except OSError:
            pass   # unsupported, or a waiter is probing it this instant: the owner record suffices
    except BaseException:
        fs.close(fd)
        fs.unlink(path)
        raise
    return fd


def _unlink_if_same(path, found):
    """Remove the regular file at ``path`` only if it is still the very file ``found`` describes."""
    try:
        again = _read_owner(path)
    except LockPathError:
        return
    if again is not None and found is not None and again[:2] == found[:2] and again[0] is not None:
        fs.unlink(path)


def _break_stale(path):
    """Remove the lock at ``path`` if its owner is gone. True if the caller should retry at once."""
    found = _read_owner(path)
    if found is None:
        return True
    if not _lock_is_stale(found):
        return False
    breaker = path.with_name(path.name + ".break")
    owner = _owner_record(breaking=True)
    raw = json.dumps(owner).encode("utf-8")
    try:
        fd = _create_lock_file(breaker, owner)
    except FileExistsError:
        other = _read_owner(breaker)   # a non-regular breaker path raises here, untouched
        if other is not None and _lock_is_stale(other):
            _unlink_if_same(breaker, other)   # a breaker killed mid-break
        return False
    try:
        # Only the very file judged stale is removed; a newer lock is left alone.
        _unlink_if_same(path, found)
    finally:
        try:
            _release_lock_file(breaker, raw)
        finally:
            fs.close(fd)
    return True


def _release_lock_file(path, raw):
    """Remove our own lock file at ``path`` (it still holds ``raw``); never anything else."""
    try:
        found = _read_owner(path)
        if found is not None and found[0] is not None and found[1] == raw:
            fs.unlink(path)
    except (LockPathError, FileNotFoundError):
        pass   # replaced by something else meanwhile: never removed


class destination_lock:
    """Hold the publish lock of ``folder`` (a context manager). Raises
    ``BlockingIOError`` if a live publisher keeps it past ``timeout`` seconds,
    and :class:`LockPathError` if the lock path is not a regular file."""

    def __init__(self, folder, timeout=None):
        self.path = Path(folder) / PUBLISH_LOCK
        self.timeout = PUBLISH_LOCK_TIMEOUT if timeout is None else timeout
        self.fd = None

    def __enter__(self):
        owner = _owner_record(token=secrets.token_hex(16))
        deadline, delay = time.monotonic() + self.timeout, 0.01
        while True:
            try:
                self.fd = _create_lock_file(self.path, owner)
                self.raw = json.dumps(owner).encode("utf-8")
                return self
            except FileExistsError:
                pass
            if _break_stale(self.path):
                continue
            if time.monotonic() >= deadline:
                raise BlockingIOError(errno.EBUSY, "Another doc2md process is publishing to this folder. "
                                      "If none is running, delete the lock file", str(self.path))
            time.sleep(delay)
            delay = min(delay * 2, 0.2)

    def __exit__(self, *exc):
        try:
            _release_lock_file(self.path, self.raw)
        finally:
            fs.close(self.fd)
            self.fd = None


# -- installing a finished file or folder ---------------------------------------
#
# Everything is published by a single rename of a complete, verified file or
# folder that never replaces anything. Where the filesystem has an exclusive
# rename (renamex_np RENAME_EXCL on macOS, renameat2 RENAME_NOREPLACE on Linux)
# that is used. Where it does not (exFAT, some SMB shares), the intent to claim
# the final name is first journaled in the stage, then the name is claimed
# with an empty placeholder created exclusively (an O_EXCL file, or mkdir for
# a folder) and, still under the publish lock, checked to be that same empty
# placeholder just before the finished file is renamed over it. rename() of a
# folder onto a non-empty folder fails, so a folder placeholder someone has put
# a file into is never replaced. A sweep after a kill removes a journaled
# placeholder only while it is still an empty file or folder.
#
# Accepted residual risk: such filesystems have no atomic no-replace rename, so
# a program other than doc2md that writes into that exact zero-byte placeholder
# in the microseconds between the recheck and the rename can lose its bytes. No
# POSIX call closes that window; refusing exFAT would break external drives.
# See the README ("External drives").

_rename_noreplace = fs.rename_noreplace


def _install(stage, source, target, directory=False):
    """Move ``source`` to ``target`` with one rename, never replacing anything.

    Raises FileExistsError if ``target`` exists (or appears). The caller
    holds the destination lock; ``target`` is in the stage's parent folder
    or its ``.doc2md-replaced/``.
    """
    target = Path(target)
    # On Windows, SMB file publishes claim the name first. Win32 cannot
    # replace a directory placeholder, so sets require a native, non-replacing
    # directory rename. Refuse a server that reports it unsupported.
    remote_file = fs.WINDOWS and not directory and target.absolute().drive.startswith("\\\\")
    if not remote_file and _rename_noreplace(source, target):
        return
    folder = stage.path.parent
    # Journaled before the placeholder exists: a kill right after the create leaves a
    # placeholder the next sweep recognises.
    placeholder = {"path": Path(os.path.relpath(target, folder)).as_posix(),
                   "source": Path(os.path.relpath(source, folder)).as_posix(),
                   "directory": directory, "pid": os.getpid(), "token": stage.token}
    stage.note(placeholder=placeholder)
    try:
        if directory:
            fs.mkdir(target, 0o700)
        else:
            fd = fs.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
            try:
                if fs.WINDOWS:
                    info = fs.fstat(fd)
                    claimed = (info.st_dev, info.st_ino)
                    stage.note(placeholder=dict(placeholder, identity=claimed))
            finally:
                fs.close(fd)
    except FileExistsError:
        stage.note(placeholder=None)
        raise
    if not fs.WINDOWS or directory:
        claimed = file_identity(target)
    try:
        # The recheck under the lock (see the residual risk above).
        if fs.WINDOWS:
            fs.replace_claim(source, target, lambda dst: _placeholder_intact(dst, claimed, directory))
            return
        if not _placeholder_intact(target, claimed, directory):
            raise FileExistsError(errno.EEXIST, "Output appeared while publishing", str(target))
        try:
            os.rename(source, target)
        except OSError as error:
            if error.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR, errno.EISDIR):
                raise FileExistsError(errno.EEXIST, "Output appeared while publishing", str(target)) from None
            raise
    except BaseException:
        _drop_placeholder(target, claimed, directory)
        raise
    finally:
        stage.note(placeholder=None)


def _placeholder_intact(target, claimed, directory):
    """True if ``target`` is still the empty placeholder with identity ``claimed``."""
    return file_identity(target) == tuple(claimed) and _empty_entry(target, directory)


def _drop_placeholder(target, claimed, directory):
    """Remove a placeholder only while it is still ours and empty. True if removed."""
    if not _placeholder_intact(target, claimed, directory):
        return False
    try:
        if fs.WINDOWS and not directory:
            return fs.remove_verified(target, hashlib.sha256(b"").hexdigest(), identity=tuple(claimed))
        fs.rmdir(target) if directory else fs.unlink(target)
    except OSError:
        return False
    return True


def _empty_entry(path, directory):
    """True if ``path`` is an empty folder (``directory``) or a zero-byte regular file."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if fs.WINDOWS and (fs.reparse(info) or (not directory and info.st_nlink != 1)):
        return False
    if directory:
        try:
            return stat.S_ISDIR(info.st_mode) and not fs.listdir(path)
        except OSError:
            return False
    return stat.S_ISREG(info.st_mode) and info.st_size == 0


REPLACED_FOLDER = ".doc2md-replaced"


def _publish(stage, staged, target, *, members=(), backup=None, previous=None, record=None):
    """Install under the destination lock and undo a move-aside only by exclusive rename."""
    directory = bool(members)
    original_acl = None
    try:
        if fs.WINDOWS:
            if backup and not directory:
                original_acl = fs.export_acl(backup, previous, private=True)
            identity = file_identity(staged)
            children = {name: file_identity(staged / name) for name in members}
        _install(stage, staged, target, directory=directory)
    except OSError as error:
        if not backup:
            raise
        restored = False
        try:
            if file_identity(backup) == previous:
                restored = fs.rename_noreplace(backup, target)
        except OSError:
            pass  # Busy or occupied. Never remove an entry to make room.
        if restored:
            if record is not None:
                record.backup = None
            if original_acl is not None:
                try:
                    fs.export_acl(target, previous, restore=original_acl)
                except OSError:
                    raise PermissionError(errno.EACCES, "Previous export restored with restricted permissions",
                                          str(target)) from None
            detail = "The previous export was restored."
        else:
            detail = f"The previous export is in {backup}."
        reason = ("Output appeared while publishing." if isinstance(error, FileExistsError)
                  else "Could not install the new export. Check permissions and close other programs before retrying.")
        raise OSError(error.errno or errno.EIO, f"{reason} {detail}", str(target)) from None
    if fs.WINDOWS:
        # Once installed, commit the digest before inheritance. A new
        # --overwrite can then verify the file even after an ACL interruption.
        # Never record uninstalled bytes, or grant overwrite on a name alone.
        if record is not None and record.commit_here:
            from .batch import record_exports
            try:
                record_exports(target.parent, {target.name: record.digest})
                record.recorded = True
            except OSError:
                pass  # The caller retries its normal manifest write.
        # An ACL failure here is distinct from an install failure. Never roll
        # back over the newly installed bytes.
        try:
            fs.export_acl(target, identity, directory=directory)
            # Members were created with protected ACLs. Reset just the known
            # files, by identity, never a recursive walk of a shared folder.
            for name, child_id in children.items():
                fs.export_acl(target / name, child_id)
        except OSError:
            detail = f" The previous export is in {backup}." if backup else ""
            fix = (" Re-run with overwrite to retry." if directory or (record and record.recorded)
                   else RECOVERY_HINT)
            raise ExportPermissionsError(errno.EACCES, "Export installed but could not inherit folder permissions."
                                         + detail + fix, str(target)) from None


def _replace_verified(staged, target, expected, stage, record=None):
    """Replace ``target`` with ``staged`` only if it is still ``expected``.

    With a ``record``, the file must also still have the recorded digest.
    Anything else is refused and left where it is. The previous file is never
    deleted or written over: it is renamed (the same file, with anything an
    open editor writes to it later) into ``.doc2md-replaced/`` beside the
    output under a dated name, then the new file is installed under the free
    name. ``record.backup`` names the backup. Returns it (None if nothing was
    there to replace).
    """
    target = Path(target)
    if expected is None or not os.path.lexists(target):
        # Nothing was there, or what was there is gone: the new file is created exclusively.
        try:
            _publish(stage, staged, target, record=record)
        except FileExistsError:
            raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target)) from None
        return None
    prior = record.prior if record is not None and isinstance(record.prior, str) else None
    seen = _snapshot(target)
    if seen is None or seen[0] != tuple(expected) or (record is not None and seen[1] != prior):
        raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target))
    backup = _back_up(stage, target)
    if record is not None:
        record.backup = backup
    if file_identity(backup) != tuple(expected):
        # Swapped in the instant between the check and the rename: kept in the backup
        # folder, and nothing is installed.
        raise FileExistsError(errno.EEXIST, "Output changed during conversion; the file found at the output "
                              f"name was moved to {backup}", str(target))
    _publish(stage, staged, target, backup=backup, previous=tuple(expected), record=record)
    _log.info("Moved the previous %s to %s", target.name, backup)
    return backup


def _back_up(stage, target):
    """Rename ``target`` into ``.doc2md-replaced/`` beside it under a dated, unique name."""
    folder = target.parent / REPLACED_FOLDER
    try:
        fs.mkdir(folder, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(folder)
    if fs.WINDOWS:
        with fs.pin(folder) as pin:
            if not fs.private(pin, info):
                raise PermissionError(errno.EACCES, "The backup folder must be private", str(folder))
    if not stat.S_ISDIR(info.st_mode) or not fs.owned(folder, info):
        raise FileExistsError(errno.EEXIST, "The backup folder is not a folder of yours; the export was kept",
                              str(folder))
    stamp = datetime.datetime.now().strftime("%Y-%m-%dT%H%M%S")
    for candidate in numbered_paths(folder / f"{target.stem}.replaced-{stamp}{target.suffix}"):
        try:
            _install(stage, target, candidate)
            return candidate
        except FileExistsError:
            continue


def _snapshot(path):
    """``(identity, sha256)`` of a regular single-link file read through one descriptor, else None."""
    try:
        fd = fs.open(path, os.O_RDONLY | _NOFOLLOW | fs.NONBLOCK)
    except OSError:
        return None
    info = fs.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        fs.close(fd)
        return None
    with os.fdopen(fd, "rb") as stream:
        return (info.st_dev, info.st_ino), hashlib.file_digest(stream, "sha256").hexdigest()


# -- private stage folders ----------------------------------------------------
#
# A stage is ``.doc2md-stage-<32 hex>`` beside the output, holding a ``.lock``
# whose JSON repeats that token and names the owning process, and a
# ``.journal`` of what the publisher is doing. Only folders that match both
# are ever cleaned. The journal records the SHA-256 of every file written in
# the stage (``.new-<name>``, ``set/<name>``) once it is complete, and a name
# being claimed with a placeholder. Cleaning deletes a file only if the journal
# has its digest and the file still has those bytes; it removes a journaled
# placeholder only while it is still an empty file or folder. Nothing is ever
# deleted by name or prefix alone. A stage left holding anything else stays
# where it is and is reported once (the journal marks it ``kept``), not retried
# at every publish; it is removed later only if what is left is doc2md's own.

_STAGE_PREFIX = ".doc2md-stage-"
_STAGE_NAME = re.compile(r"\.doc2md-stage-([0-9a-f]{32})")
_SET_DIR = "set"
_JOURNAL = ".journal"
_APPLEDOUBLE = b"\x00\x05\x16\x07"


class _Stage:
    def __init__(self, path, lock, token):
        self.path, self.lock, self.token = path, lock, token
        self.journal = {}

    @classmethod
    def create(cls, folder):
        token = secrets.token_hex(16)
        path = Path(folder) / (_STAGE_PREFIX + token)
        fs.mkdir(path, 0o700)
        try:
            lock = _create_lock_file(path / ".lock", _owner_record(stage=token))
        except BaseException:
            fs.rmdir(path)
            raise
        return cls(path, lock, token)

    def __truediv__(self, name):
        return self.path / name

    def note(self, **entries):
        """Record (or with None, forget) journal entries, durably, before acting on them."""
        for key, value in entries.items():
            if value is None:
                self.journal.pop(key, None)
            else:
                self.journal[key] = value
        _write_journal(self.path, self.journal)

    def keep(self, path, digest):
        """Journal the digest of a complete file written in this stage."""
        files = dict(self.journal.get("files") or {})
        files[Path(path).relative_to(self.path).as_posix()] = digest
        self.note(files=files)

    def cleanup(self):
        """Remove this stage. A placeholder still journaled is handled under the publish lock."""
        if fs.WINDOWS:
            # The owner PID still protects this stage until cleanup finishes.
            fs.close(self.lock)
            return _finish_stage(self.path)
        try:
            if self.journal.get("placeholder"):
                try:
                    with destination_lock(self.path.parent):
                        return _finish_stage(self.path)
                except OSError:
                    return [self.path]   # left as it is; the next publish's sweep finishes it
            return _finish_stage(self.path)
        finally:
            fs.close(self.lock)


def _write_journal(stage, journal):
    staged = stage / (_JOURNAL + ".new")
    with fs.pin(stage), open(staged, "x" if fs.WINDOWS else "w", encoding="utf-8",
                             opener=fs.open if fs.WINDOWS else None) as stream:
        json.dump(journal, stream)
        stream.flush()
        os.fsync(stream.fileno())
    fs.replace(staged, stage / _JOURNAL)


def _our_stage(stage, info):
    if not stat.S_ISDIR(info.st_mode) or fs.reparse(info):
        return False
    if fs.WINDOWS:
        with fs.pin(stage) as ref:
            return fs.private(ref, info)
    return fs.owned(stage, info)


def _stage_owner(stage):
    """The owner record of a doc2md stage folder, or None if it is not one (never cleaned)."""
    match = _STAGE_NAME.fullmatch(stage.name)
    if match is None:
        return None
    try:
        info = os.lstat(stage)
        if not _our_stage(stage, info):
            return None
        lock = os.lstat(stage / ".lock")
        if not stat.S_ISREG(lock.st_mode) or lock.st_nlink != 1:
            return None
        found = _read_owner(stage / ".lock")
    except OSError:
        return None
    if found is None or not isinstance(found[2], dict) or found[2].get("stage") != match[1]:
        return None
    return found


def _plain_name(name):
    return isinstance(name, str) and name not in ("", ".", "..") and Path(name).name == name and (
        not fs.WINDOWS or fs.valid_windows_name(name))


def _journaled(base, relative, first=()):
    """``base / relative`` if ``relative`` is a plain name, or ``<one of first>/<plain name>``; else None."""
    if not isinstance(relative, str):
        return None
    parts = relative.split("/")
    if len(parts) == 1 and _plain_name(parts[0]):
        return base / parts[0]
    if len(parts) == 2 and _plain_name(parts[1]) and any(
            parts[0] == f if isinstance(f, str) else f.fullmatch(parts[0]) for f in first):
        return base / parts[0] / parts[1]
    return None


def _load_journal(stage):
    loaded = _read_regular(stage / _JOURNAL, 1 << 20)
    if loaded is None:
        return {}
    try:
        journal = json.loads(loaded[0])
    except ValueError:
        return {}
    return journal if isinstance(journal, dict) else {}


def _is_appledouble(path):
    """True for a macOS ``._name`` metadata file (exFAT keeps extended attributes in them)."""
    if not path.name.startswith("._"):
        return False
    loaded = _read_regular(path, 1 << 20)
    return loaded is not None and loaded[0][:4] == _APPLEDOUBLE


def _finish_stage(stage):
    """Undo a journaled placeholder, then delete the files whose digest the journal recorded
    and that still have those bytes. Returns paths kept for a person to review.

    Never deletes recursively and never deletes anything by name alone: the
    stage folder is removed only once nothing but its ``.lock`` and
    ``.journal`` (and their macOS ``._`` metadata files) is left in it.
    Otherwise it stays, is reported once, and is marked ``kept``.
    """
    kept = []
    journal = _load_journal(stage)
    folder = stage.parent

    held = journal.get("placeholder")
    if isinstance(held, dict):
        target = _journaled(folder, held.get("path"), (REPLACED_FOLDER,))
        source = _journaled(folder, held.get("source"), (_STAGE_NAME, REPLACED_FOLDER))
        directory = bool(held.get("directory"))
        if target is not None:
            if fs.WINDOWS:
                # A kill between exclusive create and journaling the file ID
                # leaves an ambiguous name. Never remove it by name alone.
                claimed = held.get("identity")
                if os.path.lexists(target) and source is not None and os.path.lexists(source):
                    if (directory or not isinstance(claimed, list)
                            or not _drop_placeholder(target, claimed, False)):
                        kept.append(target)
            elif _empty_entry(target, directory):
                try:
                    fs.rmdir(target) if directory else fs.unlink(target)
                except OSError:
                    kept.append(target)
            elif os.path.lexists(target) and (source is None or os.path.lexists(source)):
                kept.append(target)   # the name was claimed, then someone else wrote into it

    files = journal.get("files")
    for relative, digest in (files.items() if isinstance(files, dict) else ()):
        path = _journaled(stage, relative, (_SET_DIR,))
        if path is None or not isinstance(digest, str):
            continue
        if fs.WINDOWS:
            try:
                fs.remove_verified(path, digest)
            except OSError:
                pass  # absent, linked, or busy: anything remaining is kept below
        elif _file_sha256(path) == digest:
            fs.unlink(path)
    built = stage / _SET_DIR
    if os.path.lexists(built) and _only_metadata(built, ()):
        try:
            built.rmdir()
        except OSError:
            pass
    if _only_metadata(stage, (".lock", _JOURNAL)):
        # Do not delete a new arrival between the metadata check and cleanup.
        for name in (_JOURNAL, ".lock"):
            try:
                fs.unlink(stage / name)
            except FileNotFoundError:
                pass
        try:
            stage.rmdir()
        except OSError:
            pass
        return kept
    if not journal.get("kept"):
        kept.append(stage)
        try:
            _write_journal(stage, dict(journal, kept=True, placeholder=None))
        except OSError:
            pass
    return kept


def _only_metadata(folder, ours):
    """True if ``folder`` holds nothing but regular files named in ``ours`` and macOS ``._`` files."""
    try:
        if fs.linked(folder) or not stat.S_ISDIR(os.lstat(folder).st_mode):
            return False
        names = fs.listdir(folder)
    except OSError:
        return False
    if not all(name in ours or (not fs.WINDOWS and _is_appledouble(folder / name)) for name in names):
        return False
    if not all(_is_regular(folder / name) for name in names):
        return False
    for name in names:   # the metadata files go first, so the folder can be removed
        if name not in ours:
            (folder / name).unlink(missing_ok=True)
    return True


def recover(folder):
    """Clean what killed publishes left beside outputs in ``folder``. Returns paths kept for review."""
    try:
        if not any(name.startswith(_STAGE_PREFIX) for name in fs.listdir(folder)):
            return []
    except OSError:
        return []
    with destination_lock(folder):
        return _sweep_stages(folder, None)


def _sweep_stages(folder, live):
    """Clean stages beside the output whose owner is gone. Returns paths kept for review."""
    kept = []
    try:
        names = [n for n in fs.listdir(folder) if n.startswith(_STAGE_PREFIX)]
    except OSError:
        return kept
    for name in names:
        stage = Path(folder) / name
        if live is not None and stage == live.path:
            continue
        found = _stage_owner(stage)
        if found is None:
            _remove_empty_stage(stage)   # killed between mkdir and its .lock
            continue   # otherwise not doc2md's: never touched
        if not _lock_is_stale(found):
            continue   # a live publish
        kept.extend(_finish_stage(stage))
    return kept


def _remove_empty_stage(stage):
    """Remove a stage-named folder of ours, older than ABANDONED_AGE, that holds nothing or only
    an empty ``.lock`` (killed before the lock's owner was written): nothing in it has content."""
    try:
        info = os.lstat(stage)
        if not (_STAGE_NAME.fullmatch(stage.name) and _our_stage(stage, info)
                and time.time() - info.st_mtime > ABANDONED_AGE):
            return
        entries = set(fs.listdir(stage))
        if not entries <= {".lock", "._.lock"} or entries == {"._.lock"}:
            return
        if entries:
            lock = os.lstat(stage / ".lock")
            if not (stat.S_ISREG(lock.st_mode) and lock.st_size == 0
                    and time.time() - lock.st_mtime > ABANDONED_AGE):
                return
            if "._.lock" in entries:   # its macOS metadata companion on exFAT
                if not stat.S_ISREG(os.lstat(stage / "._.lock").st_mode):
                    return
                fs.unlink(stage / "._.lock")
            fs.unlink(stage / ".lock")
        fs.rmdir(stage)
    except OSError:
        pass


def _has_text(path):
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            if block.strip():
                return True
    return False


class VolumeContent:
    """One volume of a paged result, streamed for :func:`publish_output`."""

    def __init__(self, body, volume, count):
        self.body, self.volume, self.count = body, volume, count

    def iter_markdown(self):
        return self.body.iter_markdown(self.volume, self.count)


# -- volume sets ---------------------------------------------------------------
#
# A split export is one folder, ``name.volumes/``, holding ``name.vol01.md``,
# ``name.vol02.md``, ... and ``name.index.md``. The index ends with a
# machine-readable block naming every volume and its SHA-256, then a seal: the
# SHA-256 of everything before it. A set is complete only if the seal holds
# and every listed volume is a regular file with the listed digest.
#
# The folder is built and verified in a private stage and published with one
# rename, so it is complete from the moment it has its name. Existing volumes
# are never replaced or edited in place. Without overwrite the set takes the
# first free name (``name.volumes (2)/``, ...). With overwrite an existing set
# that is verifiably doc2md's own and unmodified is renamed aside to a visible
# dated name (``name.volumes.replaced-YYYY-MM-DDTHHMM/``) and kept for the user
# to delete; one that does not verify is left alone and the new set takes the
# next free name.

_SET = "<!-- doc2md-volume-set "
_SEAL = "<!-- doc2md-index-sha256: "
_SET_LINE = re.compile(r"^<!-- doc2md-volume-set (\{.*\}) -->$", re.M)
_SEAL_LINE = re.compile(r"<!-- doc2md-index-sha256: ([0-9a-f]{64}) -->\n\Z")
VOLUME_FOLDER_SUFFIX = ".volumes"


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sealed(text, volumes):
    block = {"version": 1, "status": "complete", "count": len(volumes), "volumes": volumes}
    body = text + "\n" + _SET + json.dumps(block, sort_keys=True, ensure_ascii=False) + " -->\n"
    return body + _SEAL + _sha256_text(body) + " -->\n"


def _read_regular(path, limit=16 << 20):
    """``(bytes, (dev, ino))`` of a regular single-link file, never through a link; else None."""
    try:
        fd = fs.open(path, os.O_RDONLY | _NOFOLLOW | fs.NONBLOCK)
    except OSError:
        return None
    info = fs.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        fs.close(fd)
        return None
    with os.fdopen(fd, "rb") as stream:
        return stream.read(limit + 1), (info.st_dev, info.st_ino)


def _file_sha256(path):
    """SHA-256 of a regular, single-link file (never followed through a link), else None."""
    found = _snapshot(path)
    return found[1] if found else None


def read_volume_set(index_path):
    """The sealed volume-set block of a doc2md index, or None if absent, edited or not an index.

    Returns ``{"status", "count", "volumes": {name: sha256}, "digest": sha256
    of the exact bytes validated, "identity": (st_dev, st_ino) of the file they
    were read from}``.
    """
    loaded = _read_regular(index_path)
    if loaded is None:
        return None
    return parse_volume_set(loaded[0], loaded[1])


def parse_volume_set(data, identity=None):
    """:func:`read_volume_set` for index bytes already read (a snapshot, say)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    seal = _SEAL_LINE.search(text)
    if seal is None or _sha256_text(text[:seal.start()]) != seal[1]:
        return None
    blocks = _SET_LINE.findall(text[:seal.start()])
    try:
        block = json.loads(blocks[-1]) if blocks else None
    except ValueError:
        return None
    if not isinstance(block, dict) or block.get("version") != 1 or block.get("status") != "complete":
        return None
    volumes = block.get("volumes")
    if not isinstance(volumes, dict) or not all(
            _plain_name(k) and isinstance(v, str) for k, v in volumes.items()):
        return None
    if block.get("count") != len(volumes):
        return None
    return {"status": block["status"], "count": block["count"], "volumes": volumes,
            "digest": hashlib.sha256(data).hexdigest(), "identity": identity}


def _index_for(path):
    """``name.index.md`` (in the same folder) for ``name.index.md`` or ``name.volNN.md``; else None."""
    path = Path(path)
    if path.name.endswith(".index" + path.suffix):
        return path
    match = re.fullmatch(r"(.+)\.vol\d{2,}", path.stem)
    return path.with_name(f"{match[1]}.index{path.suffix}") if match else None


def verify_volume_set(path, snapshot_sha256=None):
    """What a reader may trust about the split export that ``path`` (an index or a volume) belongs to.

    ``state`` is ``complete`` (sealed index, every listed volume present with
    its recorded digest), ``incomplete`` (a volume is missing or changed),
    ``unverified`` (no intact doc2md index, or the set changed while it was
    checked) or ``none`` (not part of a set).

    ``snapshot_sha256`` is the digest of the exact bytes a caller read from
    ``path`` and is about to return. ``complete`` then also means those bytes
    are the ones this index generation lists (for an index: the index
    itself), and the index did not change while the set was checked.
    """
    index = _index_for(path)
    if index is None:
        return {"state": "none", "count": 0, "volumes": [], "problems": []}
    found = read_volume_set(index)
    if found is None:
        problem = "no intact doc2md index" if os.path.lexists(index) else "index missing"
        return {"state": "unverified", "count": 0, "volumes": [], "problems": [f"{index.name}: {problem}"]}
    names = sorted(found["volumes"])
    name = Path(path).name
    problems = []
    for volume in names:
        digest = _file_sha256(index.with_name(volume))
        if digest is None:
            problems.append(f"{volume}: missing or not a regular file")
        elif digest != found["volumes"][volume]:
            problems.append(f"{volume}: changed since it was published")
    if name != index.name and name not in found["volumes"]:
        problems.append(f"{name}: not part of the set {index.name} lists")
    unverified = []
    if snapshot_sha256 is not None:
        listed = found["digest"] if name == index.name else found["volumes"].get(name)
        if listed is not None and snapshot_sha256 != listed:
            unverified.append(f"{name}: the text read is not the version {index.name} lists "
                              "(it changed while it was read); read it again")
    again = read_volume_set(index)
    if again is None or (again["identity"], again["digest"]) != (found["identity"], found["digest"]):
        unverified.append(f"{index.name}: the set changed while it was checked; read it again")
    if unverified:
        return {"state": "unverified", "count": found["count"], "volumes": names, "problems": unverified + problems}
    return {"state": "incomplete" if problems else "complete", "count": found["count"], "volumes": names,
            "problems": problems}


def volume_folder(target):
    """``name.volumes`` beside ``target`` = ``name.md``: where a split export of it is published."""
    target = Path(target)
    return target.with_name(target.stem + VOLUME_FOLDER_SUFFIX)


def numbered_folders(folder):
    """``folder``, then ``folder (2)``, ``folder (3)``, ..."""
    folder = Path(folder)
    yield folder
    number = 2
    while True:
        yield folder.with_name(f"{folder.name} ({number})")
        number += 1


def publish_volumes(source, target, body, split_pages, output_format="markdown", *, overwrite=False):
    """Publish a split export of ``target`` = ``name.md`` as the folder ``name.volumes/``.

    The volumes and the sealed index are written and verified in a private
    stage, then the whole folder is published with one rename while this
    process holds the destination's publish lock, so a reader only ever sees
    no folder or a complete one. Nothing in an existing folder is replaced,
    edited or deleted. Without ``overwrite`` the set takes the first free name
    (``name.volumes (2)``, ...). With ``overwrite``, an existing ``name.volumes``
    that is doc2md's own unmodified set (intact index, every listed file with
    its digest, nothing else in it) is first renamed aside to
    ``name.volumes.replaced-<date>T<time>`` and kept; one that does not verify
    is left alone and the new set takes the next free name.

    Returns ``{"folder", "index", "volumes": [paths], "digests": {"<folder>/<name>":
    sha256}, "planned": the name asked for, "replaced": where the previous set
    was moved (or None), "refused": why an existing set was not replaced (or
    None), "recovered": [paths an interrupted earlier publish left for review]}``.
    """
    if not hasattr(body, "volumes"):
        raise ValueError("Volumes need a paged PDF result")
    if output_format != "markdown":
        raise ValueError("Volumes are Markdown only")
    from .engine.assemble import volume_names
    target = fs.stable_path(Path(target))
    if Path(source).resolve() == target.resolve():
        raise ValueError("Input and output refer to the same file")
    if fs.WINDOWS:
        fs.makedirs(target.parent, private=False)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
    volumes = body.volumes(split_pages)
    names = volume_names(target.stem, len(volumes), target.suffix)
    index_name = f"{target.stem}.index{target.suffix}"
    planned = volume_folder(target)
    for name in (planned.name, index_name, names[-1]):
        check_name(target.parent, name)
    recovered = recover(target.parent)
    stage = _Stage.create(target.parent)
    try:
        built = stage / _SET_DIR
        fs.mkdir(built)
        digests = {}
        for name, volume in zip(names, volumes):
            digests[name] = _write_stage(built / name, VolumeContent(body, volume, len(volumes)))
            stage.keep(built / name, digests[name])
        index_text = _sealed(body.index_markdown(volumes, names, split_pages), dict(digests))
        digests[index_name] = _write_stage(built / index_name, index_text)
        stage.keep(built / index_name, digests[index_name])
        # Every file is checked again in the stage, after it reached the disk.
        for name, digest in digests.items():
            if _file_sha256(built / name) != digest:
                raise OSError(errno.EIO, "A staged volume did not verify", name)
        _fsync_dir(built)
        with destination_lock(target.parent):
            recovered += _sweep_stages(target.parent, stage)
            replaced = refused = previous = None
            if overwrite and os.path.lexists(planned):
                refused = _set_problem(planned, index_name)
                if refused is None:
                    previous = file_identity(planned)
                    replaced = _move_aside(stage, planned)
            for folder in numbered_folders(planned):
                try:
                    _publish(stage, built, folder, members=digests, backup=replaced, previous=previous)
                    break
                except FileExistsError:
                    if replaced:
                        raise
                    continue
            _fsync_dir(target.parent)
        return {"folder": folder, "index": folder / index_name, "volumes": [folder / n for n in names],
                "digests": {f"{folder.name}/{n}": d for n, d in digests.items()}, "planned": planned,
                "replaced": replaced, "refused": refused, "recovered": recovered}
    finally:
        kept = stage.cleanup()
        recovered += kept
        _report(kept)


def _write_stage(path, content, output_format="markdown"):
    """Write ``content`` to the private stage file ``path``, synced; return its SHA-256."""
    try:
        with fs.pin(Path(path).parent):
            _write_output(path, content, output_format)
    except BaseException:
        if not fs.WINDOWS:
            Path(path).unlink(missing_ok=True)   # this process's own half-written file
        raise
    digest = _file_sha256(path)
    if digest is None:
        raise OSError(errno.EIO, "A staged file could not be read back", str(path))
    return digest


def _set_problem(folder, index_name):
    """None if ``folder`` is doc2md's own unmodified volume set, else why it is not."""
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        return None
    if fs.reparse(info) or not stat.S_ISDIR(info.st_mode):
        return "it is not a folder"
    if not fs.owned(folder, info):
        return "it belongs to another user"
    found = read_volume_set(folder / index_name)
    if found is None:
        return f"{index_name} is missing or was edited"
    expected = set(found["volumes"]) | {index_name}
    try:
        entries = fs.listdir(folder)
    except OSError as error:
        return f"it could not be listed ({error.strerror})"
    for entry in sorted(entries):
        if entry not in expected and entry != ".DS_Store" and not entry.startswith("._"):
            return f"{entry} is not part of the set"
    for name, digest in sorted(found["volumes"].items()):
        if _file_sha256(folder / name) != digest:
            return f"{name} is missing or changed since it was published"
    return None


def _move_aside(stage, folder):
    """Rename a verified previous set to a visible dated name beside it. Never deleted."""
    stamp = datetime.datetime.now().strftime("%Y-%m-%dT%H%M")
    for candidate in numbered_folders(folder.with_name(f"{folder.name}.replaced-{stamp}")):
        try:
            _install(stage, folder, candidate, directory=True)
            return candidate
        except FileExistsError:
            continue
        except FileNotFoundError:
            return None   # gone meanwhile: nothing to move aside




_SAFE_HTML_TAGS = frozenset({
    "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "b", "em", "i", "code", "pre", "blockquote",
    "ul", "ol", "li", "table", "thead", "tbody", "tfoot",
    "tr", "th", "td", "a", "del", "sup", "sub", "span", "div",
})
_DANGEROUS_HTML_TAGS = frozenset({
    "script", "style", "iframe", "object", "embed", "svg",
    "math", "noscript", "template", "form", "input", "meta",
    "link", "base", "audio", "video", "source",
})
_EXPORT_HTML_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src 'none'; "
    "script-src 'none'; object-src 'none'; frame-src 'none'; "
    "connect-src 'none'; base-uri 'none'; form-action 'none'"
)


def _safe_href(href: str) -> str | None:
    """Allow only http(s), mailto, or same-document #fragment anchors."""
    from urllib.parse import urlsplit
    if not isinstance(href, str):
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in href):
        return None
    cleaned = href.strip()
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme in ("http", "https"):
        return cleaned if parsed.netloc else None
    if scheme == "mailto":
        return cleaned
    if scheme == "" and parsed.netloc == "" and cleaned.startswith("#"):
        return cleaned
    return None


def _render_safe_html_body(markdown_content: str) -> str:
    """Render Markdown to an inert HTML fragment: raw HTML escaped, images stripped, safe links only."""
    import markdown as md
    from bs4 import BeautifulSoup, Comment, Declaration, Doctype, ProcessingInstruction

    parser = md.Markdown(extensions=["tables", "fenced_code"])
    for name in ("html_block",):
        if name in parser.preprocessors:
            parser.preprocessors.deregister(name)
    for name in ("html",):
        if name in parser.inlinePatterns:
            parser.inlinePatterns.deregister(name)
    raw_html = parser.convert(markdown_content or "")

    soup = BeautifulSoup(raw_html, "html.parser")
    for node in list(soup.find_all(string=lambda s: isinstance(s, (Comment, ProcessingInstruction, Declaration, Doctype)))):
        node.extract()

    for tag in list(soup.find_all(True)):
        name = (tag.name or "").lower()
        if name == "img":
            alt = str(tag.attrs.get("alt") or "").strip()
            tag.replace_with(f"[Image: {alt}]" if alt else "[Image]")
            continue
        if name in _DANGEROUS_HTML_TAGS:
            tag.decompose()
            continue
        if name not in _SAFE_HTML_TAGS:
            tag.unwrap()
            continue
        if name == "a":
            safe = _safe_href(tag.attrs.get("href"))
            if safe is None:
                tag.unwrap()
            else:
                tag.attrs = {"href": safe, "rel": "noopener noreferrer"}
        elif name in ("th", "td"):
            kept = {}
            for attr in ("colspan", "rowspan"):
                val = str(tag.attrs.get(attr, "")).strip()
                if val.isdigit() and int(val) >= 1:
                    kept[attr] = val
            tag.attrs = kept
        else:
            tag.attrs = {}

    return str(soup)


def _export_text(output, text):
    if fs.WINDOWS:
        fd = fs.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(text.encode("utf-8"))
    else:
        with open(output, "w", encoding="utf-8") as stream:
            stream.write(text)


class ExportManager:
    """Handles exporting to different formats."""

    @staticmethod
    def to_html(markdown_content, output_path):
        """Convert markdown to inert, CSP-protected HTML (no scripts, event handlers, or remote loads)."""
        try:
            html_body = _render_safe_html_body(markdown_content)

            full_html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="{_EXPORT_HTML_CSP}">
    <title>Converted Document</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
               max-width: 800px; margin: 40px auto; padding: 0 20px; line-height: 1.6; }}
        table {{ border-collapse: collapse; width: 100%; margin: 20px 0; }}
        th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
        th {{ background-color: #f5f5f5; }}
        code {{ background-color: #f5f5f5; padding: 2px 6px; border-radius: 3px; }}
        pre {{ background-color: #f5f5f5; padding: 15px; border-radius: 5px; overflow-x: auto; }}
    </style>
</head>
<body>
{html_body}
</body>
</html>"""

            _export_text(output_path, full_html)
            return True
        except Exception as e:
            raise Exception(f"HTML export failed: {str(e)}")

    @staticmethod
    def to_docx(markdown_content, output_path):
        """Convert markdown to DOCX."""
        Document = get_docx()
        if not Document:
            raise Exception("python-docx is required for DOCX export. Install with: pip install python-docx")

        try:
            doc = Document()

            lines = markdown_content.split('\n')
            for line in lines:
                line = line.strip()
                if not line:
                    continue

                # Headers
                if line.startswith('### '):
                    doc.add_heading(line[4:], level=3)
                elif line.startswith('## '):
                    doc.add_heading(line[3:], level=2)
                elif line.startswith('# '):
                    doc.add_heading(line[2:], level=1)
                elif line.startswith('---'):
                    doc.add_paragraph('─' * 50)
                elif line.startswith('- ') or line.startswith('* '):
                    doc.add_paragraph(line[2:], style='List Bullet')
                elif re.match(r'^\d+\. ', line):
                    doc.add_paragraph(re.sub(r'^\d+\. ', '', line), style='List Number')
                else:
                    # Handle bold and italic
                    p = doc.add_paragraph()
                    # Simple approach - just add text
                    clean_text = re.sub(r'\*{1,3}([^*]+)\*{1,3}', r'\1', line)
                    p.add_run(clean_text)

            doc.save(output_path)
            return True
        except Exception as e:
            raise Exception(f"DOCX export failed: {str(e)}")

    @staticmethod
    def to_txt(markdown_content, output_path):
        """Convert markdown to plain text."""
        try:
            # Remove markdown formatting
            text = markdown_content
            text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)  # Headers
            text = re.sub(r'\*{1,3}([^*]+)\*{1,3}', r'\1', text)  # Bold/italic
            text = re.sub(r'`([^`]+)`', r'\1', text)  # Inline code
            text = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'[Image: \1]', text)  # Images
            text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)  # Links
            text = re.sub(r'^[-*]\s+', '  * ', text, flags=re.MULTILINE)  # Lists
            text = re.sub(r'^\|.*\|$', '', text, flags=re.MULTILINE)  # Tables

            _export_text(output_path, text)
            return True
        except Exception as e:
            raise Exception(f"TXT export failed: {str(e)}")


