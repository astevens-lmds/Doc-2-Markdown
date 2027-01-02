"""Folder conversion (moved from batch_convert.py; ``doc2md batch`` and the
``batch_convert.py`` shim both use it).

Output-safety rules from v2.4.2/2.4.3 hold unchanged:

* output goes to a separate folder (default ``<input>/markdown``), never beside
  the sources, and an output folder that is the input (compared by filesystem
  identity, so case and Unicode aliases count) is refused;
* only a dedicated child destination may lie inside the input tree: with any
  other destination (for example an ancestor, ``-o .`` from the parent) a plan
  whose target re-enters the input tree is refused before any work starts;
* only the selected destination, and exports an earlier run verifiably
  published, are left out of the inputs; every other source is converted. Each
  run records what it published, with SHA-256, in ``.doc2md-exports.json`` in
  its destination; a file is an export only if such a manifest in one of its
  folders lists it with its current bytes. Left-out exports are reported;
  stems and folder names prove nothing;
* the whole plan is validated before any work starts: case-insensitive name
  collisions and outputs that are hard links to inputs stop the run;
* existing outputs are skipped unless ``--overwrite`` is given, which replaces
  only an unmodified export seen when the plan was made: a file
  created or swapped in during conversion is kept and reported. The replaced
  export is moved into ``.doc2md-replaced/`` in its folder, never deleted;
* a partial conversion is always published exclusively as
  ``<name>.partial.<ext>`` (numbered on collision), even with no existing file,
  and never replaces anything;
* every file is staged and published atomically without replacing anything
  (an exclusive rename, or an exclusive placeholder on exFAT/FAT/SMB), see
  ``publish_output``.
"""
import argparse
import hashlib
import json
import os
import stat
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import _safe_files as fs
from ._paths import identity, is_appledouble, is_within
from .api import SUPPORTED_EXTENSIONS as _SUPPORTED, convert
from .errors import Doc2MdError
from .options import ConvertOptions

# Supported input extensions
SUPPORTED_EXTENSIONS = set(_SUPPORTED)
OUTPUT_SUFFIX = {'markdown': '.md', 'html': '.html', 'txt': '.txt', 'docx': '.docx'}
_UNCHECKED = object()


def find_convertible_files(directory: str, extensions: list = None, recursive: bool = False) -> list:
    """
    Find all convertible files in a directory.

    Args:
        directory: Path to scan.
        extensions: List of extensions to include (e.g., ['.pdf', '.docx']).
                   Defaults to all supported extensions.
        recursive: Whether to scan subdirectories.

    Returns:
        Sorted list of Path objects.
    """
    exts = set(extensions) if extensions else SUPPORTED_EXTENSIONS
    root = Path(directory)

    if not root.is_dir():
        return []

    if fs.WINDOWS:
        files = []
        base = fs.open(root, fs.DIRECTORY)
        try:
            for rel, dirs, names, parent in fs.fwalk(".", dir_fd=base):
                if not recursive:
                    dirs.clear()
                for name in names:
                    if Path(name).suffix.lower() not in exts:
                        continue
                    info = fs.stat_at(name, dir_fd=parent)
                    if stat.S_ISREG(info.st_mode) and not fs.reparse(info) and not is_appledouble(name, parent):
                        files.append(root / rel / name)
        finally:
            fs.close(base)
        return sorted(files)

    candidates = root.rglob('*') if recursive else root.iterdir()
    # macOS ._name metadata companions (exFAT/SMB volumes) are not documents.
    files = [f for f in candidates
             if f.suffix.lower() in exts and f.is_file() and not is_appledouble(f)]

    return sorted(files)


def convert_file(input_path: str, output_dir: str = None, output_format: str = 'markdown',
                 use_ai: bool = False, *, options: ConvertOptions = None,
                 overwrite: bool = False, expected=_UNCHECKED, record=None, execution=None) -> dict:
    """
    Convert a single file and return result info.

    Args:
        input_path: Path to the input file.
        output_dir: Directory for output files. Defaults to the markdown subfolder.
        output_format: One of 'markdown', 'html', 'txt', 'docx'.
        use_ai: Kept for v2 compatibility. Batch AI needs a configured provider,
            which this entry point never had, so it is refused.
        options: ConvertOptions for the conversion.
        overwrite: Replace an existing output file: only the one whose
            ``file_identity`` is ``expected`` (taken when the plan was made;
            None means nothing was there). Default: the file there now.

    Returns:
        Dict with 'input', 'output', 'status', 'error', 'warnings', 'pages', 'elapsed'.
    """
    from .export import ExportRecord, file_identity, publish_output

    start = time.time()
    input_path = Path(input_path)
    result = {
        'input': str(input_path),
        'output': None,
        'status': 'error',
        'error': None,
        'warnings': [],
        'pages': [],
        'elapsed': 0,
    }

    try:
        if use_ai:
            raise ValueError("Select an AI provider and model")

        # Determine output path
        out_dir = Path(output_dir) if output_dir else input_path.parent / "markdown"
        if fs.WINDOWS:
            fs.makedirs(out_dir, private=False)
        else:
            out_dir.mkdir(parents=True, exist_ok=True)

        out_path = out_dir / (input_path.stem + OUTPUT_SUFFIX[output_format])
        if expected is _UNCHECKED:
            expected = file_identity(out_path)
        if record is None:
            record = ExportRecord(read_manifest(out_dir).get(out_path.name))
        converted = convert(input_path, options, execution=execution)
        result["warnings"] = list(converted.warnings)
        result["pages"] = [page.status for page in converted.pages]
        result["trust_summary"] = converted.trust_summary()
        if converted.outcome == "failed":
            converted.release()
            raise converted.all_failed()  # nothing converted: no output, not even .partial
        kept = None
        if converted.failed_pages:
            # A partial result is always published exclusively under a
            # .partial name and never replaces anything, even with --overwrite.
            if os.path.lexists(out_path):
                kept = out_path
            out_path = publish_output(input_path, partial_path(out_path), converted.body,
                                      output_format, unique=True, record=record)
        else:
            try:
                out_path = publish_output(input_path, out_path, converted.body, output_format,
                                          overwrite=overwrite, expected=expected, record=record)
            except FileExistsError:
                moved = f" The previous export is in {record.backup}." if record.backup else ""
                raise FileExistsError(f"{out_path.name} changed during conversion or is not an unmodified doc2md "
                                      f"export; kept it.{moved}" if overwrite else f"{out_path.name} exists; kept it"
                                      ) from None
        if converted.failed_pages:
            message = f"Check pages {converted.failed_pages}; partial result in {out_path.name}"
            if kept is not None:
                message += f"; existing {kept.name} kept"
            result.update(status="partial", output=str(out_path), error=message)
        else:
            result.update(status="success", output=str(out_path))
        if record.backup:
            result["backup"] = str(record.backup)
        converted.release()

    except Doc2MdError as e:
        result['error'] = str(e)
        result['error_code'] = e.code
    except Exception as e:
        result['error'] = str(e)

    result['elapsed'] = round(time.time() - start, 2)
    return result


def partial_path(target):
    """``record.md`` -> ``record.partial.md``: where an incomplete result goes."""
    target = Path(target)
    return target.with_name(f"{target.stem}.partial{target.suffix}")


MANIFEST = ".doc2md-exports.json"
_NOFOLLOW = fs.NOFOLLOW


def _sha256(path, *, dir_fd=None):
    """SHA-256 of a regular file, never read through a link."""
    fd = fs.open(path, os.O_RDONLY | _NOFOLLOW | fs.NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(fs.fstat(stream.fileno()).st_mode):
            raise OSError("not a regular file")
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def read_manifest(folder, *, dir_fd=None) -> dict:
    """``{relative output path: sha256}`` from the doc2md manifest in ``folder``.

    The manifest lists the files a batch run published there. A missing,
    linked or malformed manifest vouches for nothing.
    """
    try:
        fd = fs.open(Path(folder) / MANIFEST, os.O_RDONLY | _NOFOLLOW | fs.NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return {}
    try:
        with os.fdopen(fd, "rb") as stream:
            info = fs.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return {}
            data = json.loads(stream.read(16 << 20))
    except (OSError, ValueError):
        return {}
    files = data.get("files") if isinstance(data, dict) and data.get("doc2md_exports") == 1 else None
    if not isinstance(files, dict):
        return {}
    return {rel: entry["sha256"] for rel, entry in files.items()
            if isinstance(rel, str) and isinstance(entry, dict) and isinstance(entry.get("sha256"), str)}


def record_exports(output_root, published) -> None:
    """Add ``{relative path: sha256}`` to the manifest in ``output_root``.

    Staged in a private exclusive temporary file and renamed into place, so a
    linked or unrecognized manifest is left alone.
    """
    if not published:
        return
    output_root = Path(output_root)
    fs.validate(output_root)
    prior = read_manifest(output_root)
    if os.path.lexists(output_root / MANIFEST) and not prior:
        raise FileExistsError("Unrecognized export manifest")
    files = {rel: {"sha256": digest} for rel, digest in prior.items()}
    files.update({rel: {"sha256": digest} for rel, digest in published.items()})
    payload = json.dumps({"doc2md_exports": 1, "files": dict(sorted(files.items()))}, indent=1)
    fd, staged = fs.mkstemp(prefix=".doc2md-exports-", suffix=".tmp", dir=output_root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
        fs.replace(staged, output_root / MANIFEST)
    except BaseException:
        try:
            fs.unlink(staged)
        except OSError:
            pass
        raise


def _verified_export(path, root, manifests, *, dir_fd=None) -> bool:
    """True if a doc2md manifest in a folder between ``path`` and ``root``
    lists ``path`` with the SHA-256 of its current bytes: an unmodified export
    of an earlier run. Stems and folder names prove nothing."""
    folder, root = path.parent, Path(root)
    digest = None
    while True:
        if folder not in manifests:
            manifests[folder] = read_manifest(folder)
        expected = manifests[folder].get(path.relative_to(folder).as_posix())
        if expected is not None:
            try:
                digest = digest or _sha256(path if dir_fd is None else path.name, dir_fd=dir_fd)
            except OSError:
                return False
            if digest == expected:
                return True
        if folder == root or folder == folder.parent:
            return False
        folder = folder.parent


def run(input_dir, output=None, output_format="markdown", recursive=False, workers=1,
        extensions=None, dry_run=False, *, overwrite=False, options=None, as_json=False,
        error=None):
    """Plan, validate and convert a folder. Returns the process exit code."""
    def fail(message):
        if error:
            error(message)
        raise SystemExit(message)

    # With --json, stdout carries only the JSON summary; progress goes to stderr.
    out = sys.stderr if as_json else sys.stdout

    if fs.WINDOWS:
        try:
            input_dir = fs.stable_path(Path(input_dir))
            if output:
                output = fs.stable_path(Path(output))
        except OSError as exc:
            fail(str(exc))
    # Find files
    files = find_convertible_files(input_dir, extensions=extensions or None, recursive=recursive)

    output_root = Path(output) if output else Path(input_dir) / "markdown"
    root = Path(input_dir)
    if is_within(root, output_root) and is_within(output_root, root):
        fail("Choose an output directory separate from the input")
    # A destination inside the input is a dedicated child folder; leave it out
    # of the inputs, nothing else wholesale.
    child_destination = is_within(output_root, root)
    if child_destination:
        files = [f for f in files if not is_within(f, output_root)]
    # Earlier runs' exports (a .txt or .docx in a previous destination inside
    # the input) are not input, but only when a doc2md manifest lists them with
    # their current bytes. Anything unverified is converted; nothing is guessed.
    manifests, exports = {}, []
    for f in files:
        if _verified_export(f, root, manifests):
            exports.append(f)
            print(f"Leaving out previous doc2md export: {f}", file=out)
    files = [f for f in files if f not in exports]

    if not files:
        print(f"No convertible files found in: {input_dir}", file=out)
        if as_json:
            print(json.dumps({"results": [], "succeeded": 0, "failed": 0, "skipped": [],
                              "exports": [str(f) for f in exports]}))
        return 0

    print(f"Found {len(files)} file(s) to convert", file=out)

    def destination(source):
        folder = output_root / source.relative_to(input_dir).parent
        if not is_within(folder, output_root):
            fail("Output directory escapes the requested destination")
        return folder

    # Validate the complete plan before starting any worker, including case
    # collisions on the default macOS filesystem and links to other inputs.
    from .export import ExportRecord, file_identity, recover
    if not dry_run:
        # A publish killed after claiming its output name can leave an empty
        # placeholder there. Clear it (under each destination's publish lock)
        # before deciding which outputs already exist, or the retry would skip
        # that source and report success with its output missing.
        for folder in sorted({destination(f) for f in files}):
            if folder.is_dir():
                recover(folder)
    previous = read_manifest(output_root)
    records = {}
    inputs = {identity(f) for f in files}
    targets = set()
    planned = []
    expected = {}
    skipped_paths = []
    for source in files:
        target = destination(source) / (source.stem + OUTPUT_SUFFIX[output_format])
        if not child_destination and is_within(target, root):
            # An ancestor destination (-o . from the parent) maps a nested
            # cases/cases/x.pdf onto cases/x.txt: never write into the input
            # tree except through a dedicated child destination.
            fail(f"Output {target} would land inside the input folder. "
                 "Choose a destination outside it, or a subfolder of it.")
        key = unicodedata.normalize("NFD", str(target.resolve())).casefold()
        clash = key in targets or (target.exists() and identity(target) in inputs)
        # Whatever the filters selected, never write over a file that sits in
        # the input folder outside the destination.
        clash = clash or ((target.exists() or target.is_symlink()) and is_within(target, root)
                          and not is_within(target, output_root))
        if clash:
            print(f"Conflicting output: {target}", file=sys.stderr)
            return 1
        targets.add(key)
        if overwrite and (target.is_symlink() or (target.exists() and not target.is_file())):
            print(f"Conflicting output (not a regular file, kept): {target}", file=sys.stderr)
            return 1
        if (target.exists() or target.is_symlink()) and not overwrite:
            print(f"Skipping existing output: {target}", file=out)
            skipped_paths.append(str(source))
        elif dry_run:
            print(f"  {source} → {target}", file=out)
        else:
            planned.append(source)
            # --overwrite replaces only the file seen now (None: none there).
            expected[source] = file_identity(target)
            records[source] = ExportRecord(previous.get(target.relative_to(output_root).as_posix()))

    if dry_run:
        return 0
    skipped = len(files) - len(planned)
    files = planned

    from .engine import Execution
    # Files already run in parallel: keep each file's pages in its own thread.
    # min_parallel_windows=1 runs Docling windows in a child process that exits, so a
    # short scan never leaves a cached Docling model in this long-lived process (about
    # 2 GB) while a later file's workers hold the Docling slots.
    execution = (Execution(workers=1, min_parallel_windows=1) if workers > 1
                 else Execution(min_parallel_windows=1))

    def one(source):
        return convert_file(str(source), destination(source), output_format,
                            options=options, overwrite=overwrite, expected=expected[source], record=records[source],
                            execution=execution)

    # Convert. Every published file goes into the destination's manifest, so a
    # later run can verify it as an export rather than guess.
    results = []
    published = {}

    def finished(r):
        results.append(r)
        status = '✓' if r['status'] == 'success' else '✗'
        print(f"  {status} {Path(r['input']).name} ({r['elapsed']}s)"
              + (f" - {r['error']}" if r['error'] else ""), file=out)
        if r.get("backup"):
            print(f"    previous export moved to {r['backup']}", file=out)
        if r["output"]:
            relative = Path(r["output"]).relative_to(output_root).as_posix()
            published[relative] = records[Path(r["input"])].digest
    try:
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = {executor.submit(one, f): f for f in files}
                for future in as_completed(futures):
                    finished(future.result())
        else:
            for f in files:
                finished(one(f))
    finally:
        try:
            record_exports(output_root, published)
        except OSError as error:
            print(f"Warning: could not update {MANIFEST}: {error.strerror or error}", file=sys.stderr)

    for result in results:
        for warning in result["warnings"]:
            print(f"Warning: {Path(result['input']).name}: {warning}", file=sys.stderr)

    # Summary
    success = sum(1 for r in results if r['status'] == 'success')
    failed = len(results) - success
    total_time = sum(r['elapsed'] for r in results)

    print(f"\nDone: {success} succeeded, {failed} failed, {skipped} skipped, {total_time:.1f}s total",
          file=out)
    if as_json:
        print(json.dumps({"results": results, "skipped": skipped_paths, "succeeded": success,
                          "failed": failed, "exports": [str(f) for f in exports],
                          "elapsed": round(total_time, 2)}, ensure_ascii=False))
    return 0 if failed == 0 else 1


def add_arguments(parser, legacy=False):
    parser.add_argument('input_dir', help='Directory containing documents to convert')
    parser.add_argument('--output', '-o', help='Output directory (default: <input_dir>/markdown)')
    parser.add_argument('--format', '-f', choices=['markdown', 'html', 'txt'] + ([] if legacy else ['docx']),
                        default='markdown', help='Output format (default: markdown)')
    parser.add_argument('--recursive', '-r', action='store_true',
                        help='Scan subdirectories recursively')
    parser.add_argument('--workers', '-w', type=int, default=1,
                        help='Number of parallel workers (default: 1)')
    parser.add_argument('--extensions', '-e', nargs='+',
                        help='File extensions to process (default: all supported)')
    parser.add_argument('--dry-run', action='store_true',
                        help='List files that would be converted without converting')


def main(argv=None):
    """v2 ``python batch_convert.py`` entry point, kept for compatibility."""
    parser = argparse.ArgumentParser(
        description='Batch convert documents to Markdown (or HTML/TXT).',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python batch_convert.py ./documents
  python batch_convert.py ./documents --output ./converted --format html
  python batch_convert.py ./documents --recursive --workers 4
  python batch_convert.py ./documents --extensions .pdf .docx

New: the same options are available as `doc2md batch`.
        """
    )
    add_arguments(parser, legacy=True)
    args = parser.parse_args(argv)
    return run(args.input_dir, args.output, args.format, args.recursive, args.workers,
               args.extensions, args.dry_run, error=parser.error)
