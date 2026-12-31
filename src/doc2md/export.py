"""No-clobber atomic publishing and Markdown export (moved from pdf_to_markdown.py)."""
import errno
import hashlib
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
    stage = tempfile.mkdtemp(dir=target.parent)
    try:
        return _publish_staged(source, target, content, output_format, overwrite, unique, expected, stage, record)
    finally:
        _cleanup_stage(Path(stage))


def _cleanup_stage(stage):
    """Remove the private stage without ever deleting recursively.

    Only regular files are unlinked. Anything else (for example a folder that
    was moved aside and could not be put back) is left in place, so nothing
    the user owns is destroyed by cleanup.
    """
    for entry in list(stage.iterdir()):
        if _is_regular(entry):
            entry.unlink()
    try:
        stage.rmdir()
    except OSError:
        pass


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


def publish_volumes(source, target, body, split_pages, output_format="markdown", *, overwrite=False,
                    manifest=None, unique=False):
    """Publish ``name.vol01.md`` ... and ``name.index.md`` beside ``target``.

    Each file is published atomically and never replaces anything unless
    ``overwrite`` is set *and* ``manifest`` (name -> digest) proves the file
    is an unmodified doc2md export. All targets are checked before the first
    one is written, so a collision normally leaves nothing behind. Returns
    ``{"index": path, "volumes": [paths], "digests": {name: sha256}}``.
    """
    if not hasattr(body, "volumes"):
        raise ValueError("Volumes need a paged PDF result")
    manifest = manifest or {}
    index_path, plan = volume_targets(target, body, split_pages)
    targets = [path for path, _ in plan] + [index_path]
    records = {}
    for path in targets:
        if unique:
            continue
        if os.path.lexists(path):
            if not overwrite:
                raise FileExistsError(errno.EEXIST, "Output exists", str(path))
            require_replaceable(path)
            record = ExportRecord(manifest.get(path.name))
            if not record.matches(path):
                raise FileExistsError(errno.EEXIST, "Not an unmodified doc2md export", str(path))
            records[path] = (record, file_identity(path))
    written, digests = [], {}
    names = []
    for path, volume in plan:
        record, expected = records.get(path, (ExportRecord(manifest.get(path.name)), None))
        actual = publish_output(source, path, VolumeContent(body, volume, len(plan)), output_format,
                                overwrite=overwrite and path in records, unique=unique, expected=expected,
                                record=record)
        written.append(Path(actual))
        names.append(Path(actual).name)
        digests[Path(actual).name] = record.digest
    index_text = body.index_markdown([v for _, v in plan], names, split_pages)
    record, expected = records.get(index_path, (ExportRecord(manifest.get(index_path.name)), None))
    actual = publish_output(source, index_path, index_text, "markdown", overwrite=overwrite and index_path in records,
                            unique=unique, expected=expected, record=record)
    digests[Path(actual).name] = record.digest
    return {"index": Path(actual), "volumes": written, "digests": digests}


def _replace_verified(staged, target, expected, stage, record=None):
    """Replace ``target`` with ``staged`` only if it is still ``expected``.

    The current file is first renamed into the private stage folder (atomic),
    then checked there. Anything other than the expected file is put back;
    the verified file is removed with the stage folder only once the new file
    is published.
    """
    if expected is None:
        try:
            _create_exclusive(staged, target)
        except FileExistsError:
            raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target)) from None
        return
    aside = stage / ".replaced"
    try:
        os.rename(target, aside)
    except FileNotFoundError:
        raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target)) from None
    if (not _is_regular(aside) or file_identity(aside) != tuple(expected)
            or (record is not None and not record.matches(aside))):
        _put_back(aside, target)
        raise FileExistsError(errno.EEXIST, "Output changed during conversion", str(target))
    try:
        _create_exclusive(staged, target)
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


def _create_exclusive(staged, candidate):
    """Publish staged at candidate without ever replacing an existing file.

    Prefer a hard link (atomic). Filesystems such as exFAT, FAT32 and some SMB
    shares refuse links; there, copy into a file opened with O_EXCL instead.
    """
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


