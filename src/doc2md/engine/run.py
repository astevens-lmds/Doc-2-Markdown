"""The page-window orchestrator: per-page triage, routing, windows, checkpoints, resume.

Phase 3b routes each page individually:

* Tier 0 (``pymupdf4llm``): ``digital_clean`` pages (byte-identical to main).
* Tier 1 (``docling``): ``digital_complex``, ``scan_standard``, and ``scan_hard``
  (with a clean Phase 3c hook for Granite Docling on ``scan_hard``).
* Fallback (``pymupdf``): if Docling or its models are missing or fail on a page,
  that page falls back to local Tesseract with a typed warning and ``retry=True``.

Consecutive pages sharing a ``(tier, engine)`` are grouped into windows. Every
window checkpoint includes ``(tier, route, engine, model_revision)`` in its
window checkpoint key, so a route or model revision change always reconverts.
"""
from __future__ import annotations

import os
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

from .. import _safe_files as fs, models
from ..progress import ProgressEvent
from .assemble import PageSet, collapse_ranges, format_missing_models_warning
from .model import WindowContext
from .route import DOCLING, FAST, PER_PAGE, Router, plan_windows
from .slots import SlotPool, clip_docling_workers, default_workers, shared_slots
from .store import (
    PageCheckpointStore,
    StaleCheckpoint,
    TemporaryPageStore,
    checkpoint_key,
    window_checkpoint_key,
)
from .triage import (
    BLANK,
    DIGITAL_CLEAN,
    DIGITAL_COMPLEX,
    SCAN_HARD,
    SCAN_STANDARD,
    detect_mixed_orientations,
)

# Seconds per page in one process on a 10-core Apple Silicon Mac.
RATES = {
    "text": 0.077,
    DIGITAL_CLEAN: 0.077,
    DIGITAL_COMPLEX: 0.90,
    "scan": 0.85,
    SCAN_STANDARD: 0.60,
    "faint": 1.10,
    SCAN_HARD: 1.10,
    "blank": 0.005,
    BLANK: 0.005,
}
SCALING = 0.62
STARTUP_S = 3.0
DOCLING_LOAD_S = 17.0
# Extra Docling table recognition time per ruled scan (300-page lab vs plain scans).
SCAN_TABLE_EXTRA_S = 0.85


@dataclass
class Execution:
    """How to run a conversion. Never changes the output.

    ``workers``       explicit page-worker processes (None: default for active
                      engines; 1: everything in this process).
    ``max_workers``   upper cap on workers (MCP and web pass this so the Docling
                      memory budget still applies).
    ``window_pages``  pages per window (checkpoint granularity).
    ``page_store``    caller-owned :class:`PageCheckpointStore`; without one,
                      pages spool to a private temporary folder that is
                      removed with the result.
    ``resume``        reuse matching checkpoints (False: start over).
    ``slots``         a :class:`SlotPool` shared with other conversions.
    ``quiet_workers`` discard worker stderr too (MCP).
    """

    workers: Optional[int] = None
    max_workers: Optional[int] = None
    window_pages: int = 32
    page_store: Optional[PageCheckpointStore] = None
    resume: bool = True
    slots: Optional[SlotPool] = None
    quiet_workers: bool = False
    reserve: int = 2
    min_parallel_windows: int = 3

    def worker_count(self, tasks: int, *, docling: bool = False) -> int:
        if tasks < self.min_parallel_windows:
            return 1   # spawning workers costs more than it saves on short documents
        if self.workers:
            count = clip_docling_workers(self.workers, source="--workers") if docling else int(self.workers)
        else:
            count = default_workers(self.reserve, docling=docling)
        if self.max_workers is not None:
            count = min(int(count), max(1, int(self.max_workers)))
        if docling and self.slots is not None and self.slots.docling_folder is not None:
            count = min(int(count), self.slots.docling_count)
        return max(1, min(int(count), tasks))


def eligible(options) -> bool:
    """Formats and options the page-window engine handles (PDF without AI or Tika)."""
    return not (options.ai or options.use_tika)


def fingerprint(options) -> dict:
    """Options that change page results (assembly-only options are excluded)."""
    return {"force_ocr": options.force_ocr, "tables": options.tables,
            "ocr_engine": getattr(options, "ocr_engine", "auto"),
            "fast_path": options.fast_path,
            "keep_pleading_numbers": options.keep_pleading_numbers,
            "strip_repeated_headers_footers": options.strip_repeated_headers_footers,
            "bates_prefix": options.bates_prefix,
            "detect_headers": options.detect_headers,
            "page_range": list(options.page_range) if options.page_range else None}


def estimate_seconds(kinds, workers: int = 1, *, docling=None, isolated=False, scan_tables=0) -> float:
    kinds = list(kinds)
    if docling is None:
        docling = any(k in (DIGITAL_COMPLEX, SCAN_STANDARD, SCAN_HARD, "scan", "faint") for k in kinds)
    total = sum(RATES.get(kind, RATES["text"]) for kind in kinds)
    workers = max(1, workers)
    # Models load concurrently in each worker. Startup sits on the critical
    # path once, and is never divided by throughput or charged per window.
    startup = STARTUP_S if workers > 1 else 0.0
    if docling:
        startup = DOCLING_LOAD_S if isolated or workers > 1 else 5.0
        total += scan_tables * SCAN_TABLE_EXTRA_S
    return total / workers ** SCALING + startup


def describe_estimate(kinds, workers: int, *, docling=None, isolated=False, scan_tables=0) -> str:
    counts = {}
    for kind in kinds:
        counts[kind] = counts.get(kind, 0) + 1
    text = counts.get("text", 0) + counts.get(DIGITAL_CLEAN, 0)
    complex_digital = counts.get(DIGITAL_COMPLEX, 0)
    scanned = (counts.get("scan", 0) + counts.get("faint", 0)
               + counts.get(SCAN_STANDARD, 0) + counts.get(SCAN_HARD, 0))
    blank = counts.get(BLANK, 0)
    seconds = estimate_seconds(kinds, workers, docling=docling, isolated=isolated, scan_tables=scan_tables)
    when = f"{seconds / 60:.0f} min" if seconds >= 90 else f"{max(1, round(seconds))} s"
    parts = [f"{text:,} text"]
    if complex_digital:
        parts.append(f"{complex_digital:,} complex")
    parts.append(f"{scanned:,} scanned")
    parts.append(f"{blank:,} blank")
    return (f"{len(kinds):,} pages: {', '.join(parts)}; about {when} with {workers} worker"
            f"{'s' if workers != 1 else ''}")


# --- worker side -----------------------------------------------------------------------------

_worker_state = {}


class _Stop(Exception):
    pass


def _single_thread_onnx():
    """One ONNX Runtime thread per page worker."""
    from .._hardening import local_onnx
    ort = local_onnx()
    if ort is None:
        return
    original = ort.InferenceSession
    if getattr(original, "_doc2md_single_thread", False):
        return

    class Session(original):
        _doc2md_single_thread = True

        def __init__(self, path_or_bytes, sess_options=None, *args, **kwargs):
            options = sess_options if sess_options is not None else ort.SessionOptions()
            if not options.intra_op_num_threads:
                options.intra_op_num_threads = 1
            if not options.inter_op_num_threads:
                options.inter_op_num_threads = 1
            super().__init__(path_or_bytes, options, *args, **kwargs)

    ort.InferenceSession = Session


def _init_worker(cancel_event, progress_queue, quiet, slot_folder, slot_count, scratch=None):
    from .._hardening import harden_worker
    harden_worker(quiet=quiet)
    if scratch:
        import tempfile
        real_scratch = os.path.realpath(scratch)
        os.environ["TMPDIR"] = tempfile.tempdir = real_scratch
        if fs.WINDOWS:
            os.environ["TEMP"] = os.environ["TMP"] = real_scratch
        os.environ["TORCHINDUCTOR_CACHE_DIR"] = os.path.join(real_scratch, "torchinductor")
    _single_thread_onnx()
    _worker_state.update(cancel=cancel_event, queue=progress_queue,
                         slots=SlotPool(slot_folder, slot_count) if slot_folder else None)


def _task(kind, engine, ctx, pages):
    """Run in a page worker: one window (or one triage batch)."""
    state = _worker_state
    cancel, queue, slots = state["cancel"], state["queue"], state["slots"]

    def check_cancel():
        if cancel.is_set():
            raise _Stop()

    slot = slots.acquire(cancel.is_set) if slots else None
    if slots and slot is None:
        raise _Stop()
    try:
        def page_done(number):
            queue.put(number)
        if kind == "classify":
            from .pdf_engines import classify_triage
            return classify_triage(ctx.path, pages, check_cancel, page_done)
        if kind == "preflight":
            from .pdf_engines import preflight_ocr
            return preflight_ocr(ctx.path, pages, check_cancel)
        if kind == "header_sizes":
            from .pdf_engines import collect_header_sizes
            return collect_header_sizes(ctx.path, pages, check_cancel)
        from .pdf_engines import run_window
        return run_window(engine, ctx, pages, check_cancel, page_done)
    finally:
        SlotPool.release(slot)


# --- parent side -----------------------------------------------------------------------------

class _Runner:
    """Runs tasks in this process or in a pool of hardened spawned workers."""

    def __init__(self, execution: Execution, cancel, tasks: int, store=None, *, docling: bool = False):
        self.execution, self.cancel, self.store = execution, cancel, store
        self.docling = bool(docling)
        self.workers = execution.worker_count(tasks, docling=self.docling)
        self.pool = None
        self.scratch = None
        self.held = []   # slots this runner's pool holds

    def cancelled(self):
        return self.cancel is not None and self.cancel.cancelled

    def _raise_if_cancelled(self):
        if self.cancelled():
            from ..errors import Cancelled
            raise Cancelled("Conversion cancelled")

    def _effective_slots(self):
        """Always enforce the machine-wide Docling slot pool whenever Docling runs."""
        if self.execution.slots is not None:
            return self.execution.slots
        return shared_slots() if self.docling else None

    def _start_pool(self):
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor
        context = multiprocessing.get_context("spawn")
        self.cancel_event, self.queue = context.Event(), context.Queue()
        slots = self._effective_slots()
        if slots is not None and not self.held:
            self.held = slots.reserve(self.workers, self.cancelled, docling=self.docling)
            if not self.held:
                self._raise_if_cancelled()
            self.workers = len(self.held)
        if self.store is not None and self.scratch is None:
            self.scratch = self.store.scratch()
        self.pool = ProcessPoolExecutor(
            max_workers=self.workers, mp_context=context, initializer=_init_worker,
            initargs=(self.cancel_event, self.queue, self.execution.quiet_workers, None, 0,
                      str(self.scratch[0]) if self.scratch else None))

    def run(self, kind, jobs, on_result, on_page):
        needs_docling_window = (
            kind == "window"
            and any(engine == DOCLING and getattr(ctx, "allow_docling", True) for engine, ctx, _ in jobs)
        )
        if needs_docling_window and not self.docling:
            if self.pool is not None:
                self.close()
            self.docling = True
            self.workers = self.execution.worker_count(len(jobs), docling=True)
        isolate_docling = (
            needs_docling_window
            and self.execution.min_parallel_windows <= 1
        )
        if self.pool is None and not isolate_docling and (self.workers <= 1 or len(jobs) <= 1):
            return self._run_here(kind, jobs, on_result, on_page)
        return self._run_pool(kind, jobs, on_result, on_page)

    def _run_here(self, kind, jobs, on_result, on_page):
        from .._hardening import before_onnx_import
        before_onnx_import()
        from .pdf_engines import classify_triage, preflight_ocr, run_window
        slots = self._effective_slots() if not self.held else None
        for job in jobs:
            self._raise_if_cancelled()
            engine, ctx, pages = job
            use_docling_slot = bool(
                kind == "window" and engine == DOCLING and getattr(ctx, "allow_docling", True)
            )
            slot = slots.acquire(self.cancelled, docling=use_docling_slot) if slots else None
            if slots and slot is None:
                self._raise_if_cancelled()
            try:
                if kind == "classify":
                    output = classify_triage(ctx.path, pages, self._raise_if_cancelled, on_page)
                elif kind == "preflight":
                    output = preflight_ocr(ctx.path, pages, self._raise_if_cancelled)
                elif kind == "header_sizes":
                    from .pdf_engines import collect_header_sizes
                    output = collect_header_sizes(ctx.path, pages, self._raise_if_cancelled)
                else:
                    output = run_window(engine, ctx, pages, self._raise_if_cancelled, on_page)
            finally:
                SlotPool.release(slot)
            if on_result(job, output) is False:
                return False
        return True

    def _drain(self, on_page):
        import queue as queue_module
        while True:
            try:
                number = self.queue.get_nowait()
            except (queue_module.Empty, OSError, ValueError):
                return
            on_page(number)

    def _run_pool(self, kind, jobs, on_result, on_page):
        from concurrent.futures import FIRST_COMPLETED, wait
        from concurrent.futures.process import BrokenProcessPool
        from ..errors import ConversionFailed
        if self.pool is None:
            self._start_pool()
        pending, inflight, ready, order = deque(enumerate(jobs)), {}, {}, 0
        limit = self.workers * 2
        try:
            while pending or inflight:
                while pending and len(inflight) + len(ready) < limit:
                    index, (engine, ctx, pages) = pending.popleft()
                    inflight[self.pool.submit(_task, kind, engine, ctx, pages)] = index
                done, _ = wait(list(inflight), timeout=0.1, return_when=FIRST_COMPLETED)
                self._drain(on_page)
                if self.cancelled():
                    self._stop()
                    self._raise_if_cancelled()
                for future in done:
                    index = inflight.pop(future)
                    try:
                        ready[index] = future.result()
                    except BrokenProcessPool as error:
                        raise ConversionFailed("A page worker stopped unexpectedly. Resume to continue.") from error
                    except _Stop:
                        self._raise_if_cancelled()
                        raise ConversionFailed("Page worker stopped")
                while order in ready:
                    if on_result(jobs[order], ready.pop(order)) is False:
                        for future in inflight:
                            future.cancel()
                        return False
                    order += 1
            self._drain(on_page)
            return True
        except BaseException:
            self._stop()
            raise

    def _stop(self):
        if self.pool is None:
            return
        self.cancel_event.set()
        processes = list(getattr(self.pool, "_processes", {}).values())
        self.pool.shutdown(wait=False, cancel_futures=True)
        deadline = time.monotonic() + 0.5
        for process in processes:
            process.join(max(0.0, deadline - time.monotonic()))
            if process.is_alive():
                process.terminate()
        for process in processes:
            process.join(2)
            if process.is_alive():
                process.kill()
        self.pool = None

    def close(self):
        try:
            if self.pool is not None:
                self.pool.shutdown(wait=True)
                self.pool = None
        finally:
            for slot in self.held:
                SlotPool.release(slot)
            self.held = []
            if self.scratch is not None:
                scratch, self.scratch = self.scratch, None
                self.store.remove_scratch(*scratch)


def _open_document(path, shown_name):
    """Open the private copy: page count and metadata, with v3.0's errors."""
    from ..readers import DocumentConverter
    from ..readers.pdf import _library_output_to_log
    fitz = DocumentConverter().fitz
    try:
        with _library_output_to_log():
            doc = fitz.open(path)
    except Exception as error:
        message = str(error)
        if "encrypted" in message.lower() or "password" in message.lower():
            raise PermissionError(f"PDF is password-protected: {path}. "
                                  "Please provide an unprotected version of the file.") from error
        raise ValueError(f"Unable to open PDF (file may be corrupt): {path}. Error: {error}") from error
    with doc:
        if doc.is_encrypted:
            raise PermissionError(f"PDF is password-protected and cannot be opened: {path}. "
                                  "Please provide an unprotected version of the file.")
        count = len(doc)
        if count == 0:
            raise ValueError(f"PDF has no pages: {path}")
        meta = doc.metadata or {}
        metadata = {"title": meta.get("title", ""), "author": meta.get("author", ""),
                    "creation_date": meta.get("creationDate", ""), "page_count": count}
    return count, metadata


def _sha256_file(path) -> str:
    import hashlib
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def convert_pdf_pages(path, source_name: str, options, execution: Optional[Execution] = None,
                      progress=None, cancel=None, source_sha256: str = "") -> PageSet:
    """Convert the PDF at ``path`` (a private copy) into a :class:`PageSet`."""
    return _convert_document_pages(
        path, source_name, options, execution, progress, cancel, source_sha256, source_kind="pdf",
    )


def convert_image_pages_windowed(path, source_name: str, options, execution: Optional[Execution] = None,
                                 progress=None, cancel=None, source_sha256: str = "") -> PageSet:
    """Convert a TIFF/JPG/PNG at ``path`` through the page-window engine (workers, slots, checkpoints, resume)."""
    return _convert_document_pages(
        path, source_name, options, execution, progress, cancel, source_sha256, source_kind="image",
    )


def _convert_document_pages(path, source_name: str, options, execution: Optional[Execution],
                            progress, cancel, source_sha256: str, *, source_kind: str) -> PageSet:
    from ..errors import InvalidOptions
    execution = execution or Execution()
    path = str(path)
    digest = _sha256_file(path)
    if source_sha256 and source_sha256 != digest:
        raise InvalidOptions("The source digest does not match the document")
    if source_kind == "image":
        from .image_engine import image_frame_count
        page_count = image_frame_count(path)
        metadata = {"title": "", "author": "", "creation_date": "", "page_count": page_count}
    else:
        page_count, metadata = _open_document(path, source_name)
    if options.page_range:
        start, end = options.page_range
        if not 1 <= start <= end <= page_count:
            raise InvalidOptions("Page range is outside the document")
        selected = list(range(start, end + 1))
        metadata["page_count"] = len(selected)
    else:
        selected = list(range(1, page_count + 1))
    window = max(1, int(execution.window_pages))
    store = execution.page_store
    temporary = store is None
    if temporary:
        store = TemporaryPageStore()
    key = checkpoint_key(digest, fingerprint(options))
    run = None
    for _ in range(5):
        run = store.open(key)
        try:
            run.lock(wait=False)
            break
        except StaleCheckpoint:
            run.close()
            run = None
        except OSError:
            run.close()
            run = None
            break
    if run is None:
        store, temporary = TemporaryPageStore(), True
        run = store.open(key)
        run.lock(wait=False)
    try:
        return _convert(run, path, source_name, options, execution, progress, cancel,
                        page_count, metadata, selected, window, digest, source_kind=source_kind)
    except BaseException:
        if temporary:
            run.discard()
            store.remove()
        else:
            run.close()
        raise


def _emit(progress, current, total, message, phase):
    if progress is not None:
        progress(ProgressEvent(int(current), int(total), message, phase))


def _preflight_kind(result) -> str:
    """A faint page whose OCR found nothing (and did not fail) is blank; otherwise a scan."""
    return "blank" if tuple(result) == ("", None) else "scan"


def _doc_method(engines: dict, statuses: dict) -> str:
    """Document-level method summary derived from the actual non-blank page engines."""
    used = []
    for n in sorted(engines):
        if statuses.get(n) == "blank":
            continue
        eng = engines[n]
        if eng and eng not in used:
            used.append(eng)
    if not used:
        # All blank or empty: preserve pymupdf4llm when fast path handled it
        all_engs = list(dict.fromkeys(engines.values()))
        return all_engs[0] if all_engs else "pymupdf"
    return "+".join(used)


def _convert(run, path, source_name, options, execution, progress, cancel, page_count, metadata,
             selected, window, digest, *, source_kind: str = "pdf"):
    from .._deps import HAS_PYMUPDF4LLM
    from ..errors import ConversionFailed
    from .pdf_engines import classify_triage
    from .trust import validated_bates

    total = len(selected)
    recorded = (run.read_json("manifest.json") or {}).get("source_sha256")
    if not execution.resume or recorded != digest:
        run.remove_windows()
        run.write_json("manifest.json", {"source_sha256": digest})
    manifest = run.read_json("manifest.json") or {}

    def check_cancel():
        if cancel is not None and cancel.cancelled:
            from ..errors import Cancelled
            raise Cancelled("Conversion cancelled")

    # 1. Per-page triage (saved in manifest so resume never repeats it).
    #    Clean digital triage does zero rendering (~0.2 ms/page), and image triage
    #    seeks one frame at a time without decoding the whole TIFF into memory.
    kinds = manifest.get("kinds") if manifest.get("page_count") == page_count else None
    triages = manifest.get("triages") if manifest.get("page_count") == page_count else None
    mixed_list = manifest.get("mixed_orientations") if manifest.get("page_count") == page_count else None
    if not (isinstance(kinds, dict) and isinstance(triages, dict)
            and set(map(str, selected)) <= set(kinds)
            and set(map(str, selected)) <= set(triages)):
        done = [0]
        _emit(progress, 0, total, "Checking pages...", "classify")

        def classified(number):
            done[0] += 1
            if done[0] == total or done[0] % 25 == 0:
                _emit(progress, done[0], total, "Checking pages...", "classify")

        if source_kind == "image":
            from .image_engine import classify_image_triage
            found = classify_image_triage(path, selected, check_cancel, classified)
        else:
            found = classify_triage(path, selected, check_cancel, classified)
        kinds = {str(n): item[0] for n, item in found.items()}
        triages = {str(n): item[1] for n, item in found.items()}
        dims = {n: item[2] for n, item in found.items()}
        mixed_set = detect_mixed_orientations(dims)
        mixed_list = sorted(mixed_set)
        manifest = {
            "source_sha256": digest,
            "page_count": page_count,
            "kinds": kinds,
            "triages": triages,
            "mixed_orientations": mixed_list,
            "untrusted": [n for n, item in found.items() if len(item) > 3 and "broken_font" in item[3]],
            "scan_tables": [n for n, item in found.items() if len(item) > 3
                            and item[0] in ("scan", "faint") and "table_grid" in item[3]],
        }
        run.write_json("manifest.json", manifest)

    page_kinds = {n: kinds[str(n)] for n in selected}
    page_triages = {n: triages[str(n)] for n in selected}
    mixed_orientations = set(mixed_list or ())

    # 2. Blank-back preflight OCR for faint pages (PDF only, when automatic routing active).
    router = Router(options, HAS_PYMUPDF4LLM if source_kind == "pdf" else False)
    preflight = {int(k): tuple(v) for k, v in (manifest.get("preflight") or {}).items()}
    planned_windows_est = max(1, len(range(0, total, window)))

    # Decide if Docling will actually run (models ready + any page routed to Docling).
    prelim_routes = router.route_pages(page_triages)
    resolved_models_dir = str(models.models_dir())
    docling_models_ready = models.models_ready(resolved_models_dir)
    uses_docling = any(eng == DOCLING for _, eng in prelim_routes.values()) and docling_models_ready

    runner = _Runner(execution, cancel, planned_windows_est, run.store, docling=uses_docling)
    try:
        if source_kind == "pdf" and router.wants_preflight(page_kinds.values()):
            redo = [n for n, kind in page_kinds.items() if kind == "faint"
                    and (not manifest.get("preflight_done") or n not in preflight or preflight[n][1])]
            if redo:
                found_pf = {}
                pf_jobs = [(None, WindowContext(path=path), redo[i:i + window])
                           for i in range(0, len(redo), window)]
                runner.run("preflight", pf_jobs, lambda job, out: found_pf.update(out), lambda number: None)
                preflight.update({n: tuple(found_pf[n]) for n in redo})
                manifest.update(preflight={str(k): list(v) for k, v in preflight.items()}, preflight_done=True)
                run.write_json("manifest.json", manifest)
        for number, result in preflight.items():
            if page_kinds.get(number) == "faint":
                pk = _preflight_kind(result)
                page_kinds[number] = pk
                if pk == "blank":
                    page_triages[number] = BLANK
                else:
                    page_triages[number] = SCAN_HARD

        # 3. Per-page routing & window planning (consecutive pages with same tier+engine).
        page_routes = router.route_pages(page_triages)
        plan = plan_windows(selected, page_routes, window)

        # Adjust worker count and slot mode to exact window count. If a preflight pool
        # started without Docling slots and the final plan uses Docling, close it so
        # Docling windows run in a Docling-budgeted isolated pool.
        uses_docling = any(eng == DOCLING for _, _, _, eng in plan) and docling_models_ready
        if runner.pool is not None and uses_docling and not runner.docling:
            runner.close()
        if runner.pool is None:
            runner.docling = uses_docling
            runner.workers = execution.worker_count(len(plan), docling=uses_docling)

        workers = runner.workers
        estimated = [SCAN_STANDARD if options.force_ocr and t in (DIGITAL_COMPLEX, DIGITAL_CLEAN) else t
                     for t in page_triages.values()]
        estimate = describe_estimate(estimated, workers, docling=uses_docling,
                                     scan_tables=sum(page_triages[n] != BLANK for n in manifest.get("scan_tables", ())),
                                     isolated=execution.min_parallel_windows <= 1)
        _emit(progress, 0, total, estimate, "estimate")

        # 3b. Collect heading font sizes from text-layer pages routed away from Tier 0
        #     (e.g. digital_complex table pages routed to Docling) so clean digital pages
        #     keep the exact same document-wide heading ranking as main.
        has_fast = source_kind == "pdf" and any(eng == FAST for _, _, _, eng in plan)
        extra_header_pages = (
            [n for n in selected if page_kinds.get(n) == "text" and page_routes[n][1] != FAST]
            if has_fast else []
        )
        extra_header_sizes: set[int] = set()
        if extra_header_pages:
            if (manifest.get("extra_header_pages") == extra_header_pages
                    and isinstance(manifest.get("extra_header_sizes"), list)):
                extra_header_sizes = {int(s) for s in manifest["extra_header_sizes"]}
            else:
                hs_found: set[int] = set()
                hs_jobs = [(None, WindowContext(path=path), extra_header_pages[i:i + window])
                           for i in range(0, len(extra_header_pages), window)]
                runner.run("header_sizes", hs_jobs, lambda job, out: hs_found.update(out), lambda number: None)
                extra_header_sizes = hs_found
                manifest.update(
                    extra_header_pages=extra_header_pages,
                    extra_header_sizes=sorted(extra_header_sizes),
                )
                run.write_json("manifest.json", manifest)

        # 4. Run windows with per-window checkpoint keys (tier, route, engine, model_revision).
        active_rev = models.active_model_revision(resolved_models_dir)
        ctx = WindowContext(
            path=path,
            source_kind=source_kind,
            force_ocr=options.force_ocr,
            keep_pleading_numbers=options.keep_pleading_numbers,
            strip_repeated_headers_footers=options.strip_repeated_headers_footers,
            bates_prefix=options.bates_prefix,
            tables=options.tables,
            detect_headers=options.detect_headers,
            ocr_engine=getattr(options, "ocr_engine", "auto"),
            models_dir=resolved_models_dir,
            allow_docling=bool(docling_models_ready and runner.docling),
            mixed_orientations=mixed_orientations,
            untrusted=set(manifest.get("untrusted", ())),
        )
        (
            statuses, actual_triages, actual_engines, fallbacks, header_sizes,
            page_warnings, window_warnings, final_windows, audits, missing_model_pages,
            removed_margins,
        ) = (
            _run_plan(run, runner, plan, ctx, page_kinds, page_triages, preflight, active_rev,
                      progress, total, docling_models_ready, extra_header_sizes=extra_header_sizes)
        )
    finally:
        runner.close()

    # 5. Zero silent drops: every page of the document has exactly one status.
    for number in range(1, page_count + 1):
        if number not in statuses:
            if number in page_kinds:
                raise ConversionFailed(f"Page {number} has no result. Convert again.")
            statuses[number] = "skipped"
    dedup_window_warnings = list(dict.fromkeys(window_warnings))
    warnings = list(dedup_window_warnings)
    for number in selected:
        warnings.extend(page_warnings.get(number, ()))
    method = _doc_method(actual_engines, statuses)
    stamp_candidates = {
        n: list(audit.get("_stamps") or ())
        for n, audit in audits.items()
        if audit.get("_stamps")
    }
    bates = validated_bates(audits, len(selected))
    # Review, summaries and volume indexes must all use the same validated series.
    for number, label in bates.items():
        audits[number]["bates"] = [label]
    return PageSet(
        run=run,
        page_count=page_count,
        windows=final_windows,
        statuses=statuses,
        bates=bates,
        header_sizes=header_sizes,
        method=method,
        source_name=source_name,
        metadata=metadata if options.include_metadata else None,
        wrap_xml=options.wrap_xml,
        warnings=warnings,
        page_warnings={int(n): list(w) for n, w in page_warnings.items() if w},
        window_warnings=dedup_window_warnings,
        missing_model_pages=missing_model_pages,
        triages=actual_triages,
        engines=actual_engines,
        fallbacks=fallbacks, audits=audits,
        removed_margins={n: sorted(keys) for n, keys in removed_margins.items() if keys},
        stamp_candidates=stamp_candidates,
    )


def _run_plan(run, runner, plan, ctx, page_kinds, page_triages, preflight, active_rev,
              progress, total, docling_models_ready, *, extra_header_sizes=()):
    """Execute a mixed-route window plan with per-window checkpoint validation and fallback."""
    saved = run.windows()
    statuses, actual_triages, actual_engines, fallbacks = {}, {}, {}, {}
    header_sizes, page_warnings, window_warnings = set(extra_header_sizes), {}, []
    audits = {}
    missing_model_pages = []
    done = [0]

    def absorb(pages_out, warnings_out, fallback_reason=""):
        for page in pages_out:
            audits[page.number] = page.audit
            statuses[page.number] = page.status
            actual_triages[page.number] = page.triage or page_triages.get(page.number, "")
            actual_engines[page.number] = page.engine
            if page.fallback:
                fallbacks[page.number] = True
            header_sizes.update(size for _, size in page.headers)
            if page.warnings:
                page_warnings[page.number] = list(page.warnings)
            elif page.number in page_warnings:
                del page_warnings[page.number]
        window_warnings.extend(warnings_out)
        if fallback_reason == "models_missing":
            for page in pages_out:
                if page.fallback:
                    missing_model_pages.append(page.number)

    todo = []
    for first, last, tier, route_engine in plan:
        expected_rev = active_rev if route_engine == DOCLING else ""
        expected_wkey = window_checkpoint_key(tier, route_engine, route_engine, expected_rev)
        loaded = run.load_window(run.window_name(first, last)) if saved.get((first, last)) == expected_wkey else None
        if loaded is not None and any(
            page.status == "failed" or page.retry or page.fallback for page in loaded[3]
        ):
            # Retry failed, OCR-errored, or Docling-fallen-back windows (e.g. after `doc2md models download`).
            loaded = None
        if loaded is not None:
            if route_engine == FAST and not all(p.kind == "blank" or p.nonempty for p in loaded[3]):
                loaded = None
        if loaded is not None:
            absorb(loaded[3], loaded[4])
            done[0] += last - first + 1
            continue
        todo.append((first, last, tier, route_engine))

    if done[0]:
        _emit(progress, done[0], total, f"Resumed: {done[0]:,} pages from checkpoints", "extract")

    def page_finished(number):
        done[0] += 1
        _emit(progress, done[0], total, "Converting pages...", "extract")

    # Separate fallback retries for any FAST window that fails fast_path_ok or leaves non-blank empty.
    retry_windows = []

    def finished(job, output):
        engine, ctx_window, pages = job
        first, last = pages[0], pages[-1]
        tier, route_engine = job_meta[(first, last)]
        if engine == FAST and (
            not output.fast_path_ok
            or not all(p.kind == "blank" or p.nonempty for p in output.pages)
        ):
            # Re-run this window via fallback engine (Docling if ready, else PerPage).
            retry_windows.append((first, last, tier, route_engine))
            return True
        actual_engine = engine
        actual_tier = tier
        actual_rev = active_rev if engine == DOCLING else ""
        if output.fallback_pages:
            actual_tier = "tier1_fallback"
            actual_engine = "pymupdf" if all(p.engine == "pymupdf" for p in output.pages if p.status != "blank") else engine
            if output.fallback_reason == "models_missing":
                actual_rev = ""
        absorb(output.pages, output.warnings, output.fallback_reason)
        run.save_window(first, last, output.pages, output.warnings, actual_engine,
                        tier=actual_tier, route=route_engine, model_revision=actual_rev)
        if engine == FAST:
            for number in pages:
                page_finished(number)
        return True

    def make_jobs(window_specs):
        jobs = []
        meta = {}
        for first, last, tier, route_engine in window_specs:
            pages = list(range(first, last + 1))
            window_ctx = WindowContext(
                path=ctx.path,
                source_kind=ctx.source_kind,
                force_ocr=ctx.force_ocr,
                keep_pleading_numbers=ctx.keep_pleading_numbers,
                strip_repeated_headers_footers=ctx.strip_repeated_headers_footers,
                bates_prefix=ctx.bates_prefix,
                tables=ctx.tables,
                detect_headers=ctx.detect_headers,
                ocr_engine=ctx.ocr_engine,
                models_dir=ctx.models_dir,
                allow_docling=ctx.allow_docling,
                kinds={n: page_kinds[n] for n in pages},
                triages={n: page_triages[n] for n in pages},
                mixed_orientations=ctx.mixed_orientations,
                untrusted=ctx.untrusted.intersection(pages),
                preflight={n: preflight[n] for n in pages if n in preflight},
            )
            jobs.append((route_engine, window_ctx, pages))
            meta[(first, last)] = (tier, route_engine)
        return jobs, meta

    jobs, job_meta = make_jobs(todo)
    if jobs:
        runner.run("window", jobs, finished, page_finished)

    # Handle any Tier 0 fast-path windows that couldn't handle their pages:
    # digital pages fall back to the per-page text layer (pymupdf), never full OCR.
    if retry_windows:
        fb_specs = [(first, last, "legacy", PER_PAGE) for first, last, _, _ in retry_windows]
        retry_windows.clear()
        jobs, job_meta = make_jobs(fb_specs)
        runner.run("window", jobs, finished, page_finished)

    missing_model_pages = sorted(set(missing_model_pages))
    if missing_model_pages:
        mm_warning = format_missing_models_warning(missing_model_pages)
        if mm_warning:
            window_warnings.insert(0, mm_warning)

    final_windows = [(first, last) for first, last, _, _ in plan]
    keep = {run.window_name(first, last) for first, last in final_windows}
    for name in list(run.names()):
        if name.startswith("w") and name.endswith(".json") and name not in keep:
            try:
                fs.unlink(name, dir_fd=run.fd)
            except OSError:
                pass
    from .trust import finalize
    removed_margins = finalize(run, final_windows, audits, header_sizes, runner._raise_if_cancelled)
    return (
        statuses, actual_triages, actual_engines, fallbacks,
        header_sizes, page_warnings, window_warnings, final_windows, audits,
        missing_model_pages, removed_margins,
    )
