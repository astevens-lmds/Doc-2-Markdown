"""Folder conversion (moved from batch_convert.py; ``doc2md batch`` and the
``batch_convert.py`` shim both use it).

Output-safety rules from v2.4.2/2.4.3 hold unchanged:

* output goes to a separate folder (default ``<input>/markdown``), never beside
  the sources, and an output folder that is the input (compared by filesystem
  identity, so case and Unicode aliases count) is refused;
* only a dedicated child destination may lie inside the input tree: with any
  other destination (for example an ancestor, ``-o .`` from the parent) a plan
  whose target re-enters the input tree is refused before any work starts;
* only the selected destination, and outputs a previous default run verifiably
  generated, are left out of the inputs; every other source is converted;
* the whole plan is validated before any work starts: case-insensitive name
  collisions and outputs that are hard links to inputs stop the run;
* existing outputs are skipped unless ``--overwrite`` is given, and a partial
  conversion never replaces an existing file, even with ``--overwrite``: it is
  written beside it as ``<name>.partial.<ext>``;
* every file is staged and published atomically without replacing anything
  (hard link, or an exclusive create on exFAT/FAT/SMB), see ``publish_output``.
"""
import argparse
import json
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from ._paths import identity, is_within
from .api import SUPPORTED_EXTENSIONS as _SUPPORTED, convert
from .errors import Doc2MdError
from .options import ConvertOptions

# Supported input extensions
SUPPORTED_EXTENSIONS = set(_SUPPORTED)
OUTPUT_SUFFIX = {'markdown': '.md', 'html': '.html', 'txt': '.txt', 'docx': '.docx'}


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

    if recursive:
        files = [f for f in root.rglob('*') if f.suffix.lower() in exts and f.is_file()]
    else:
        files = [f for f in root.iterdir() if f.suffix.lower() in exts and f.is_file()]

    return sorted(files)


def convert_file(input_path: str, output_dir: str = None, output_format: str = 'markdown',
                 use_ai: bool = False, *, options: ConvertOptions = None,
                 overwrite: bool = False) -> dict:
    """
    Convert a single file and return result info.

    Args:
        input_path: Path to the input file.
        output_dir: Directory for output files. Defaults to the markdown subfolder.
        output_format: One of 'markdown', 'html', 'txt', 'docx'.
        use_ai: Kept for v2 compatibility. Batch AI needs a configured provider,
            which this entry point never had, so it is refused.
        options: ConvertOptions for the conversion.
        overwrite: Replace an existing output file.

    Returns:
        Dict with 'input', 'output', 'status', 'error', 'warnings', 'pages', 'elapsed'.
    """
    from .export import publish_output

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
        out_dir.mkdir(parents=True, exist_ok=True)

        out_path = out_dir / (input_path.stem + OUTPUT_SUFFIX[output_format])
        converted = convert(input_path, options)
        result["warnings"] = list(converted.warnings)
        result["pages"] = [page.status for page in converted.pages]
        kept = None
        if converted.failed_pages and (out_path.exists() or out_path.is_symlink()):
            # Never replace a file with a partial result, even with --overwrite.
            kept = out_path
            out_path = publish_output(input_path, partial_path(out_path), converted.markdown,
                                      output_format, unique=True)
        else:
            out_path = publish_output(input_path, out_path, converted.markdown, output_format,
                                      overwrite=overwrite)
        if converted.failed_pages:
            message = f"Check pages {converted.failed_pages}"
            if kept is not None:
                message += f"; existing {kept.name} kept, partial result in {out_path.name}"
            result.update(status="partial", output=str(out_path), error=message)
        else:
            result.update(status="success", output=str(out_path))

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


def _generated_by_default_run(path, root, default_tree, extensions):
    """True for ``<input>/markdown/<rel>/<stem>.<out>`` whose source
    ``<input>/<rel>/<stem>.<ext>`` exists: an export a default run wrote."""
    if path.suffix.lower() not in OUTPUT_SUFFIX.values():
        return False
    try:
        relative = path.resolve().relative_to(Path(default_tree).resolve())
    except ValueError:
        return False
    folder = Path(root) / relative.parent
    return any((folder / (path.stem + ext)).is_file() and not is_within(folder / (path.stem + ext), default_tree)
               for ext in extensions if ext != path.suffix.lower())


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
    default_tree = root / "markdown"
    if output and default_tree.is_dir() and not is_within(root, default_tree):
        # A previous default run's exports (a .txt or .docx beside its source's
        # stem) are not input. Genuine documents in that folder still are.
        files = [f for f in files if not (is_within(f, default_tree) and _generated_by_default_run(
            f, root, default_tree, SUPPORTED_EXTENSIONS))]

    if not files:
        print(f"No convertible files found in: {input_dir}", file=out)
        if as_json:
            print(json.dumps({"results": [], "succeeded": 0, "failed": 0, "skipped": 0}))
        return 0

    print(f"Found {len(files)} file(s) to convert", file=out)

    def destination(source):
        folder = output_root / source.relative_to(input_dir).parent
        if not is_within(folder, output_root):
            fail("Output directory escapes the requested destination")
        return folder

    # Validate the complete plan before starting any worker, including case
    # collisions on the default macOS filesystem and links to other inputs.
    inputs = {identity(f) for f in files}
    targets = set()
    planned = []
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
        if (target.exists() or target.is_symlink()) and not overwrite:
            print(f"Skipping existing output: {target}", file=out)
            skipped_paths.append(str(source))
        elif dry_run:
            print(f"  {source} → {target}", file=out)
        else:
            planned.append(source)

    if dry_run:
        return 0
    skipped = len(files) - len(planned)
    files = planned

    def one(source):
        return convert_file(str(source), destination(source), output_format,
                            options=options, overwrite=overwrite)

    # Convert
    results = []
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(one, f): f for f in files}
            for future in as_completed(futures):
                r = future.result()
                results.append(r)
                status = '✓' if r['status'] == 'success' else '✗'
                print(f"  {status} {Path(r['input']).name} ({r['elapsed']}s)"
                      + (f" - {r['error']}" if r['error'] else ""), file=out)
    else:
        for f in files:
            r = one(f)
            results.append(r)
            status = '✓' if r['status'] == 'success' else '✗'
            print(f"  {status} {f.name} ({r['elapsed']}s)"
                  + (f" - {r['error']}" if r['error'] else ""), file=out)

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
                          "failed": failed, "elapsed": round(total_time, 2)}, ensure_ascii=False))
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
