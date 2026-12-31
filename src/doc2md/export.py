"""No-clobber atomic publishing and Markdown export (moved from pdf_to_markdown.py)."""
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ._deps import get_docx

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
    if not stat.S_ISREG(st.st_mode):
        raise FileExistsError(errno.EEXIST, "Existing output is not a regular file; it was kept", str(path))


def _is_regular(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


@dataclass
class ExportRecord:
    """Manifest proof for the prior file and hash of the bytes we actually staged."""
    prior: str | None = None
    digest: str | None = None

    def matches(self, path):
        if not self.prior:
            return False
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        and hashlib.file_digest(stream, "sha256").hexdigest() == self.prior)
        except OSError:
            return False


def publish_output(source, target, content, output_format="markdown", *, overwrite=False, unique=False,
                   expected=_CURRENT, record=None):
    """Publish a complete file atomically, refusing collisions by default.

    With ``overwrite``, only the file the caller checked is replaced:
    ``expected`` is its :func:`file_identity` from before the conversion
    (None: nothing was there, so the file is created exclusively). A file
    created or swapped in meanwhile is kept and ``FileExistsError`` is raised.
    Without ``expected`` the identity is taken now. CLI and MCP supply an
    ExportRecord to require a matching digest as well as filesystem identity.
    """
    source, target = Path(source), Path(target)
    if source.resolve() == target.resolve() or (target.exists() and source.samefile(target)):
        raise ValueError("Input and output refer to the same file")
    if isinstance(content, str):
        if not content.strip():
            raise ValueError("Conversion produced no content")
    elif not hasattr(content, "iter_markdown"):
        raise ValueError("Conversion produced no content")
    target.parent.mkdir(parents=True, exist_ok=True)
    if overwrite:
        require_replaceable(target)
        if expected is not None and record is not None and not record.matches(target):
            raise FileExistsError(errno.EEXIST, "Not an unmodified doc2md export", str(target))
    stage, lock = _new_stage(target.parent)
    try:
        return _publish_staged(source, target, content, output_format, overwrite, unique, expected, stage, record)
    finally:
        _cleanup_stage(Path(stage), lock)


_STAGE_PREFIX = ".doc2md-stage-"


def _new_stage(folder):
    """A private stage folder beside the output, locked while this process publishes.

    Stages a killed publish left behind (their lock is free) are swept first:
    they hold only doc2md's own staged or moved-aside files.
    """
    import fcntl
    _sweep_stages(folder)
    stage = Path(tempfile.mkdtemp(dir=folder, prefix=_STAGE_PREFIX))
    lock = os.open(stage / ".lock", os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    return stage, lock


def _sweep_stages(folder):
    import fcntl
    try:
        names = [n for n in os.listdir(folder) if n.startswith(_STAGE_PREFIX)]
    except OSError:
        return
    for name in names:
        stage = Path(folder) / name
        try:
            info = os.lstat(stage)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                continue
            lock = os.open(stage / ".lock", os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            continue
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(lock)
            continue  # a live publish
        _cleanup_stage(stage, lock)


def _cleanup_stage(stage, lock=None):
    """Remove the private stage without ever deleting recursively.

    Only regular files are unlinked. Anything else (for example a folder that
    was moved aside and could not be put back) is left in place, so nothing
    the user owns is destroyed by cleanup.
    """
    try:
        for entry in list(stage.iterdir()):
            if _is_regular(entry):
                entry.unlink(missing_ok=True)
        try:
            stage.rmdir()
        except OSError:
            pass
    finally:
        if lock is not None:
            os.close(lock)


def _publish_staged(source, target, content, output_format, overwrite, unique, expected, stage, record):
    staged = Path(stage) / target.name
    if output_format == "markdown":
        if isinstance(content, str):
            staged.write_text(content, encoding="utf-8")
        else:
            # Streamed from page checkpoints: the whole text is never in memory.
            with open(staged, "xb") as stream:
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
        if not export(text, str(staged)):
            raise ValueError("Export failed")
    if not staged.stat().st_size or (output_format != "docx" and not _has_text(staged)):
        raise ValueError("Export produced an empty file")
    if record is not None:
        with staged.open("rb") as stream:
            record.digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if overwrite:
        if expected is _CURRENT:
            expected = file_identity(target)
        _replace_verified(staged, target, expected, Path(stage), record)
        return target
    # A preflight existence check alone races concurrent writers.
    for candidate in numbered_paths(target):
        try:
            _create_exclusive(staged, candidate)
            return candidate
        except FileExistsError:
            if not unique:
                raise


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


def volume_targets(target, body, split_pages):
    """``(index path, [(volume path, Volume)])`` for ``target`` = ``name.md``."""
    from .engine.assemble import volume_names
    target = Path(target)
    volumes = body.volumes(split_pages)
    names = volume_names(target.stem, len(volumes), target.suffix)
    return (target.with_name(f"{target.stem}.index{target.suffix}"),
            [(target.with_name(name), volume) for name, volume in zip(names, volumes)])


# -- volume sets ---------------------------------------------------------------
#
# The index of a split export ends with a machine-readable block naming every
# volume and its SHA-256, then a seal: the SHA-256 of everything before it.
# A set is complete only if the seal holds, the block says "complete" and
# every listed volume is a regular file with the listed digest. While a set is
# being replaced the index is a sealed "publishing" marker that says so in
# plain words, so an interrupted publish never leaves a mixed set that looks
# complete, and a rerun can tell doc2md's own files from the user's.

_SET = "<!-- doc2md-volume-set "
_SEAL = "<!-- doc2md-index-sha256: "
_SET_LINE = re.compile(r"^<!-- doc2md-volume-set (\{.*\}) -->$", re.M)
_SEAL_LINE = re.compile(r"<!-- doc2md-index-sha256: ([0-9a-f]{64}) -->\n\Z")


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sealed(text, status, volumes, previous=None):
    block = {"version": 1, "status": status, "count": len(volumes), "volumes": volumes}
    if previous:
        block["previous"] = previous
    body = text + "\n" + _SET + json.dumps(block, sort_keys=True, ensure_ascii=False) + " -->\n"
    return body + _SEAL + _sha256_text(body) + " -->\n"


def _marker_text(stem, volumes, previous):
    return _sealed(f"# Index: {stem} — INCOMPLETE\n\n"
                   "doc2md was replacing this set of volumes and did not finish. The volume files beside this "
                   "index may mix two conversions. Do not rely on them: convert again (with --overwrite) to "
                   "finish, or delete them.\n", "publishing", volumes, previous)


def _read_regular(path, limit=16 << 20):
    """``(bytes, (dev, ino))`` of a regular single-link file, never through a link; else None."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            return None
        return stream.read(limit + 1), (info.st_dev, info.st_ino)


def _file_sha256(path):
    """SHA-256 of a regular, single-link file (never followed through a link), else None."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_volume_set(index_path):
    """The sealed volume-set block of a doc2md index, or None if absent, edited or not an index.

    Returns ``{"status", "count", "volumes": {name: sha256}, "previous": {...},
    "digest": sha256 of the index file}``.
    """
    loaded = _read_regular(index_path)
    if loaded is None:
        return None
    try:
        text = loaded[0].decode("utf-8")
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
    if (not isinstance(block, dict) or block.get("version") != 1
            or block.get("status") not in ("complete", "publishing")):
        return None
    sets = [block.get("volumes"), block.get("previous") or {}]
    if not all(isinstance(s, dict) and all(isinstance(k, str) and Path(k).name == k and isinstance(v, str)
                                           for k, v in s.items()) for s in sets):
        return None
    if block.get("count") != len(sets[0]):
        return None
    return {"status": block["status"], "count": block["count"], "volumes": sets[0], "previous": sets[1],
            "digest": _sha256_text(text)}


def _index_for(path):
    """``name.index.md`` for ``name.index.md`` or ``name.volNN.md``; else None."""
    path = Path(path)
    if path.name.endswith(".index" + path.suffix):
        return path
    match = re.fullmatch(r"(.+)\.vol\d{2,}", path.stem)
    return path.with_name(f"{match[1]}.index{path.suffix}") if match else None


def verify_volume_set(path):
    """What a reader may trust about the split export that ``path`` (an index or a volume) belongs to.

    ``state`` is ``complete`` (sealed index, every listed volume present with
    its recorded digest), ``publishing`` (an interrupted replacement: do not
    rely on it), ``incomplete`` (a volume is missing or changed),
    ``unverified`` (no intact doc2md index) or ``none`` (not part of a set).
    """
    index = _index_for(path)
    if index is None:
        return {"state": "none", "count": 0, "volumes": [], "problems": []}
    found = read_volume_set(index)
    if found is None:
        problem = "no intact doc2md index" if os.path.lexists(index) else "index missing"
        return {"state": "unverified", "count": 0, "volumes": [], "problems": [f"{index.name}: {problem}"]}
    names = sorted(found["volumes"])
    if found["status"] == "publishing":
        return {"state": "publishing", "count": found["count"], "volumes": names,
                "problems": [f"{index.name}: publishing was interrupted; the volumes may mix two conversions"]}
    problems = []
    for name in names:
        digest = _file_sha256(index.with_name(name))
        if digest is None:
            problems.append(f"{name}: missing or not a regular file")
        elif digest != found["volumes"][name]:
            problems.append(f"{name}: changed since it was published")
    if Path(path).name != index.name and Path(path).name not in found["volumes"]:
        problems.append(f"{Path(path).name}: not part of the set {index.name} lists")
    return {"state": "incomplete" if problems else "complete", "count": found["count"], "volumes": names,
            "problems": problems}


def _write_stage(staged, content, output_format):
    """Write ``content`` to the private ``staged`` path and return its SHA-256."""
    if output_format == "markdown":
        if isinstance(content, str):
            staged.write_text(content, encoding="utf-8")
        else:
            with open(staged, "xb") as stream:
                visible = False
                for chunk in content.iter_markdown():
                    stream.write(chunk.encode("utf-8"))
                    visible = visible or bool(chunk.strip())
            if not visible:
                raise ValueError("Conversion produced no content")
    else:
        raise ValueError("Volumes are Markdown only")
    if not staged.stat().st_size or not _has_text(staged):
        raise ValueError("Export produced an empty file")
    with staged.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def publish_volumes(source, target, body, split_pages, output_format="markdown", *, overwrite=False,
                    manifest=None, unique=False):
    """Publish ``name.vol01.md`` ... and ``name.index.md`` beside ``target`` as one set.

    Every volume and the index are staged privately first. Existing files are
    replaced only with ``overwrite`` and only when they are doc2md's own
    unmodified exports: their digest is in ``manifest`` (name -> sha256) or in
    the intact index of the set being replaced. The old index is first
    swapped for a sealed "publishing" marker, then the volumes are replaced,
    stale volumes of the old set that are unmodified exports are removed, and
    the final index goes in last. A reader (and :func:`verify_volume_set`)
    therefore sees the old complete set, the new complete set, or an index
    that says the set is incomplete. With ``unique`` the whole set takes the
    first numbered name that is free for every file. Returns
    ``{"index": path, "volumes": [paths], "digests": {name: sha256}}``.
    """
    if not hasattr(body, "volumes"):
        raise ValueError("Volumes need a paged PDF result")
    if output_format != "markdown":
        raise ValueError("Volumes are Markdown only")
    target = Path(target)
    if Path(source).resolve() == target.resolve():
        raise ValueError("Input and output refer to the same file")
    target.parent.mkdir(parents=True, exist_ok=True)
    stage, lock = _new_stage(target.parent)
    try:
        if unique:
            for candidate in numbered_paths(target):
                try:
                    return _publish_set(source, candidate, body, split_pages, {}, stage, exclusive=True)
                except FileExistsError:
                    continue
        return _publish_set(source, target, body, split_pages, manifest or {}, stage,
                            exclusive=not overwrite)
    finally:
        _cleanup_stage(stage, lock)


def _publish_set(source, target, body, split_pages, manifest, stage, *, exclusive):
    index_path, plan = volume_targets(target, body, split_pages)
    names = [path.name for path, _ in plan]
    if exclusive and any(os.path.lexists(p) for p in [index_path, *(path for path, _ in plan)]):
        raise FileExistsError(errno.EEXIST, "Output exists", str(index_path))
    # 1. Stage the whole new set privately.
    fresh = {}
    for path, volume in plan:
        fresh[path.name] = _write_stage(stage / path.name, VolumeContent(body, volume, len(plan)), "markdown")
    index_text = _sealed(body.index_markdown([v for _, v in plan], names, split_pages), "complete", fresh)
    (stage / index_path.name).write_text(index_text, encoding="utf-8")
    digests = dict(fresh, **{index_path.name: _sha256_text(index_text)})

    # 2. Check everything that would be replaced or removed before touching anything.
    current = read_volume_set(index_path)
    known = {}   # name -> digests that prove a file is one of doc2md's unmodified exports
    for name, digest in manifest.items():
        known.setdefault(name, set()).add(digest)
    if current is not None:
        for group in (current["volumes"], current["previous"]):
            for name, digest in group.items():
                known.setdefault(name, set()).add(digest)
    on_disk = {}   # name -> (identity, digest) of files we may replace
    if os.path.lexists(index_path):
        require_replaceable(index_path)
        digest = _file_sha256(index_path)
        if current is None and digest not in known.get(index_path.name, ()):
            raise FileExistsError(errno.EEXIST, "Not an unmodified doc2md export", str(index_path))
        on_disk[index_path.name] = (file_identity(index_path), digest)
    for name in names:
        path = index_path.with_name(name)
        if os.path.lexists(path):
            require_replaceable(path)
            digest = _file_sha256(path)
            if digest not in known.get(name, ()) and digest != fresh[name]:
                raise FileExistsError(errno.EEXIST, "Not an unmodified doc2md export", str(path))
            on_disk[name] = (file_identity(path), digest)
    stale = {}
    pattern = re.compile(rf"{re.escape(target.stem)}\.vol\d{{2,}}{re.escape(target.suffix)}")
    for name in sorted(os.listdir(target.parent)) if not exclusive else ():   # only when replacing a set
        if pattern.fullmatch(name) and name not in fresh:
            digest = _file_sha256(index_path.with_name(name))
            if digest is not None and digest in known.get(name, ()):
                stale[name] = (file_identity(index_path.with_name(name)), digest)

    # 3. Mark the set as being replaced. From here until step 6 the index says so.
    previous = {name: digest for name, (_, digest) in on_disk.items() if name != index_path.name}
    previous.update({name: digest for name, (_, digest) in stale.items()})
    marker = _marker_text(index_path.stem.removesuffix(".index"), fresh, previous)
    (stage / ".marker").write_text(marker, encoding="utf-8")
    created = []
    try:
        if index_path.name in on_disk:
            identity, digest = on_disk[index_path.name]
            _place(stage / ".marker", index_path, identity, stage, digest)
        else:
            _place(stage / ".marker", index_path, None, stage)
            created.append(index_path)
        marker_identity = file_identity(index_path)

        # 4. The volumes.
        for name in names:
            path = index_path.with_name(name)
            if name in on_disk:
                identity, digest = on_disk[name]
                if digest == fresh[name]:
                    continue  # already these bytes (an earlier, interrupted run)
                _place(stage / name, path, identity, stage, digest)
            else:
                _place(stage / name, path, None, stage)
                created.append(path)
    except FileExistsError:
        if exclusive:
            # A file appeared meanwhile: withdraw only what this call created.
            for path in reversed(created):
                if os.path.lexists(path) and _file_sha256(path) in (fresh.get(path.name), _sha256_text(marker)):
                    os.unlink(path)
        raise

    # 5. Stale volumes of the old set: only unmodified exports, re-checked after moving them aside.
    for name, (identity, digest) in stale.items():
        aside = stage / f".stale-{name}"
        try:
            os.rename(index_path.with_name(name), aside)
        except FileNotFoundError:
            continue
        if file_identity(aside) != identity or _file_sha256(aside) != digest:
            _put_back(aside, index_path.with_name(name))
        else:
            os.unlink(aside)

    # 6. The final index, last.
    _place(stage / index_path.name, index_path, marker_identity, stage, _sha256_text(marker))
    return {"index": index_path, "volumes": [path for path, _ in plan], "digests": digests}


def _place(staged, path, identity, stage, digest=None):
    """Publish ``staged`` at ``path``: create it exclusively (``identity`` None) or replace the
    file with that identity and digest. The staged file is moved, not linked, where the
    filesystem allows, so the published file is a single link even after a crash."""
    if identity is None:
        _create_exclusive(staged, path, move=True)
    else:
        _replace_verified(staged, path, identity, stage, ExportRecord(digest), move=True)
    staged.unlink(missing_ok=True)


def _rename_noreplace(source, target):
    """Atomically rename, failing with FileExistsError if ``target`` exists.

    True on success, False if this platform or filesystem cannot do it
    (the caller then links or copies exclusively instead).
    """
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
    if code == errno.EEXIST:
        raise FileExistsError(code, os.strerror(code), str(target))
    return False


def _replace_verified(staged, target, expected, stage, record=None, move=False):
    """Replace ``target`` with ``staged`` only if it is still ``expected``.

    The current file is first renamed into the private stage folder (atomic),
    then checked there. Anything other than the expected file is put back;
    the verified file is removed with the stage folder only once the new file
    is published.
    """
    if expected is None:
        try:
            _create_exclusive(staged, target, move)
        except FileExistsError:
            raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target)) from None
        return
    aside = stage / f".replaced-{Path(target).name}"
    try:
        os.rename(target, aside)
    except FileNotFoundError:
        raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target)) from None
    if (not _is_regular(aside) or file_identity(aside) != tuple(expected)
            or (record is not None and not record.matches(aside))):
        _put_back(aside, target)
        raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target))
    try:
        _create_exclusive(staged, target, move)
    except BaseException:
        _put_back(aside, target)
        raise


def _put_back(aside, target):
    """Return a file moved aside to ``target`` (or a numbered name beside it,
    if something else has appeared there meanwhile). Nothing is replaced."""
    for candidate in numbered_paths(Path(target)):
        try:
            os.link(aside, candidate, follow_symlinks=False)
            return candidate
        except FileExistsError:
            continue
        except OSError:
            # No hard links here (exFAT, folders): rename to a free name.
            if os.path.lexists(candidate):
                continue
            os.rename(aside, candidate)
            return candidate


def _create_exclusive(staged, candidate, move=False):
    """Publish staged at candidate without ever replacing an existing file.

    With ``move``, first try an atomic no-replace rename. Otherwise prefer a
    hard link (atomic). Filesystems such as exFAT, FAT32 and some SMB shares
    refuse links; there, copy into a file opened with O_EXCL instead.
    """
    if move and _rename_noreplace(staged, candidate):
        return
    try:
        os.link(staged, candidate)
        return
    except FileExistsError:
        raise
    except OSError:
        pass  # links unsupported here: fall back to an exclusive create
    with open(candidate, "xb") as out:
        try:
            with open(staged, "rb") as src:
                shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            try:
                os.unlink(candidate)
            except OSError:
                pass
            raise


class ExportManager:
    """Handles exporting to different formats."""

    @staticmethod
    def to_html(markdown_content, output_path):
        """Convert markdown to HTML."""
        try:
            import markdown as md
            html = md.markdown(markdown_content, extensions=['tables', 'fenced_code'])

            # Wrap in basic HTML document
            full_html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>Converted Document</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
               max-width: 800px; margin: 40px auto; padding: 0 20px; line-height: 1.6; }}
        table {{ border-collapse: collapse; width: 100%; margin: 20px 0; }}
        th, td {{ border: 1px solid #ddd; padding: 8px; text-align: left; }}
        th {{ background-color: #f5f5f5; }}
        code {{ background-color: #f5f5f5; padding: 2px 6px; border-radius: 3px; }}
        pre {{ background-color: #f5f5f5; padding: 15px; border-radius: 5px; overflow-x: auto; }}
        img {{ max-width: 100%; height: auto; }}
    </style>
</head>
<body>
{html}
</body>
</html>"""

            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(full_html)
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

            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(text)
            return True
        except Exception as e:
            raise Exception(f"TXT export failed: {str(e)}")


