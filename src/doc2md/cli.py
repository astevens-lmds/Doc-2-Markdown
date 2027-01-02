"""``doc2md`` command line: convert, batch, inspect and the golden-gate lab.

stdout carries only the requested output (Markdown or ``--json``); progress,
warnings and logs go to stderr. Exit codes: 0 success, 1 failure, 2 usage
error, 3 converted with failed pages (``convert`` only).
"""
from __future__ import annotations

import os as _os
# Local-only: ONNX Runtime (pulled in by PyMuPDF layout and ChromaDB) enables
# Microsoft 1DS telemetry by default on macOS. It must be off before any import
# that can load onnxruntime. Set unconditionally; do not let callers re-enable it.
_os.environ["ORT_DISABLE_TELEMETRY"] = "1"
# Hugging Face Hub (sentence-transformers, rag-local) makes registry and telemetry
# requests even with local_files_only=True. Models must already be on disk.
_os.environ["HF_HUB_OFFLINE"] = "1"
_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
_os.environ["HF_HUB_DISABLE_UPDATE_CHECK"] = "1"
_os.environ["TRANSFORMERS_OFFLINE"] = "1"
_os.environ["DO_NOT_TRACK"] = "1"
_os.environ["OTEL_SDK_DISABLED"] = "true"

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from . import __version__

EXIT_OK, EXIT_FAILED, EXIT_PARTIAL = 0, 1, 3


def _bates_prefix(value):
    from .options import ConvertOptions
    try:
        return ConvertOptions(bates_prefix=value).bates_prefix
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _add_conversion_options(parser):
    group = parser.add_argument_group("conversion options (defaults match the v2 app)")
    group.add_argument("--force-ocr", action="store_true", help="OCR every PDF page (Docling or Tesseract)")
    group.add_argument("--ocr-engine", choices=["auto", "docling", "tesseract"], default="auto",
                       help="OCR/layout backend for scanned & complex pages (default: auto -> Docling)")
    group.add_argument("--tables", choices=["auto", "pdfplumber", "tabula", "off"], default="auto",
                       help="PDF table detection on the per-page path (tabula needs Java)")
    group.add_argument("--no-fast-path", action="store_true",
                       help="Skip PyMuPDF4LLM and use the per-page extractor")
    group.add_argument("--tika", action="store_true", help="Use a local Apache Tika server (needs Java)")
    group.add_argument("--keep-pleading-numbers", action="store_true", help="Keep pleading-paper line numbers")
    group.add_argument("--strip-repeated-headers-footers", action="store_true",
                       help="Keep the first copy on 3+ consecutive pages. Protect dates, patient identifiers, "
                            "confidentiality and protective order notices, and Bates labels. Flag removals for review.")
    group.add_argument("--bates-prefix", type=_bates_prefix, default="", help="Also protect this literal prefix followed by digits")
    group.add_argument("--no-headers", action="store_true", help="Do not infer headings from font sizes")
    group.add_argument("--no-metadata", action="store_true", help="Omit the YAML front matter")
    group.add_argument("--wrap-xml", action="store_true", help='Wrap output in <document name="...">')


def _options(args):
    from .options import ConvertOptions
    return ConvertOptions(force_ocr=args.force_ocr, tables=args.tables,
                          ocr_engine=getattr(args, "ocr_engine", "auto"),
                          fast_path=not args.no_fast_path,
                          keep_pleading_numbers=args.keep_pleading_numbers,
                          strip_repeated_headers_footers=args.strip_repeated_headers_footers,
                          bates_prefix=args.bates_prefix,
                          use_tika=args.tika, detect_headers=not args.no_headers,
                          include_metadata=not args.no_metadata, wrap_xml=args.wrap_xml)


def _ranges(numbers):
    """[1, 2, 3, 5] -> '1–3, 5'."""
    from .results import ranges
    return ranges(numbers)


def _add_execution_options(parser):
    group = parser.add_argument_group("large PDFs (never change the output)")
    group.add_argument("--workers", type=int, metavar="N",
                       help="Page-worker processes (default: RAM/CPU budget; Docling workers are capped by RAM at ~4 GB each; 1 = no workers)")
    group.add_argument("--window-pages", type=int, default=32, metavar="N",
                       help="Pages per window and checkpoint (default 32)")
    group.add_argument("--resume", dest="resume", action="store_true", default=True,
                       help="Continue from the last finished window of an interrupted run (default)")
    group.add_argument("--no-resume", dest="resume", action="store_false",
                       help="Ignore earlier checkpoints for this file and start over")
    group.add_argument("--no-checkpoint", action="store_true",
                       help="Keep page checkpoints only in a temporary folder (no resume after a crash)")


def page_store():
    """The CLI's private page-checkpoint folder (retention from settings)."""
    from .config import DATA_DIR, ensure_data_dir
    from .engine.store import PageCheckpointStore, default_retention_days
    ensure_data_dir()
    return PageCheckpointStore(DATA_DIR / "checkpoints" / "pages", retention_days=default_retention_days())


def _execution(args):
    from .api import IMAGE_EXTENSIONS
    from .engine import Execution
    if args.window_pages < 1 or (args.workers is not None and args.workers < 1):
        raise ValueError("--workers and --window-pages must be at least 1")
    store = None
    ext = Path(args.file).suffix.lower()
    if not args.no_checkpoint and (ext == ".pdf" or ext in IMAGE_EXTENSIONS):
        store = page_store()
    from .engine.slots import _docling_memory_workers, shared_slots
    # One machine-wide worker budget with MCP and the web app.
    # Docling workers never exceed the RAM-safe memory cap (~4 GB each).
    if args.workers:
        docling_budget = min(args.workers, _docling_memory_workers())
        slots = shared_slots(args.workers, docling_count=docling_budget)
    else:
        slots = shared_slots()
    return Execution(workers=args.workers, window_pages=args.window_pages, page_store=store,
                     resume=args.resume, slots=slots)


def _error(message, code=None):
    print(f"doc2md: error: {message}", file=sys.stderr)
    return EXIT_FAILED


def cmd_convert(args):
    import doc2md
    from .batch import MANIFEST, read_manifest
    from .export import ExportRecord
    from . import _safe_files as fs

    def progress(event):
        if event.phase == "estimate":
            if event.total >= 100 or args.verbose:
                print(f"doc2md: {event.message}", file=sys.stderr)
        elif args.verbose:
            print(f"[{event.current}/{event.total}] {event.message}", file=sys.stderr)
        elif event.message.startswith("Resumed:"):
            print(f"doc2md: {event.message}", file=sys.stderr)

    from .export import file_identity, require_replaceable

    target = expected = None
    if args.split_pages is not None and (args.split_pages < 1 or not args.output or args.format != "markdown"):
        return _error("--split-pages needs -o and Markdown output, and must be at least 1")
    if args.output:
        try:
            target = fs.stable_path(Path(args.output))
        except OSError as error:
            return _error(str(error))
        suffix = {"markdown": ".md", "html": ".html", "txt": ".txt", "docx": ".docx"}[args.format]
        if target.is_dir():
            target = target / (Path(args.file).stem + suffix)
        # --overwrite replaces only this file, as it is now. (A split export is a folder:
        # see publish_volumes.)
        if args.overwrite and not args.split_pages:
            try:
                require_replaceable(target)
            except FileExistsError as error:
                return _error(f"{target}: {error.strerror}")
        if target.name.casefold() == MANIFEST:
            return _error("Reserved export manifest name")
        expected = file_identity(target)
        record = ExportRecord(read_manifest(target.parent).get(target.name), commit_here=fs.WINDOWS)
    try:
        execution = _execution(args)
    except (OSError, ValueError) as error:
        return _error(str(error))
    try:
        result = doc2md.convert(args.file, _options(args), progress=progress, execution=execution)
    except doc2md.Doc2MdError as error:
        if args.json:
            print(json.dumps({"error": {"code": error.code, "message": str(error)}}))
        if execution.page_store is not None and error.code != "CANCELLED":
            print("Finished pages are checkpointed; run the same command again to resume.", file=sys.stderr)
        return _error(str(error))
    except KeyboardInterrupt:
        if execution.page_store is not None:
            print("Interrupted. Run the same command again to resume.", file=sys.stderr)
        return 130
    code = EXIT_FAILED
    try:
        code = _finish_convert(args, result, target, expected, record if target is not None else None)
        return code
    finally:
        if code in (EXIT_OK, EXIT_PARTIAL):
            result.release()   # published: the page checkpoints are no longer needed
        elif hasattr(result.body, "keep"):
            result.body.keep()  # not published: a rerun reuses every finished page


def _report_volumes(volumes):
    folder, planned = volumes["folder"], volumes["planned"]
    if volumes["replaced"]:
        print(f"Moved the previous set to {volumes['replaced']}; doc2md never deletes it. "
              "Delete it when you no longer need it.", file=sys.stderr)
    elif volumes["refused"]:
        print(f"Warning: kept {planned}: it is not an unmodified doc2md set ({volumes['refused']}).",
              file=sys.stderr)
    elif folder != planned:
        print(f"Kept {planned}; use --overwrite to replace an unmodified doc2md set.", file=sys.stderr)
    print(f"Wrote {len(volumes['volumes'])} volumes and {volumes['index'].name} to {folder}{os.sep}",
          file=sys.stderr)


def _finish_convert(args, result, target, expected, record):
    from .batch import MANIFEST, record_exports
    from .export import publish_output, publish_volumes
    for warning in result.warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    if result.outcome == "failed":
        # Pages failed and none converted: nothing is published, not even a .partial file.
        error = result.all_failed()
        if args.json:
            print(json.dumps({"error": {"code": error.code, "message": str(error), **error.details}}))
        print(result.accounting(), file=sys.stderr)
        return _error(str(error))

    written = volumes = None
    if target is not None and args.split_pages:
        try:
            from .batch import partial_path
            base = partial_path(target) if result.failed_pages else target
            # A partial set never replaces anything, even with --overwrite.
            volumes = publish_volumes(args.file, base, result.body, args.split_pages,
                                      overwrite=args.overwrite and not result.failed_pages)
            written = volumes["index"]
            for kept in volumes.get("recovered", ()):
                print(f"Warning: kept {kept} from an interrupted publish; review it", file=sys.stderr)
            try:
                record_exports(target.parent, volumes["digests"])
            except OSError:
                print(f"Warning: could not update {MANIFEST}", file=sys.stderr)
        except (OSError, ValueError) as error:
            return _error(str(error))
        _report_volumes(volumes)
    elif target is not None:
        try:
            if result.failed_pages:
                # A partial result is always published exclusively under a
                # .partial name; it never replaces anything, even with --overwrite.
                from .batch import partial_path
                written = publish_output(args.file, partial_path(target), result.body, args.format,
                                         unique=True)
                kept = f"Kept {target}; the" if os.path.lexists(target) else "The"
                print(f"{kept} partial result is in {written.name}", file=sys.stderr)
            else:
                written = publish_output(args.file, target, result.body, args.format,
                                         overwrite=args.overwrite, expected=expected, record=record)
                if record.backup:
                    print(f"Moved the previous {target.name} to {record.backup}; doc2md never deletes it.",
                          file=sys.stderr)
                try:
                    if not record.recorded:
                        record_exports(target.parent, {target.name: record.digest})
                except OSError:
                    print(f"Warning: could not update {MANIFEST}", file=sys.stderr)
        except FileExistsError:
            from .export import RECOVERY_HINT
            if args.overwrite:
                kept = f" The previous export is in {record.backup}." if record.backup else ""
                return _error(f"{target} changed during conversion or is not an unmodified doc2md export; "
                              f"kept it.{kept}{RECOVERY_HINT}")
            return _error(f"{target} exists. Use --overwrite only for unmodified doc2md exports.{RECOVERY_HINT}")
        except (OSError, ValueError) as error:
            return _error(str(error))
        print(f"Wrote {written}", file=sys.stderr)

    if args.json:
        data = result.to_dict(include_markdown=written is None)
        data["output"] = str(written) if written else None
        if volumes:
            data["volumes"] = [str(path) for path in volumes["volumes"]]
        replaced = volumes["replaced"] if volumes else (record.backup if record is not None else None)
        data["backup"] = str(replaced) if replaced else None
        print(json.dumps(data, ensure_ascii=False))
    elif written is None:
        if args.format != "markdown":
            return _error("--format other than markdown needs --output")
        last = ""
        for chunk in result.iter_markdown():
            sys.stdout.write(chunk)
            last = chunk or last
        if not last.endswith("\n"):
            sys.stdout.write("\n")
    if result.pages and (len(result.pages) >= 100 or result.failed_pages or result.skipped_pages):
        print(result.accounting(), file=sys.stderr)
    if result.failed_pages:
        print(f"Partial: pages {_ranges(result.failed_pages)} failed. Review the original.",
              file=sys.stderr)
        return EXIT_PARTIAL
    return EXIT_OK


def cmd_batch(args):
    from . import batch
    if args.output is None:
        print(f"Output folder: {Path(args.input_dir) / 'markdown'}", file=sys.stderr)
    return batch.run(args.input_dir, args.output, args.format, args.recursive, args.workers,
                     args.extensions, args.dry_run, overwrite=args.overwrite, options=_options(args),
                     as_json=args.json, error=args.parser.error)


def cmd_inspect(args):
    import doc2md
    try:
        report = doc2md.inspect(args.file)
    except doc2md.Doc2MdError as error:
        if args.json:
            print(json.dumps({"error": {"code": error.code, "message": str(error)}}))
        return _error(str(error))
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False))
        return EXIT_OK
    src = report.source
    print(f"{src.name}: {src.format.upper()}, {src.size_bytes:,} bytes"
          + ("" if report.supported else " (unsupported format)"))
    if report.encrypted:
        print("Encrypted: yes (password required)")
    if report.pages:
        print(f"Pages: {len(report.pages)}")
        triages = {}
        for page in report.pages:
            cls = page.triage or page.kind
            triages.setdefault(cls, []).append(page.number)
        for cls in ("digital_clean", "digital_complex", "scan_standard", "scan_hard", "blank",
                    "text", "scan", "faint"):
            if cls in triages:
                print(f"  {cls:<16} {_ranges(triages[cls])}")
        print(f"Text characters: {sum(p.chars for p in report.pages):,}")
        print(f"Estimate: {report.estimate()['summary']}")
    for key in ("title", "author", "creationDate"):
        if report.metadata.get(key):
            print(f"{key}: {report.metadata[key]}")
    for warning in report.warnings:
        print(f"Warning: {warning}", file=sys.stderr)
    return EXIT_OK


def cmd_models_status(args):
    from . import models
    status = models.models_status(args.dir, verify=args.verify)
    if args.json:
        print(json.dumps(status, ensure_ascii=False))
        return EXIT_OK if status["ready"] else EXIT_FAILED
    state = "ready" if status["ready"] else "missing"
    print(f"Docling models: {state} ({status['bytes'] / 1e6:.1f} / {status['expected_bytes'] / 1e6:.1f} MB)")
    print(f"Folder: {status['models_dir']}")
    print(f"Revision: {status['revision']}")
    for name, info in status["models"].items():
        mark = "ok" if info["ready"] else "missing"
        print(f"  {name:<12} {mark:<8} {info['repo_id']}@{info['revision'][:12]} ({info['license']})")
        for item in info["missing_files"]:
            print(f"    missing: {item}")
        for item in info["corrupt_files"]:
            print(f"    invalid: {item}")
    if not status["ready"]:
        print(f"Run '{models.DOWNLOAD_COMMAND}' (or '{models.OFFLINE_INSTALL_HINT}' offline).",
              file=sys.stderr)
        return EXIT_FAILED
    return EXIT_OK


def cmd_models_download(args):
    from . import models

    def progress(msg):
        print(msg, file=sys.stderr)

    try:
        result = models.download_models(args.dir, from_folder=args.from_folder, force=args.force,
                                        progress=progress)
    except Exception as error:
        if args.json:
            print(json.dumps({"error": str(error)}))
        return _error(str(error))
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"Models ready in {result['models_dir']} (revision {result['revision']}; "
              f"{len(result['installed'])} installed, {len(result['unchanged'])} verified).")
    return EXIT_OK


def cmd_checkpoints(args):
    store = page_store()
    keys = store.keys()
    if args.action == "list":
        print(f"{len(keys)} checkpoint{'s' if len(keys) != 1 else ''} in {store.root}")
        return EXIT_OK
    removed = store.purge()
    print(f"Deleted {removed} of {len(keys)} checkpoints (any in use were kept).", file=sys.stderr)
    return EXIT_OK


def cmd_lab_compare(args):
    from .lab import compare
    rows = compare.compare_tiers()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print(compare.format_comparison(rows))
    return EXIT_OK


def cmd_lab_bench(args):
    from .lab import bench
    pages = {"text": args.text_pages, "scanned": args.scanned_pages, "mixed": args.mixed_pages}
    extra = []
    if args.workers:
        extra += ["--workers", str(args.workers)]
    try:
        rows = bench.bench(Path(args.out).expanduser(), tuple(args.kind or bench.KINDS), pages, extra=extra,
                           dpi=args.dpi, reuse=args.reuse)
    except (OSError, ValueError) as error:
        return _error(str(error))
    if rows:
        print(f"Run folder: {rows[0]['folder']}", file=sys.stderr)
    print(json.dumps(rows) if args.json else bench.format_rows(rows))
    return EXIT_OK if all(row["exit_code"] in (0, 3) for row in rows) else EXIT_FAILED


def cmd_lab_fixtures(args):
    from .lab import snapshot, synthetic
    out = Path(args.out).expanduser()
    try:
        snapshot.ensure_outside_repository(out)
        paths = synthetic.write_fixtures(out)
    except (OSError, ValueError) as error:
        return _error(str(error))
    for name, path in paths.items():
        print(f"{name}: {path}")
    return EXIT_OK


def cmd_lab_snapshot(args):
    from .lab import snapshot

    def progress(index, total, fid):
        print(f"[{index}/{total}] {fid}", file=sys.stderr)
    try:
        out = snapshot.snapshot(args.samples, args.out, label=args.label, recursive=not args.no_recursive,
                                options=_options(args), progress=progress)
    except (OSError, ValueError) as error:
        return _error(str(error))
    summary = snapshot.summarise(snapshot.load(out))
    print(f"Snapshot written to {out}", file=sys.stderr)
    print(json.dumps(summary) if args.json else _format_summary(summary))
    return EXIT_OK


def _format_summary(summary):
    lines = [f"files {summary['files']}: {summary['ok']} ok, {summary['partial']} partial, "
             f"{summary['error']} error, {summary['crash']} crash",
             f"pages {summary['pages']}: {summary['failed_pages']} failed, {summary['blank_pages']} blank; "
             f"warnings {summary['warnings']}; expect.json failures {summary['expect_failures']}",
             f"mean recall {summary['recall']}, order {summary['order']}, dup {summary['dup']} "
             f"(vs each document's own text layer); {summary['elapsed_s']} s"]
    return "\n".join(lines)


def cmd_lab_score(args):
    from .lab import snapshot
    try:
        record = snapshot.load(args.snapshot)
        summary = snapshot.summarise(record)
        report = snapshot.compare(args.snapshot, args.against, args.tolerance) if args.against else None
    except ValueError as error:
        return _error(str(error))
    names = {fid: str(entry.get("name", fid)) for fid, entry in record["files"].items()}
    label = (lambda fid: names.get(fid, fid)) if args.show_names else (lambda fid: fid)
    failing = {fid: e for fid, e in record["files"].items() if e.get("expect_failures")}

    def problems(entry):
        """Assertion type and index only, unless --show-names asks for the text."""
        if args.show_names and isinstance(entry.get("expect_details"), list):
            return [str(d) for d in entry["expect_details"]]
        return [f"{f.get('type')}[{f.get('index')}]" if isinstance(f, dict) else "assertion"
                for f in entry["expect_failures"]]
    if args.json:
        print(json.dumps({"summary": summary, "compare": report,
                          "expect_failures": {label(k): problems(e) for k, e in failing.items()}}))
    else:
        print(_format_summary(summary))
        for fid, entry in failing.items():
            print(f"expect.json {label(fid)}: {'; '.join(problems(entry))}")
        if report:
            print(f"vs baseline: {len(report['same'])} same, {len(report['changed'])} changed, "
                  f"{len(report['new'])} new, {len(report['missing'])} missing, "
                  f"{len(report['regressions'])} regressed")
            for change in report["changed"]:
                print(f"  CHANGED {label(change['id'])} +{change['added']} -{change['removed']} lines")
            for item in report["regressions"]:
                print(f"  REGRESSION {label(item['id'])}: {'; '.join(item['problems'])}")
    regressed = bool(report and report["regressions"]) or bool(failing)
    return EXIT_FAILED if regressed else EXIT_OK


def cmd_app(args):
    from .launcher import run_app
    return run_app(port=args.port, browser=args.browser, no_open=args.no_open)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="doc2md", description="Convert documents to Markdown on this machine. Nothing is uploaded.")
    parser.add_argument("--version", action="version", version=f"doc2md {__version__}")
    parser.add_argument("-v", "--verbose", action="count", default=0, help="Log to stderr (-vv for debug)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("app", help="Start the local Doc-2-Markdown desktop/web app (127.0.0.1 only)")
    p.add_argument("--port", type=int, default=None, help="Loopback port to listen on (default: 5005 or next free)")
    p.add_argument("--browser", action="store_true", help="Open in the default web browser instead of a native window")
    p.add_argument("--no-open", action="store_true", help="Start the local server without opening a window")
    p.set_defaults(func=cmd_app)

    p = sub.add_parser("convert", help="Convert one document (Markdown to stdout unless -o)")
    p.add_argument("file")
    p.add_argument("-o", "--output", help="Output file or existing folder (never replaced unless --overwrite)")
    p.add_argument("-f", "--format", choices=["markdown", "html", "txt", "docx"], default="markdown")
    p.add_argument("--overwrite", action="store_true",
                   help="Replace only an unmodified doc2md export")
    p.add_argument("--json", action="store_true", help="Print the ConversionResult as JSON")
    p.add_argument("--split-pages", type=int, metavar="N",
                   help="Write volumes of N pages (name.vol01.md ...) and name.index.md into the folder "
                        "name.volumes/ (needs -o)")
    _add_conversion_options(p)
    _add_execution_options(p)
    p.set_defaults(func=cmd_convert)

    p = sub.add_parser("batch", help="Convert a folder into a separate output folder")
    from .batch import add_arguments
    add_arguments(p)
    p.add_argument("--overwrite", action="store_true", help="Replace only unmodified doc2md exports")
    p.add_argument("--json", action="store_true", help="Print a JSON summary on stdout")
    _add_conversion_options(p)
    p.set_defaults(func=cmd_batch, parser=p)

    p = sub.add_parser("checkpoints", help="List or delete page checkpoints of interrupted conversions")
    p.add_argument("action", choices=["list", "purge"])
    p.set_defaults(func=cmd_checkpoints)

    m = sub.add_parser("models", help="Download or inspect local Docling layout and table models")
    msub = m.add_subparsers(dest="models_command", required=True, metavar="MODELS_COMMAND")
    p = msub.add_parser("status", help="Show whether pinned Docling models are installed locally")
    p.add_argument("--verify", action="store_true", help="Verify SHA-256 checksums of every installed file")
    p.add_argument("--dir", help="Models directory (default: doc2md-owned user models folder)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_models_status)
    p = msub.add_parser("download", help="Download pinned Docling models (the only command that uses the network)")
    p.add_argument("--from", dest="from_folder", metavar="FOLDER",
                   help="Install strictly offline from a local folder of model files (zero network)")
    p.add_argument("--force", action="store_true", help="Re-download/re-install even if files already verify")
    p.add_argument("--dir", help="Target models directory (default: doc2md-owned user models folder)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_models_download)

    p = sub.add_parser("inspect", help="Describe a document: pages, text layer, scanned pages")
    p.add_argument("file")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_inspect)

    lab = sub.add_parser("lab", help="Golden-gate lab: synthetic fixtures and private-sample snapshots")
    labsub = lab.add_subparsers(dest="lab_command", required=True, metavar="LAB_COMMAND")
    p = labsub.add_parser("fixtures", help="Write the synthetic fixtures into a new folder")
    p.add_argument("out", help="New folder outside any git repository (must not exist)")
    p.set_defaults(func=cmd_lab_fixtures)
    p = labsub.add_parser("snapshot", help="Convert private samples into a snapshot kept outside any repo")
    p.add_argument("samples", help="Folder of local sample documents (never committed)")
    p.add_argument("--out", help="Snapshot folder (default: a new folder in the user lab directory)")
    p.add_argument("--label", help="Name prefix for the default snapshot folder (one plain name)")
    p.add_argument("--no-recursive", action="store_true", help="Do not scan subfolders")
    p.add_argument("--json", action="store_true")
    _add_conversion_options(p)
    p.set_defaults(func=cmd_lab_snapshot)
    p = labsub.add_parser("bench", help="Benchmark large synthetic PDFs (text, scanned, mixed) via the CLI")
    p.add_argument("out", help="Folder outside any git repository; each run writes only into a new "
                               "bench-<time>-<random> folder inside it")
    p.add_argument("--kind", action="append", choices=["text", "scanned", "mixed"],
                   help="Which documents (repeatable; default all three)")
    p.add_argument("--text-pages", type=int, default=3000)
    p.add_argument("--scanned-pages", type=int, default=300)
    p.add_argument("--mixed-pages", type=int, default=1000)
    p.add_argument("--dpi", type=int, default=200, help="Scan resolution of synthetic scanned pages")
    p.add_argument("--workers", type=int, help="Pass --workers to doc2md convert")
    p.add_argument("--reuse", action="store_true",
                   help="Read synthetic PDFs already in OUT (regular, single-link files; never changed)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_lab_bench)
    p = labsub.add_parser("score", help="Summarise a snapshot; with --against, gate on regressions")
    p.add_argument("snapshot")
    p.add_argument("--against", help="Baseline snapshot to compare with")
    p.add_argument("--tolerance", type=float, default=0.005, help="Allowed recall/order/dup change")
    p.add_argument("--show-names", action="store_true",
                   help="Print sample file names and asserted text (local screen only)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_lab_score)
    p = labsub.add_parser("compare", help="Compare Tier 1 (Docling) vs legacy (Tesseract + pdfplumber) on synthetic fixtures")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_lab_compare)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    level = logging.WARNING if args.verbose == 0 else logging.INFO if args.verbose == 1 else logging.DEBUG
    logging.basicConfig(level=level, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
