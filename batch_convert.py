#!/usr/bin/env python3
"""
Batch Processing CLI for PDF-to-Markdown Converter.

Convert an entire directory of documents to markdown (or other formats).
Supports parallel processing, recursive scanning, and multiple output formats.

Usage:
    python batch_convert.py /path/to/pdfs
    python batch_convert.py /path/to/pdfs --output /path/to/output --format html
    python batch_convert.py /path/to/pdfs --recursive --workers 4
"""

import os as _os
# Local-only: ONNX Runtime (pulled in by PyMuPDF layout and ChromaDB) enables
# Microsoft 1DS telemetry by default on macOS. It must be off before any import
# that can load onnxruntime. Set unconditionally; do not let callers re-enable it.
_os.environ["ORT_DISABLE_TELEMETRY"] = "1"


import argparse
import sys
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

# Ensure project root is on path
sys.path.insert(0, str(Path(__file__).parent))

from pdf_to_markdown import DocumentConverter, _check_availability

# Supported input extensions
SUPPORTED_EXTENSIONS = {'.pdf', '.docx', '.txt', '.msg', '.eml', '.epub', '.mobi'}
OUTPUT_SUFFIX = {'markdown': '.md', 'html': '.html', 'txt': '.txt'}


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
                 use_ai: bool = False) -> dict:
    """
    Convert a single file and return result info.

    Args:
        input_path: Path to the input file.
        output_dir: Directory for output files. Defaults to the markdown subfolder.
        output_format: One of 'markdown', 'html', 'txt'.
        use_ai: Whether to use AI enhancement.

    Returns:
        Dict with 'input', 'output', 'status', 'error', 'elapsed'.
    """
    start = time.time()
    input_path = Path(input_path)
    result = {
        'input': str(input_path),
        'output': None,
        'status': 'error',
        'error': None,
        'warnings': [],
        'elapsed': 0,
    }

    try:
        converter = DocumentConverter()

        # Determine output path
        out_dir = Path(output_dir) if output_dir else input_path.parent / "markdown"
        out_dir.mkdir(parents=True, exist_ok=True)

        out_path = out_dir / (input_path.stem + OUTPUT_SUFFIX[output_format])
        _, _, metrics = converter.convert_file(
            input_path, out_path, output_format=output_format, use_ai=use_ai)
        result["warnings"] = metrics.get("warnings", [])
        if metrics.get("failed_pages"):
            result.update(status="partial", output=str(out_path),
                          error=f"Check pages {metrics['failed_pages']}")
        else:
            result.update(status="success", output=str(out_path))

    except Exception as e:
        result['error'] = str(e)

    result['elapsed'] = round(time.time() - start, 2)
    return result


def main():
    """CLI entry point for batch conversion."""
    parser = argparse.ArgumentParser(
        description='Batch convert documents to Markdown (or HTML/TXT).',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python batch_convert.py ./documents
  python batch_convert.py ./documents --output ./converted --format html
  python batch_convert.py ./documents --recursive --workers 4
  python batch_convert.py ./documents --extensions .pdf .docx
        """
    )

    parser.add_argument('input_dir', help='Directory containing documents to convert')
    parser.add_argument('--output', '-o', help='Output directory (default: <input_dir>/markdown)')
    parser.add_argument('--format', '-f', choices=['markdown', 'html', 'txt'],
                        default='markdown', help='Output format (default: markdown)')
    parser.add_argument('--recursive', '-r', action='store_true',
                        help='Scan subdirectories recursively')
    parser.add_argument('--workers', '-w', type=int, default=1,
                        help='Number of parallel workers (default: 1)')
    parser.add_argument('--extensions', '-e', nargs='+',
                        help='File extensions to process (default: all supported)')
    parser.add_argument('--dry-run', action='store_true',
                        help='List files that would be converted without converting')

    args = parser.parse_args()

    _check_availability()

    # Find files
    extensions = args.extensions if args.extensions else None
    files = find_convertible_files(args.input_dir, extensions=extensions, recursive=args.recursive)

    output_root = Path(args.output) if args.output else Path(args.input_dir) / "markdown"
    root = Path(args.input_dir).resolve()
    resolved_output = output_root.resolve()
    if resolved_output == root:
        parser.error("Choose an output directory separate from the input")
    if resolved_output.is_relative_to(root):
        files = [f for f in files if not f.resolve().is_relative_to(resolved_output)]

    if not files:
        print(f"No convertible files found in: {args.input_dir}")
        return 0

    print(f"Found {len(files)} file(s) to convert")

    def destination(source):
        folder = output_root / source.relative_to(args.input_dir).parent
        if not folder.resolve().is_relative_to(resolved_output):
            parser.error("Output directory escapes the requested destination")
        return folder

    # Validate the complete plan before starting any worker, including case
    # collisions on the default macOS filesystem and links to other inputs.
    inputs = {(f.stat().st_dev, f.stat().st_ino) for f in files}
    targets = set()
    planned = []
    for source in files:
        target = destination(source) / (source.stem + OUTPUT_SUFFIX[args.format])
        key = str(target.resolve()).casefold()
        if key in targets or (target.exists() and (target.stat().st_dev, target.stat().st_ino) in inputs):
            print(f"Conflicting output: {target}", file=sys.stderr)
            return 1
        targets.add(key)
        if target.exists() or target.is_symlink():
            print(f"Skipping existing output: {target}")
        elif args.dry_run:
            print(f"  {source} → {target}")
        else:
            planned.append(source)

    if args.dry_run:
        return 0
    skipped = len(files) - len(planned)
    files = planned

    # Convert
    results = []
    if args.workers > 1:
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {
                executor.submit(convert_file, str(f), destination(f), args.format): f
                for f in files
            }
            for future in as_completed(futures):
                r = future.result()
                results.append(r)
                status = '✓' if r['status'] == 'success' else '✗'
                print(f"  {status} {Path(r['input']).name} ({r['elapsed']}s)"
                      + (f" - {r['error']}" if r['error'] else ""))
    else:
        for f in files:
            r = convert_file(str(f), destination(f), args.format)
            results.append(r)
            status = '✓' if r['status'] == 'success' else '✗'
            print(f"  {status} {f.name} ({r['elapsed']}s)"
                  + (f" - {r['error']}" if r['error'] else ""))

    for result in results:
        for warning in result["warnings"]:
            print(f"Warning: {Path(result['input']).name}: {warning}", file=sys.stderr)

    # Summary
    success = sum(1 for r in results if r['status'] == 'success')
    failed = len(results) - success
    total_time = sum(r['elapsed'] for r in results)

    print(f"\nDone: {success} succeeded, {failed} failed, {skipped} skipped, {total_time:.1f}s total")
    return 0 if failed == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
