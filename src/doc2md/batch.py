"""Folder conversion (moved from batch_convert.py; ``doc2md batch`` and the
``batch_convert.py`` shim both use it).

Output-safety rules from v2.4.2/2.4.3 hold unchanged:

* output goes to a separate folder (default ``<input>/markdown``), never beside
  the sources, and an output folder equal to the input is refused;
* the whole plan is validated before any work starts: case-insensitive name
  collisions and outputs that are hard links to inputs stop the run;
* existing outputs are skipped unless ``--overwrite`` is given;
* every file is staged and published atomically without replacing anything
  (hard link, or an exclusive create on exFAT/FAT/SMB), see ``publish_output``.
"""
import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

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
        if converted.failed_pages and out_path.exists() and not overwrite:
            raise ValueError("Incomplete conversion. Existing output preserved.")
        out_path = publish_output(input_path, out_path, converted.markdown, output_format,
                                  overwrite=overwrite)
        if converted.failed_pages:
            result.update(status="partial", output=str(out_path),
                          error=f"Check pages {converted.failed_pages}")
        else:
            result.update(status="success", output=str(out_path))

    except Doc2MdError as e:
        result['error'] = str(e)
        result['error_code'] = e.code
    except Exception as e:
        result['error'] = str(e)

    result['elapsed'] = round(time.time() - start, 2)
    return result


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
    root = Path(input_dir).resolve()
    resolved_output = output_root.resolve()
    if resolved_output == root:
        fail("Choose an output directory separate from the input")
    if resolved_output.is_relative_to(root):
        files = [f for f in files if not f.resolve().is_relative_to(resolved_output)]
    if output and (root / "markdown").resolve() != resolved_output:
        # A previous default run's output tree is not input either.
        default_tree = (root / "markdown").resolve()
        files = [f for f in files if not f.resolve().is_relative_to(default_tree)]

    if not files:
        print(f"No convertible files found in: {input_dir}", file=out)
        if as_json:
            print(json.dumps({"results": [], "succeeded": 0, "failed": 0, "skipped": 0}))
        return 0

    print(f"Found {len(files)} file(s) to convert", file=out)

    def destination(source):
        folder = output_root / source.relative_to(input_dir).parent
        if not folder.resolve().is_relative_to(resolved_output):
            fail("Output directory escapes the requested destination")
        return folder

    # Validate the complete plan before starting any worker, including case
    # collisions on the default macOS filesystem and links to other inputs.
    inputs = {(f.stat().st_dev, f.stat().st_ino) for f in files}
    targets = set()
    planned = []
    skipped_paths = []
    for source in files:
        target = destination(source) / (source.stem + OUTPUT_SUFFIX[output_format])
        key = str(target.resolve()).casefold()
        if key in targets or (target.exists() and (target.stat().st_dev, target.stat().st_ino) in inputs):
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
