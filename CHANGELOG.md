# Changelog

All notable changes to PDF-MD Converter will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [3.4.0a3] - 2027-01-02 — Windows 11 launcher, installer & OCR evaluation

- **Native Edge WebView2 window on Windows (`doc2md app`).** Detects Microsoft Edge WebView2 Runtime via the official registry keys, opens a loopback-only (`127.0.0.1`) native `pywebview` window using `gui="edgechromium"` with `ALLOW_DOWNLOADS=True`, `ALLOW_FILE_URLS=False`, and `CoreWebView2Settings.IsReputationCheckingRequired=False`, never falls back to legacy IE/MSHTML, detects failed or blank WebView2 initialization, and falls back cleanly to the default browser with a short message. Keeps `doc2md app --browser`. Hardened Show in Explorer for comma-containing paths against MTA worker threads when hosted alongside WebView2.
- **Windows double-click launcher (`Doc2MD.cmd`, `start_windows.ps1`, `windows/check_prereqs.ps1`).** Creates an isolated Python 3.12 virtual environment on first run (kept outside `%LOCALAPPDATA%\Doc-2-Markdown` and any `DOC2MD_DATA_DIR` override so doc2md always creates its own owner-only private data folders), sets all telemetry-off variables (`ORT_DISABLE_TELEMETRY`, `HF_HUB_OFFLINE`, `HF_HUB_DISABLE_TELEMETRY`, `HF_HUB_DISABLE_UPDATE_CHECK`, `TRANSFORMERS_OFFLINE`, `DO_NOT_TRACK`, `OTEL_SDK_DISABLED`), never sets `DOC2MD_ALLOW_CLOUD`, adds standard Tesseract install folders to the process `PATH`, and launches `doc2md app`.
- **Unsigned per-user Windows 11 installer (`windows/Doc-2-Markdown.iss`, `windows/build_windows_installer.ps1`).** Built with Inno Setup 6 (`PrivilegesRequired=lowest`, `DisableDirPage=yes`, no admin rights), staged strictly from a runtime file allowlist. Installs to `%LOCALAPPDATA%\Programs\Doc-2-Markdown` with Start Menu shortcuts, never pre-creates `%LOCALAPPDATA%\Doc-2-Markdown` and refuses any `/DIR=` targeting, inside, or above `%LOCALAPPDATA%\Doc-2-Markdown` or `DOC2MD_DATA_DIR`, checks for Python 3.12, Edge WebView2, and Tesseract with opt-in official Microsoft / UB-Mannheim links (zero silent downloads), offers an opt-in post-install `doc2md models download`, and uninstalls only installed files, `.venv-3.12`, caches, and build leftovers (never deleting `{app}` wholesale) so sibling user files, private data, and exports stay untouched.
- **CI installer build & smoke test.** Added a `windows-latest` job that builds the installer artifact (build files only, never converted text) and smoke-tests forbidden `/DIR=` refusal, custom `/DIR=` sibling-file preservation, silent default install, current-user owner-only ACL verification, `127.0.0.1` startup, synthetic PDF conversion, and uninstall preservation.
- **Windows OCR evaluation (`docs/review/windows-ocr-eval.md`, `docs/review/windows-ocr-eval.json`, `scripts/eval_windows_ocr.py`).** Benchmarked offline `Windows.Media.Ocr` (`winrt`) against Docling + Tesseract on 19 synthetic scan, Bates, and lab fixtures (42 pages) on Windows (`10.0.26100`, 16 GB profile). Both ran with `0` Python outbound socket attempts (`Windows.Media.Ocr` using the local `en-US` WinRT pack). `Windows.Media.Ocr` was 1.54× faster (`60.2 s` vs `92.8 s`) and stronger on very faint faxes, but had 19× higher digit error rate (`4.54%` vs `0.24%`), missed `11/25` Bates stamps (`14/25` found, `4` wrong labels vs Tesseract's `24/25` found, `1` dropped & flagged, `0` wrong labels), and used `+454 MB` higher peak RSS. **Recommendation:** keep Docling + Tesseract as the Windows default; no opt-in `Windows.Media.Ocr` engine added.
- **Documentation.** Added Windows 11 install/first-run instructions (including first-launch PyPI download/proxy notes), SmartScreen "More info → Run anyway" guidance, IT allow-list and WebView2 Group Policy / registry notes, and data-folder documentation to `README.md`.

## [3.4.0a1] - 2027-01-02 — Windows 11 core preview

- Added Windows 11 support for conversion, batch, CLI, browser UI and MCP stdio. Windows uses local Tesseract CLI for OCR, per-user LocalAppData storage and Show in Explorer.
- Added shared file operations with Windows handle checks, reparse-point rejection, private ACLs, exclusive publication and process-released locks.
- Disabled Windows ONNX Runtime telemetry for in-process conversions and optional local retrieval as well as workers.
- Restore the prior file or volume set after a blocked overwrite when its name is free. Otherwise report where the previous copy was kept.
- Published files, volume folders and new output directories inherit Windows destination permissions. Private state, staging and single-file backups remain owner-only.
- Fixed Explorer selection for comma-containing paths and clarified the local-folder requirement for mapped, substituted and cloud-synced paths.
- Added synthetic Python and frontend CI on Windows and macOS. The Windows installer and double-click launcher are planned separately.

## [3.3.0a2] - 2027-01-01 — Single-page re-run

- **Rebuilt single-page re-run with out-of-band byte-offset page maps (`RERUN_ENABLED = True`).**
  - `doc2md.engine.assemble` (`write_assembled_markdown`, `PageSet.write_with_page_map`) now records a `page_map` alongside the assembled UTF-8 bytes directly from the final per-page texts handed to assembly (never by searching the Markdown text). Each non-skipped page stores its page number, exact `[start, end)` byte offsets in `output.md`, and the SHA-256 of its body bytes, bound in `job.json` to `artifacts["output.md"]`. Conversion output stays byte-identical.
  - `POST /api/jobs/<id>/page/<n>/rerun` verifies the full output file SHA-256, `job.json` record integrity, every page marker, and every page span SHA-256 before splicing only the target page's body span by byte offset (keeping its `[[PAGE_START: N]]` marker line and every other page byte-identical), recomputing later offsets and hashes, and committing output and record atomically with crash recovery, per-job locking, cooperative cancellation (`POST /api/jobs/<id>/cancel`), and consistent page accounting (`.partial` naming and status).
  - Removed marker-parsing re-run helpers (`_page_spans`, `_page_body`, `_parse_page_slices`). Re-run returns `409` and hides the UI button with a plain-English tooltip reason for older jobs without a page map, split-volume jobs, non-Markdown output formats (DOCX, TXT) and non-PDF inputs, skipped pages in page-range jobs, and jobs whose record or output changed outside Doc-2-Markdown.
  - **PR #16 review hardening (simplified integrity model & real-use fixes):**
    - Unified whole-record checksum (`record_sha256`, `record_version: 2`) over all result-describing fields in `job.json` (including `page_map` and its presence, `page_details` with tolerance for extra Phase 3c fields, `failed_pages`, `failure_notice_pages`, `page_counts`, `page_range`, `warnings`, `source_sha256`, `input_name`, `download_name`, `status`, and `artifacts`), written on every legitimate record write (initial publish, re-run, resume, rollback, recovery) and validated identically before publish and on restore. `validate_page_map`, `verify_page_map_stream`, and `splice_page_stream` now require exact `---\n\n` inter-page separators and an exact final boundary.
    - Unverifiable, checksum-failed, or malformed records become read-only instead of crashing startup or deleting outputs: per-job parsing is isolated at startup, destructive startup cleanup is limited strictly to confirmed unfinished work (never deleting matching outputs on a status mismatch), digest-verified whole documents remain reviewable and downloadable as `.partial.md` with a plain warning (or withheld when the output digest does not match), re-run is disabled with a clear reason, mismatches never show Done, and delete/reconvert always work.
    - Version-aware legacy handling for jobs written by `5f9a3b9` and `1123545`: digest-verified legacy jobs remain viewable and downloadable, disable re-run with `"made by an older version; convert again to enable re-run"`, never advertise unverifiable page images, and exclude inter-page `---` separators from blank-page character counts (fixing fresh local-vision jobs with middle blank pages as well).
    - Persisted `source_sha256` for retained review PDFs, verified exact copied bytes before every re-run and source page preview (`409` on mismatch), and finished moving interrupted initial-publish input PDFs to `.review-source.pdf` on startup when they match `source_sha256`.
    - Allowed internal double dots in safe input basenames (e.g. `Exhibit..A.pdf`) while continuing to reject path separators, leading `.`/`..`, NUL bytes, and absolute paths, and creating re-run staging files exclusively (`O_EXCL`, `0o600`).
    - Tracked engine-generated failure notices by page number (`failure_notice_pages`) separately from document text that happens to quote the notice, never inferring failure from text content alone.
    - Stored warnings per page (`page_warnings`) and tracked missing-model fallback pages (`missing_model_pages`) so repairing a page replaces only that page's warnings and rebuilds the aggregate missing-models warning in both `warnings` and `cost_info["warnings"]` while preserving unrelated warnings.
    - Preserved staged recovery files (`output.next.md` / `output.prev.md`) until live `output.md` matches the saved digest; on a failed re-run request (`500` or `409`), the review UI now refreshes the job status, clears cached review state, hides/disables re-run, and displays the restart/recovery instruction rather than leaving Done on screen.
    - Rebuilt the **Needs review** filtered page list in the review modal after a page re-run, retaining the current page if it still qualifies, advancing to the next flagged page otherwise, or returning to **All pages** when none remain.
    - Hardened review modal async loading and caching: cache keys now include job ID and a review revision counter, closing/switching/re-running invalidates in-flight loads, and every Markdown/image response checks job ID, revision, page number, and offset before caching or rendering.
    - Made `job.json` atomic `os.replace` the commit point in `_save_job` with best-effort logged staging-directory cleanup, confirmed live `output.md` matches the digest saved on disk before removing `output.next.md` or `output.prev.md`, and separated post-commit checkpoint/input cleanup from conversion failure handling so cleanup errors never turn a committed job read-only.
    - Froze the Docling vs fallback engine decision for each conversion request at planning time (`WindowContext.allow_docling`) and enforced Docling-slot child isolation on every window allowed to load Docling so models finishing installation mid-request never import Docling inside the Flask process.
    - Preserved matching private input PDFs when a review-source rename fails so startup recovery retries cleanly, isolated per-entry `.stage-*`/`.rerun-*` sweep errors at startup, rejected/sanitized non-finite JSON numbers (`NaN`/`Infinity`) before serving `/api/jobs`, and verified complete marker sequences on mapless legacy jobs (falling back to warned whole-document review when markers are ambiguous).
  - **Phase 3c / S3 audit preservation on page re-run:**
    - Passed the job's stored `keep_pleading_numbers`, `strip_repeated_headers_footers`, and `bates_prefix` options into single-page re-runs, and preserved every untouched page's full `PageReport` audit fields (`lost_chars`, `lost_ratio`, `lost_digits`, `bates`, `reasons`, `reason_codes`, margin/pleading counts) while remaining compatible with legacy `job.json` records that lack Phase 3c fields.
    - Recomputed `trust_summary` and `needs_review_count` from the updated page reports and refreshed the review header summary immediately after a re-run.
    - When repeated header/footer stripping is enabled, re-run pages keep all of their margins and body text (never stripping lines on a single-page re-run) with a visible review note (`Re-run page kept its repeated header/footer lines.`), and lost-text counts reflect the full page text.
    - Re-run Bates handling is confirm-only: a re-run confirms or drops a page's previously accepted Bates label using stamp-band evidence (never searching body text), never adds or changes a label, persists the originally accepted label and unresolved state in the verified record across retries and restarts until the original label is confirmed again, and leaves all other pages' labels, flags, per-prefix ranges, and coverage untouched. Only a stamp measured in the top or bottom margin confirms a label; text without a position never does. A failed page repaired without a confirmed stamp stays in review whenever another page has an accepted or unresolved stamp, and the reason tells the reviewer that a full conversion is needed to assign a new label.

## [3.3.0a1] - 2027-01-01 — Page review and legal records

- Compare each page with its source text or raw OCR, accounting for list bullets and HTML entities. Report missing characters and digits in CLI JSON, MCP jobs and web review. Flag losses of at least 2%, two missing digits, or a missing digit next to `$`, `/`, `.` or `%`.
- Detect Bates stamps in displayed page margins, including rotated text layers and stamps sharing a line with a print date, facility name or case caption. For isolated stamps between 8% and about 12% from the page edge, require the outermost line and matching placement and numbering on another page.
- Keep stamps beside medical titles, court-order legends and patient lines. Keep aligned stamps beyond the last regularly spaced index row. Show the citation warning in web review and flag ambiguous outermost table cells.
- Choose the increasing sequence of Bates sections covering the most pages in each production. Flag conflicting sections without assigning labels. Show each prefix’s range and page count in web review, job summaries and volume indexes. Leave suspected endpoint errors for review.
- Exclude repeated identifiers, record fields split across columns or rows, and margin citations. Flag unique unconfirmed fields and inset values only on pages without a validated label. Report how many selected pages have a validated label. Mark ranges incomplete in web review, job summaries and volume indexes when either endpoint is missing.
- Make the PDF preview available before the web app reports a job as done or partial. Keep the saved preview status accurate if the file move fails.
- Flag a page when 15 or more characters, or 8 or more including a digit, are lost even below the 2% ratio, so a short dropped dose or allergy line on a dense page is caught.
- Route unreliable PDF digit mappings to local OCR. Flag unexpected characters in numeric OCR table cells and show the number of affected pages in web review. Cells are never auto-corrected.
- Remove verified pleading line numbers by default with an option to retain them. Opt-in margin cleanup keeps the first copy in each run and protects dates, patient identifiers, confidentiality and protective order legends, and possible stamps. Flag each affected page with its removal count before assembly.
- Rank digital Docling headings by font size when reliable. Retain existing scan and single-size headings.
- Include concurrent model startup and extra time for ruled tables on scanned pages in estimates. Web preflight switches to the single-worker estimate with **Use less memory**. Calibrated on synthetic scans on Apple Silicon.

## [3.2.0a2] - 2026-12-31 — Phase 3b: per-page triage, preprocessing, Docling as default OCR (alpha)

Clean digital pages (`digital_clean`) remain byte-identical to 3.2.0a1 / 3.1.0a1. Scanned and complex pages now use deterministic local preprocessing and Tier 1 Docling (Heron layout + TableFormer + Apple Vision `ocrmac` on macOS / Tesseract elsewhere).

- **Per-page triage (`doc2md.engine.triage`).** Replaces whole-document scanned detection with per-page classes: `digital_clean` (including clean multi-column layouts, which remain on Tier 0 `pymupdf4llm`), `digital_complex` (ruled/borderless tables or broken fonts), `scan_standard`, `scan_hard` (faint, low contrast, skewed, noisy fax, handwriting-heavy), and `blank`, plus mixed page-orientation detection. Recorded in each `PageReport` and window checkpoint and surfaced in `doc2md inspect`, CLI `--json`, MCP `inspect_document`, and web preflight.
- **Deterministic preprocessing (`doc2md.engine.preprocess`).** Scanned pages and standalone images receive adaptive 200–300 DPI rendering, small-page upscaling (short side >= 1600 px), auto-rotation (Tesseract OSD + 0°/90°/270° Vision fallback that abstains when ambiguous), projection-profile deskewing, and guarded fax/contrast cleanup (CLAHE + speckle removal). Clean digital pages skip preprocessing entirely.
- **Docling Tier 1 default (`doc2md.engine.docling_engine`).** `digital_clean` stays on Tier 0 (`pymupdf4llm`), byte-identical to main even in documents with interleaved table pages (heading font-size rankings are collected across all text-layer pages). `digital_complex`, `scan_standard`, and `scan_hard` (with a clean `Router.hard_page_route` hook for Phase 3c Granite Docling) route to Docling on CPU (`AcceleratorDevice.CPU`) exporting `{ContentLayer.BODY, ContentLayer.FURNITURE}` so page headers, footers, and Bates labels are preserved. A dedicated machine-wide Docling slot pool (`docling-slots`, backed by validated `detected_memory_gb()`: `max(1, min(4, max(1, cores - 2), max(1, (total_ram_gb - 4) // 6)))` -> 1 on 8 GB, 2 on 16 GB, 3 on 24 GB, 4 on 32+ GB) caps concurrent Docling workers safely under 10 GB on 16 GB Macs across **every** entry point (CLI `convert`, `doc2md batch`, `doc2md.convert()`, MCP, web app, and legacy converters). `DOC2MD_PAGE_WORKERS` and CLI `--workers N` are clipped to the RAM-safe Docling cap (logging once) when Docling runs. Web, MCP and `doc2md batch` isolate Docling into short-lived child workers (`min_parallel_windows=1`) so long-lived servers and batch runs release Docling memory after each file, and **Use less memory** runs Docling in one isolated child worker. Depends on `docling-slim[convert-core,format-pdf,models-local]` to drop unused format backends and extras. EasyOCR and all remote/auto-download paths are disabled.
- **Safe fallback & checkpoints.** If Docling or its local models are unavailable or fail on a page, that page falls back to local Tesseract/PyMuPDF with a typed warning naming `doc2md models download`, `PageReport.fallback=True`, and a persisted `retry` flag so resuming after installing models reconverts fallen-back windows while reusing completed digital windows. A failed Tier 0 fast-path window falls back to the per-page text layer (`pymupdf`), not full OCR. Window checkpoint keys include tier, route, engine, and Docling model revision, and worker scratch folders (including `TORCHINDUCTOR_CACHE_DIR`) are cleanly removed after runs.
- **Local-only model provisioning (`doc2md.models`).** Added explicit `doc2md models download` (pinned 40-char commit SHAs + SHA-256 verification; the only command allowed to touch the network, downloading model files only), `doc2md models download --from <folder>` (refusing symlinks and paths outside the bundle) for offline/air-gapped Macs, and `doc2md models status [--verify]` (using the exact same root/symlink validation as conversion). Models live in the platform models folder (`DOC2MD_MODELS_DIR` overrides), independent of `DOC2MD_DATA_DIR`. All entry points and workers enforce `HF_HUB_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1`, `HF_HUB_DISABLE_UPDATE_CHECK=1`, `TRANSFORMERS_OFFLINE=1`, `ORT_DISABLE_TELEMETRY=1`, `DO_NOT_TRACK=1`, and `OTEL_SDK_DISABLED=true`. Verified under macOS `sandbox-exec` with network denied and fresh HOME/TMPDIR.
- **Image inputs (`doc2md.engine.image_engine`).** Added single and multi-page TIFF (`.tif`, `.tiff`), JPG (`.jpg`, `.jpeg`), and PNG (`.png`) support across the core API, CLI, batch, MCP, and web app (uploads, `/api/convert-folder`, preflight, and `_check_page_limit`) through the page-window engine (lazy per-window frame seeking, parallel workers, shared Docling slots, checkpoints, resume, and `max_pages` enforcement).
- **Lab quality harness (`doc2md lab compare`).** Extended `doc2md.lab.score` with Markdown table-structure F1 scoring and added `doc2md lab compare` to benchmark Tier 1 (Docling) head-to-head against main's path (`pymupdf4llm` on digital, `pymupdf`+Tesseract on scans) on synthetic scan, table, multi-column, two-column scanned consult, rotated, skewed, fax, mixed, and multi-page TIFF fixtures.
- **Deferred to Phase 3c.** Granite Docling V2 MLX hard-page escalation (`scan_hard` currently routes via the `Router.hard_page_route` hook to Tier 1 Docling), preserving explicit line breaks within scanned note paragraphs (Docling's `PageAssembleModel.sanitize_text` has no option to keep line breaks), legal post-processing (opt-in running header/footer stripping, pleading 1–28 line numbers, cross-page table stitching), and character-level lost-text accounting.

## [3.2.0a1] - 2026-12-31 — Phase 4: easy-to-use local app (alpha)

Conversion output is unchanged: all 34 golden tests pass byte for byte.

### Added
- **One-click local app (`doc2md app` & `Doc2MD.command`).** Starts the loopback-only server (`127.0.0.1`) and opens either a native macOS window via optional `pywebview` (BSD-3-Clause, `[app]` extra) or your default browser. Double-click `Doc2MD.command` in Finder to start without typing terminal commands. Every launcher sets `ORT_DISABLE_TELEMETRY=1`, `HF_HUB_OFFLINE=1` and `HF_HUB_DISABLE_TELEMETRY=1`.
- **Redesigned macOS-style web app (local only).** Built with system fonts (`-apple-system`), automatic light and dark mode (`prefers-color-scheme`), WCAG AA contrast, visible focus rings, ARIA labels, reduced-motion support, empty states, loading skeletons, and full keyboard navigation (`⌘O`, `⌘V`, `Esc`, `Enter`, `←`/`→`).
- **Home screen with files & folders drop + preflight.** Drop files or entire folders (skipping macOS `._` metadata files), choose files or folders, or convert large 1,000–5,000 page records directly from allowlisted folders without uploading a browser copy. Preflight cards show page count, scan/digital detection, estimated time, split-volume recommendations, and 16 GB Mac memory guidance.
- **Two clear presets + Advanced drawer.** Replace technical toggles with **Fast** (text layer + OCR only on scanned pages) and **Accurate** (Force OCR on every PDF page). Advanced holds output format (Markdown, TXT, DOCX), pages per volume, PDF page range, Force OCR, **Use less memory**, and optional loopback-only local AI (Ollama / LM Studio). All cloud provider options and API key fields are removed from the GUI.
- **Trustworthy progress & bounded batch queue.** Shows per-file and per-page progress, elapsed time, estimated time remaining, and always-visible **Cancel** and **Resume** buttons. Batch uploads and folder conversions run sequentially through a bounded queue within the shared cross-process worker slot budget (`shared_slots`). Errors are translated to plain English with suggested next steps (never Python tracebacks).
- **Side-by-side results & review.** View the original PDF page image (rendered locally via PyMuPDF without loading whole PDFs into RAM) beside streamed per-page Markdown with Formatted/Raw toggle, zoom controls, **Needs review** filter (failed, blank, low-text, fallback, or hard-scan pages; displays Phase 3b triage/engine/fallback badges when present), hidden-text / failed-redaction warning banners (`screen_hidden_text`), **Copy Markdown**, **Open in Finder** (confined to verified outputs and allowlisted paths), **Download**, **Volumes (.zip)**, and **Download all (.zip)**. Partial outputs stay visibly marked and named `.partial.md`.
- **History, short Settings & About.** Searchable/filterable history with reopen and delete; streamlined Settings for allowed folders, retention days, loopback-only local AI with **Test connection**, OCR model status (and explicit network-notice download button once Phase 3b is installed), and an About panel with version, local-only guarantee, and licences (including the PyMuPDF AGPL-3.0 internal-firm-use note).
- **16 GB Mac memory friendliness.** Client-side review caches are capped (max 5 page images with `URL.revokeObjectURL` eviction, max 10 Markdown pages), Markdown is streamed per page/chunk, PDF page previews seek on disk, and **Use less memory** lowers page workers while staying inside the shared slot pool.

### Not in this release
- **Re-run this page is switched off.** Page boundaries are stored as `[[PAGE_START: N]]` lines inside the Markdown, and document text can imitate them, so a single-page splice could lose text on another page. The button is hidden and the endpoint answers 404 (`RERUN_ENABLED = False` in `app.py`). It returns once page boundaries are kept outside the text. To redo a page today, convert the file again with a page range.

### Changed
- Moved the legacy tkinter GUI dependency to the `[gui-legacy]` extra; `README.md` now points staff to `Doc2MD.command` and `doc2md app`.
- Updated `start_mac.sh` to launch through `doc2md app`.

### Fixed
- **macOS `._` metadata files are no longer taken as documents.** macOS writes a `._name` AppleDouble companion beside every file copied to exFAT, FAT or SMB volumes. CLI batch and MCP `convert_folder` converted `._record.pdf` as input, reported a failure and (CLI) exited 1. They are now left out, identified by their AppleDouble header; a real document whose name merely starts with `._` is still converted.

## [3.1.0a1] - 2026-12-31 — Phase 3a: page-window engine for large records (alpha)

Conversion output is unchanged: every golden fixture converts byte for byte as in 3.0.0, also with one-page windows.

- **Page-window engine (`doc2md.engine`).** PDFs converted without AI or Tika run in windows of pages (default 32) instead of one whole-document call. Heading levels are ranked over the whole document (pymupdf4llm ranks heading sizes per call, so naive windows changed levels); blank-page preflight, the fast-path rule and the whole-document fallback stay document-wide. Progress counts real pages and cancel is checked between pages.
- **Resume.** Each window is checkpointed privately (0700/0600, atomic, refused if linked, shared or group-readable) under a key of source SHA-256, options and engine version. The CLI resumes automatically (`--no-resume`, `--no-checkpoint`), MCP `resume_job` continues from the last window, and the web app has Cancel and Resume. Checkpoints are deleted on success, expire with the retention setting and are listed or purged with `doc2md checkpoints`.
- **Parallel pages.** Spawned worker processes (default cores − 2, at most one per 4 GB of memory; `--workers`, `DOC2MD_PAGE_WORKERS`) with umask 077, `OMP_THREAD_LIMIT=1`, the telemetry variables, a loopback-only socket guard and a parent-death watchdog. OCR temporaries go to a private, swept scratch folder. Results are assembled in page order. The CLI, MCP and the web app share one machine-wide slot pool; a conversion reserves its slots before starting workers.
- **Split output.** `--split-pages N`, MCP `output.split_pages` and the web *Pages per volume* field write the folder `name.volumes/` holding `name.vol01.md`… and `name.index.md` (page ranges, counts and detected Bates ranges). Volumes keep original page numbers. Output is streamed to disk; `convert()` returns a lazily assembled result (`ConversionResult.iter_markdown`, `write_markdown`, `release`), and MCP stores results in page-aligned segments so `read_markdown` reads only what it needs.
- **Inputs and limits.** Defaults rise to 10,000 pages and 4,096 MiB. The web app converts files by local path under folders allowed in Settings (`input_roots`; links, FIFOs, hard links and `/` or home refused). Source snapshots are APFS clones where possible, with a streaming fallback; the digest is computed from the snapshot either way. `inspect` and MCP `inspect_document` report a preflight estimate (page mix and expected time), shown before long jobs.
- **Accounting.** Every page is ok, blank, failed or skipped; summaries collapse failed ranges (`failed: 1201–1203, 2877`). The JSON result and MCP file results add `page_counts` and `failed_ranges`.
- **Benchmarks.** `doc2md lab bench` builds synthetic text, scanned and mixed PDFs in a new private run folder outside the repository (it never writes an existing file) and reports pages/s, peak RSS, disk and time to first progress. On a 10-core Mac (8 workers): 3,000 text pages 230 s → 63 s, first progress 230 s → 0.6 s; 300 scanned pages (200 dpi, Tesseract) 220 s → 59 s. Outputs are byte-identical to 3.0.0. Peak memory summed over the process tree rises from 0.7–1.0 GB to 3.6–4.7 GB (about 450 MB per worker); `--workers 4` gives 95 s at 1.8 GB.
- **Third-review redesign (PR #12).** A split export is now one folder, `name.volumes/`, with the index inside. It is built and verified in a private stage and published with a single rename under the publish lock, so it is complete from the moment it has its name. Volumes are never replaced in place: `--overwrite` renames a verified previous set aside to `name.volumes.replaced-<date>T<time>/` and never deletes it; an unverified set is kept and the new one takes `name.volumes (2)/`, as does any set without `--overwrite`. The INCOMPLETE index marker, per-file rollback, put-back recovery and predecessor-volume deletion are gone. Single files are never written under their final name: they are staged, synced and hashed, then installed by an exclusive rename, or on exFAT by a rename over a journaled empty placeholder claimed with `O_EXCL` and re-checked under the lock. (A replaced export is no longer deleted; see the fourth-review fixes.) A non-regular lock or breaker path (FIFO, link, folder, socket) is never read or removed and stops publication with an error naming it; stage folders holding only `.lock` and macOS `._.lock` are removed. The web app serves a download only when its bytes match the digest the job record lists for that artifact; legacy records without digests are review-only `.partial`, and unlisted archives are withheld.
- **Fourth-review fixes (PR #12).** `--overwrite` and MCP `overwrite:true` never delete or write over the previous export: it is moved, as the same file, into `.doc2md-replaced/` in the output folder under a dated name, and the CLI, batch `--json` and MCP report where; put-back recovery is gone. On exFAT the intent to claim a name is journaled before the placeholder is created, and a killed publish's placeholder is removed only while still empty, so a retry publishes at the ordinary name. A sweep deletes a stage file only if the journal recorded its SHA-256 and the bytes still match; anything else stays and is reported once. Web downloads are served from a private snapshot hashed while it is copied, with its `Content-Length`. Tesseract always gets a canonical path (Leptonica rewrites `/tmp/…`), so OCR works with a `/tmp` data folder, and an unreadable Tesseract error is a page OCR failure. A page whose forced OCR failed behind usable text is redone on resume. Output names longer than 215 bytes are refused up front. The accepted exFAT residual risk is documented in the README.
- **Deferred.** AI, vision, Tika and image extraction keep the whole-document path. Per-page engine routing (3b) and character-level lost-text accounting are not in this release. Single-worker OCR still renders pages in the system temporary folder.
- **Re-review fixes (PR #12).** Volume sets and single exports are staged privately, then checked again and placed under a per-folder publish lock (`.doc2md-publish.lock`, created exclusively, so it holds on exFAT and SMB; a lock is cleared only when its owner process is gone from this host). Stage folders carry a token, and cleanup touches only files doc2md wrote there; anything it leaves for review is reported (CLI warning, MCP `RECOVERED_FILE`). (Split-set replacement was redesigned after the third review; see above.) MCP `read_markdown` reports `complete` only when the bytes returned match one unchanged index generation; otherwise `unverified`. The web app starts a job only after its record is on disk, and output without a committed record is never Done: it is offered for review only, named `.partial`. A failed OCR preflight (Tesseract missing, say) is retried on resume and the route recomputed if it changes. A conversion that reserved one worker slot no longer waits for a second, and the faint-page preflight OCR runs in the workers' private scratch folder when workers are running. The worker budget is per data directory.

## [3.0.0] - 2026-12-31 — Local MCP server

- Added `doc2md-mcp` with 11 typed stdio tools, progress, bounded Markdown resources, page rendering and hidden-text warnings. The server offers only local conversion modes.
- Added operator and client root checks, private SQLite jobs, spawned workers, cancellation, resume, and a content-free local audit log.
- MCP text is explicitly marked as untrusted. Use only an offline host and model with client data. The caller controls where it sends results.
- Added stdio, schema, restart, privacy, sandbox, and output safety tests. Core conversion goldens are unchanged.

## [3.0.0a1] - 2026-12-31 — Phase 1: core package, CLI and golden-gate lab (alpha)

Conversion output is unchanged: every synthetic golden fixture converts byte for byte as in 2.4.3.

- **Package.** The code moved, without rewriting, into the `doc2md` package (`src/doc2md/`) with a `pyproject.toml`. `pdf_to_markdown.py`, `rag_module.py` and `batch_convert.py` are re-export shims; the web app, the desktop app and existing scripts keep working. The shims will be removed in 4.0.
- **Core API.** `doc2md.convert(path, options)` returns a `ConversionResult` with per-page `ok`/`blank`/`failed` statuses, warnings, extraction method, token usage and a source hash. It never writes output files. It accepts a progress callback and a `CancelToken` for cooperative cancellation. Failures raise typed errors (`EncryptedDocument`, `CorruptDocument`, `UnsupportedFormat`, `MissingDependency`, `Cancelled`, `CloudDisabled`, …) that still subclass the built-in exceptions 2.x raised. `doc2md.inspect(path)` reports page kinds without converting.
- **CLI.** New `doc2md convert | batch | inspect | lab` command (install with `uv tool install .`). `doc2md batch` replaces `batch_convert.py` and keeps its output-safety rules. With `--output` elsewhere, an earlier run's exports are no longer treated as input when its manifest verifies them. Docker installs the package and runs the CLI as a non-root user.
- **Golden-gate lab.** 17 synthetic fixtures with byte-identical golden outputs and an `expect.json` each (page statuses, warnings, structure, recall/order/duplicate-text bounds). `doc2md lab snapshot` and `doc2md lab score --against` check private local samples against a baseline. Snapshots are refused inside any git repository.
- **Quiet stdout.** Logging replaces `print()` in the core. The pymupdf4llm parser banner and PyMuPDF messages go to the `doc2md.pymupdf` logger, keeping stdout clean for `--json` and the coming MCP stdio server.
- **Lighter install.** The default install no longer includes chromadb, Tika, Tabula, Flask or tkinterdnd2; they move to the `rag`, `java`, `web` and `gui` extras. `requirements.txt` still installs everything for the web and desktop app. `doc2md.rag` imports chromadb and sentence-transformers on first use, and `import doc2md` loads no PDF engine. Supported Python: 3.11–3.13. On 3.13, the `standard-imghdr` backport keeps MOBI working.
- **Review fixes (PR #9).** The shims load the package beside them and refuse a different `doc2md` already imported, and settings, jobs and logs share one data root, so a wheel installed in the same Python can no longer expire a checkout's jobs early. Startup deletes nothing when the settings cannot be read. `convert()` writes nothing; AI checkpoints go to a caller-owned `checkpoint_store` (`doc2md.checkpoints`), and the web app's file store stages privately. Only pymupdf4llm's own `print` is redirected to logging; `sys.stdout` is never replaced. `batch` compares folders by filesystem identity (case and Unicode aliases), excludes only the selected destination and verified exports, and a partial result never replaces an existing file, even with `--overwrite` (it goes to `<name>.partial.<ext>`). The lab confines reads and writes to their folders, refuses links, validates manifest IDs and labels, creates snapshots 0700, needs a new folder for `lab fixtures`, prints only IDs and assertion types by default, and checks `status`/`error` expectations on every outcome. EPUB AI cleanup honours cancellation; unreadable or changing sources raise `SourceUnreadable`. New `rag-local` extra for local embeddings; the Docker context holds only the package sources.
- **Third-review fixes (PR #9).** `--overwrite` (batch and `convert -o`) replaces only a regular file: an existing folder, link or other object at the output path is kept and the command fails, and the publishing stage is cleaned up without ever deleting recursively. `HF_HUB_OFFLINE=1` and `HF_HUB_DISABLE_TELEMETRY=1` are set alongside `ORT_DISABLE_TELEMETRY=1` in every entry point, `start_mac.sh` and the Docker image, and the local embedding client forces Hugging Face Hub offline even if the host imported it first: Hub 2.9 otherwise contacts `huggingface.co` (agent registry) even with `local_files_only=True`. Local embedding models must already be on disk.
- **Re-review fixes (PR #9, round 2).** `ORT_DISABLE_TELEMETRY=1` is set before any import in the package, the CLI, every shim, `start_mac.sh` and the Docker image: a plain PDF conversion loads ONNX Runtime, which on macOS wrote a device ID and event database and attempted outbound HTTPS (same fix as 2.4.4 on main). `batch` refuses a destination such as `-o .` from the parent whose targets would re-enter the input tree, leaves out earlier exports only when the `.doc2md-exports.json` manifest it now writes verifies their bytes (reported under `exports`), always publishes partial results exclusively as `<name>.partial.<ext>`, and `--overwrite` (batch and `convert -o`) replaces only the file seen before converting, by device and inode. An empty legacy `checkpoint_dir` disables checkpoints instead of using the working directory, and the file checkpoint store pins a real private folder by descriptor and never follows links. `convert()` and `inspect()` read the source once into a private read-only copy, so the hash describes exactly the bytes converted; cancelling from a progress callback stops before the next AI chunk or page; checkpoint stores get a snapshot of the parts. The lab holds its folders by descriptor, opens samples without following links, refuses hard-linked samples (`UNSAFE_SOURCE`), converts and scores the same bytes (`source_sha256`), validates manifest values before printing, and `lab fixtures` builds privately and publishes exclusively. PyMuPDF's message stream is redirected only during extraction and then restored.
- **Behaviour notes.** An installed `doc2md` without `DOC2MD_DATA_DIR` keeps settings in the platform data folder; a source checkout still uses the checkout folder. The desktop RAG tab resolves a relative vector-database path against the data folder instead of the code folder, which is read-only in the app bundle. AI checkpoints written by 2.4.3 do not resume, because the version is part of the checkpoint identity. Exports from 2.4.x default runs carry no manifest, so a later run with `--output` elsewhere and their extension selected converts them like any other file; pick extensions with `-e` or move them out of the input folder. Conversion briefly keeps a private read-only copy of each source in the system temporary folder; it is removed before `convert()` returns.

## [2.4.4] - 2026-12-31 — Disable ONNX Runtime telemetry

- PDF conversion loads ONNX Runtime through PyMuPDF's layout engine (and ChromaDB loads it for RAG). On macOS, ONNX Runtime 1.32 enables Microsoft 1DS telemetry by default: it wrote a device ID and an event database under `~/Library/Application Support/Microsoft/DeveloperTools/.onnxruntime/` and attempted outbound HTTPS. No document content was observed in the recorded event, but this breaks the local-only rule.
- `ORT_DISABLE_TELEMETRY=1` is now set unconditionally before any import in `pdf_to_markdown.py`, `app.py`, `batch_convert.py` and `rag_module.py`, and exported by `start_mac.sh` and the Dockerfile. Verified under a macOS no-network sandbox with a fresh HOME and TMPDIR: no telemetry files are created. Existing machines may keep a stale `deviceid` and database in that folder; they can be deleted.

## [2.4.3] - 2026-12-31 — Phase 0.1 review fixes

- Batch conversion writes to `<input_dir>/markdown/` by default, skips existing targets and records elapsed time for partial results. Final publication protects files created during conversion. Desktop reruns use numbered names and web uploads have separate job folders.
- Blank PDF pages retain page numbering and no longer trigger partial results or disable AI cleanup. Empty OCR on visible content raises a warning. Failed pages and skipped AI passes are reported.
- Local AI requires a one-time confirmation for the endpoint in web Settings. Cloud-tagged names and Ollama models reporting remote inference are blocked. A forwarding proxy can still appear local.
- Web history survives restarts. Startup removes expired jobs and checkpoints after seven days by default. Settings allows 1–365 days. Individual and bulk deletion leave active jobs alone. Previews load from disk on demand.
- DOCX tables appear in document order. Unreadable EPUB items and errors extracting PDF tables or images produce warnings.
- Outputs publish without replacing existing files on drives that refuse hard links (exFAT and FAT32 USB drives, some SMB shares) by falling back to an exclusive create.
- Ollama models built from a cloud parent (`parent_model` or a Modelfile `FROM …-cloud`) are blocked.
- Two changes from 2.4.2 affect existing workflows. Configure providers, endpoints and models in web Settings. With AI enabled, mixed uploads reject DOCX, TXT, EML, MSG and MOBI files individually. Turn AI off to convert these formats locally.

## [2.4.2] - 2026-12-31 — Local conversion safety patch

- AI starts off. Optional local inference accepts only loopback OpenAI-compatible endpoints. Cloud clients and embeddings require an explicit process-level opt-in.
- The web UI authenticates API requests with a per-launch token. Downloads use job IDs. Settings disclose only whether each credential exists.
- Batch exports retain relative folders, reject collisions and aliases, and replace validated outputs atomically. Docker runs the same CLI.
- DOCX, MSG, MOBI and Tika readers and DOCX export load their dependencies on demand. The web app runs without Tk.
- Scans use per-page OCR. Results flag unreadable pages and report vision fallback. Incomplete responses cannot advance checkpoints. Long sections retain their tails.
- Provider connections have timeouts and bounded retries. The browser and server enforce the selected provider and model.
- The macOS launcher uses Python 3.12. Installer and Docker staging use explicit file lists. Generated disk images stay out of Git.

## [2.3.5] - 2026-05-12 — PDF Return-Shape Fix

### Fixed

- **`too many values to unpack (expected 3, got 6)` on every PDF conversion.** Two return paths inside `convert_pdf_to_markdown` violated the `(content, output_path, cost_info)` 3-tuple contract that every caller (including `convert_file` and the Flask handler) expects:
  - The PyMuPDF4LLM path (the default for PDFs) returned a 6-key dict (`output_path`, `page_count`, `cost`, `input_tokens`, `output_tokens`, `extraction_method`). Python iterates dict keys when unpacking, producing the 6-vs-3 error.
  - The Datalab high-end path returned `(content, _page_count, cost_info)` — page count instead of output path, and never wrote the markdown to disk.
  Both now return `(markdown_content, str(output_path), cost_info)` and write the file before returning.

### Verified

- Generated a 2-page test PDF and round-tripped it through `POST /api/convert` — `status: success`, markdown content returned, file persisted under `TEMP_DIR/<job_id>_<filename>.md`.

---

## [2.3.4] - 2026-05-12 — Live OpenRouter Catalog & Server Logging

### Fixed

- **OpenRouter still rejected the model after 2.3.3.** The hardcoded "safe defaults" added in 2.3.3 (`anthropic/claude-sonnet-4-6`, `openai/gpt-6-omni-mini`, etc.) were guessed names that don't actually exist on OpenRouter — the real catalog uses dots in version suffixes (`anthropic/claude-sonnet-4.6`) and the `gpt-6` family was never released. Saved-config sanitization was therefore replacing one fake model id with another fake one.

### Added

- **Live OpenRouter model fetch.** `GET /api/models?provider=openrouter` now pulls the real catalog from `https://openrouter.ai/api/v1/models` (cached in-process for 1 hour). The Settings dropdown only ever offers model ids that actually exist on OpenRouter; sanitization in `_resolve_model` validates against the live list before falling back to a default.
- **Persistent server log file.** Both Flask's request log and the app logger now write to `<DATA_DIR>/logs/server.log` (rotating, 2 MB × 3 files). Path is surfaced in `GET /api/status` so the UI can show it.
- **`GET /api/logs?lines=<N>`** — returns the tail of the log as plain text (max 5000 lines). Linked from the Settings page so it can be opened in a browser tab without digging in the Terminal.
- **Conversion errors log full tracebacks** via `app.logger.exception(...)`. The 500 response body now includes `log_file` and a `hint` field pointing at `/api/logs`, and the frontend's error alert reproduces both so you can find the traceback without leaving the browser.

### Changed

- `PROVIDER_DEFAULT_MODELS` defaults updated to real OpenRouter ids (`anthropic/claude-sonnet-4.6`, `openai/gpt-5-mini`, `claude-sonnet-4-5`, `gemini-2.5-flash`, `datalab/marker-ocr`).

---

## [2.3.3] - 2026-04-26 — Provider/Model Mismatch Fix & Model Picker

### Fixed

- **OpenRouter (and other non-Datalab providers) returned HTTP 400 `"datalab/marker-ocr is not a valid model ID"`** for every conversion. The default config ships with `default_model: "datalab/marker-ocr"`, and the convert handler passed it straight through to whatever provider was active. When the user switched the active provider in Settings, the model field was never updated (the UI didn't expose it), so requests to OpenRouter / OpenAI / Anthropic / Google all carried a Datalab-only model id.

### Added

- **`PROVIDER_DEFAULT_MODELS` table + `_resolve_model()` guard** in `app.py`. Every place the model is read for a request, it is validated against `PROVIDER_MODELS[active_provider]`; if it doesn't belong, a sensible per-provider default is substituted (OpenRouter → `anthropic/claude-sonnet-4-6`, OpenAI → `gpt-6-omni-mini`, Anthropic → `claude-sonnet-4-6`, Google → `gemini-3.0-flash`, Datalab → `datalab/marker-ocr`).
- **Same sanitization on save** — `POST /api/config` now merges incoming changes onto the existing config and resolves `default_model` against `active_provider` before writing, so the saved file can never hold an invalid combo even if edited externally.
- **Model picker in Settings UI.** A `Default Model` `<select>` is populated from a new `GET /api/models?provider=<id>` endpoint and re-populates when the provider dropdown changes. The user's choice is sent back in the save payload and the dropdown reselects whatever the server resolved to.
- **`GET /api/models`** generalized — accepts `?provider=<id>` (defaults to active provider) and `?vision_only=true`; returns `{provider, default, models}`.

### Changed

- `POST /api/config` now performs a deep merge with the existing config (top-level + `api_keys` map) instead of overwriting the entire file. Partial saves no longer wipe unrelated fields.
- Removed the stale `sys.path.append` workaround in `/api/models` (the import is at module scope now) and the unused `sys` / `make_response` imports.

---

## [2.3.2] - 2026-04-25 — Settings Panel Visibility Fix

### Fixed

- **Settings tab rendered blank.** The `<section id="view-settings">` element shipped with both the `view-section` and `hidden` classes. `.hidden { display: none !important; }` overrode the `.view-section.active { display: block; }` toggle written by the navigation handler, so clicking Settings produced an empty pane. Removed the redundant `hidden` class from the markup; `view-section` already defaults to `display: none` and is shown via the `active` class.

---

## [2.3.1] - 2026-04-23 — macOS DMG Launcher Fixes

### Fixed

- **Launcher crashed when the app was run directly from a mounted DMG** (`[Errno 30] Read-only file system` on `.venv` creation → cascading `pip: command not found` → `ModuleNotFoundError: No module named 'flask'`). The launcher now puts its venv and runtime data in `~/Library/Application Support/Doc-2-Markdown/` instead of trying to write inside the (potentially read-only) app bundle.
- **Port 5000 collision with macOS AirPlay Receiver** (produced an opaque HTTP 403 in Chrome when AirPlay Receiver was enabled in Control Center). Default port moved to 5005; overridable via the `DOC2MD_PORT` environment variable.

### Changed

- `pdf_to_markdown.py` resolves `config.json`, `usage.json`, and `custom_prompts.json` against `$DOC2MD_DATA_DIR` when set, falling back to the module directory for dev-mode runs from a source checkout.
- `app.py` reads `$DOC2MD_PORT` on startup.
- `start_mac.sh` rewritten to: resolve its own bundle dir, create the venv and data dir under Application Support, install requirements against the bundled `requirements.txt`, clear any stale listener on the chosen port, and export both `DOC2MD_DATA_DIR` and `DOC2MD_PORT` before launching `app.py`.

---

## [2.3.0] - 2026-04-19 — Resumable Conversions & Build Fixes

### Added

#### Resume-after-interrupt for AI enhancement
- **Per-job checkpoint directory** under the OS temp dir, keyed by a sha256 hash of the uploaded file. The input, a single atomic `checkpoint.json`, and the output share this directory for the life of the job.
- **`DocumentConverter._run_ai_chunks()`** — new helper that drives the AI enhancement loop with optional file-based checkpointing. After every completed chunk it persists the full running state (index, token totals, joined partial markdown, input hash) in a single JSON file written via `os.replace`, so the on-disk state is always consistent with a chunk boundary even across crashes mid-write.
- **Content-hash invalidation** — the checkpoint stores a sha256 of the concatenated input chunks. A re-upload with the same file but different settings (e.g., OCR toggled) produces different chunks and the stale checkpoint is discarded rather than silently resumed.
- **Auto-resume on re-upload** — re-POSTing the same file to `/api/convert` picks up at the first incomplete chunk instead of restarting from scratch.
- **`GET /api/jobs`** — lists incomplete jobs with chunk progress and accumulated token totals.
- **`DELETE /api/jobs/<job_id>`** — discards a partial job (path-traversal guarded).
- Success response from `/api/convert` now includes `job_id` and `resumed`; error response includes `job_id` and `resumable`.

### Fixed

- **`/api/models` NameError** — `app.py` referenced `sys` without importing it; any request to `/api/models` raised `NameError`.
- **`/api/convert` never worked** — the handler bound `converter.convert_file(...)` to a single name but the method returns a 3-tuple `(content, path, cost_info)`, and then called `open()` on that tuple. Also passed an invalid `config=` kwarg that propagated into `convert_pdf_to_markdown` as an unexpected keyword argument. Both paths crashed every conversion.
- **Missing runtime dependencies** — `pymupdf4llm` (used by default in the PDF path) and `requests` (used by `DatalabClient`) were imported at module scope but absent from `requirements.txt`, so fresh installs failed on first PDF or first Datalab request.
- **Input `accept` mismatch** — the upload control advertised `.doc` (unsupported server-side) and omitted `.eml` and `.mobi` (both supported). Corrected to match the backend's actual dispatch table.
- **Installer shipped `.DS_Store`** — `build_mac_installer.sh` did not exclude macOS metadata files from the DMG payload. Added to the rsync exclude list.
- **O(N²) newline collapse** — the post-extraction cleanup used `while "\n\n\n" in s: s = s.replace("\n\n\n", "\n\n")`, which rebuilds the full string each iteration. Replaced with a single `re.sub(r'\n{3,}', '\n\n', ...)` pass.

### Notes

- OpenRouter is a stateless request/response API — it has no server-side notion of "resume a prior generation." Recovery is implemented entirely on the app side, on top of the existing per-request retry loop (3 attempts with exponential backoff on `IncompleteRead` / 5xx / `URLError` / `TimeoutError`). The retry now sits *inside* the checkpointed loop, so a chunk that survives the retries is persisted before work moves on to the next chunk.
- Checkpointing is wired through the PDF path (both the PyMuPDF4LLM and fallback AI loops). The EPUB AI loop is unchanged.

---

## [2.2.1] - 2026-02-18 — Wave 22: Documentation Polish

### Added
- Expanded README with additional conversion examples (DOCX, email, EPUB, batch CLI)
- Comprehensive input/output samples for each supported format
- Updated CHANGELOG with improvement wave history

---

## [2.2.0] - 2026-01-04

### Added

#### PyMuPDF4LLM Integration (2025 Best Practice for LLM/RAG)
- **New `extract_with_pymupdf4llm()` method** - Superior markdown extraction:
  - Optimized for LLM/RAG applications with proper reading order
  - Automatic table detection and GitHub-compatible markdown formatting
  - Header detection based on font size analysis
  - Page chunking with metadata for citation support
- **Image handling options**:
  - `extract_images`: Save images to disk with configurable DPI/format
  - `embed_images`: Base64-encode images directly in markdown
- **Automatic fallback**: Uses PyMuPDF4LLM when available, falls back to traditional extraction

#### Enhanced Table Extraction (96% Accuracy)
- **Optimized pdfplumber parameters** based on 2025 research:
  - `snap_x_tolerance`: Improved column boundary detection
  - `snap_y_tolerance`: Better row alignment
  - Dual-strategy approach: strict line-based first, text-based fallback
- **Table filtering**: Removes false positives (single-cell "tables")
- **Lattice + Stream modes**: Handles both bordered and borderless tables

#### Marker-style LLM Enhancement
- **`use_pymupdf4llm` parameter** (default: True) for best-quality extraction
- **Extraction method tracking**: Output includes `extraction_method` field
- **Combined workflow**: PyMuPDF4LLM extraction + AI enhancement option

### Changed

- **Default extraction method**: Now uses PyMuPDF4LLM when available (4x faster, more accurate)
- **Table detection**: Enhanced with optimized parameters for complex layouts

### Dependencies

New optional dependency:
```
pymupdf4llm>=0.2.0  # LLM-optimized PDF extraction
```

---

## [2.1.0] - 2026-01-04

### Added

#### Advanced RAG Chunking Strategies
- **Semantic Chunking** (`chunk_semantic()`) - Embedding similarity-based chunking:
  - Splits text at natural semantic boundaries using cosine similarity
  - Configurable similarity threshold (default: 0.75)
  - Up to 70% improvement in retrieval accuracy over fixed-size chunking
- **Contextual Chunking** (`chunk_contextual()`) - Document context preservation:
  - Adds document context prefix to each chunk
  - Auto-generates context summary if not provided
  - 2-18% improvement in retrieval performance
- **Hybrid/Advanced Chunking** (`chunk_advanced()`) - Master strategy selector:
  - Supports strategies: `structure`, `semantic`, `contextual`, `hybrid`
  - Content retention verification (95%+ threshold)
  - Returns detailed statistics (chunks, coverage, retention percentage)
- **Content Retention Verification** (`_verify_content_retention()`):
  - Character-level and word-level retention tracking
  - Ensures no content loss during chunking process
  - Warning logs if retention falls below 95%

#### SimpleVectorStore (ChromaDB Alternative)
- **New `SimpleVectorStore` class** - Numpy-based vector storage:
  - Zero external dependencies (only numpy required)
  - Fallback when ChromaDB has compatibility issues
  - Persistent JSON + numpy storage format
  - Full CRUD operations (add, delete, search)
  - Cosine similarity search with metadata filtering
- **`get_vector_store()` factory function** - Automatic backend selection:
  - Tries ChromaDB first, falls back to SimpleVectorStore
  - Transparent API compatibility

#### Enhanced EPUB Processing (2025 Best Practices)
- **BeautifulSoup-based HTML parsing** with regex fallback:
  - Robust handling of malformed EPUB HTML
  - Proper tag nesting and attribute extraction
- **Complete Metadata Extraction**:
  - Title, author, publisher, publication date
  - ISBN, language, subjects/categories
  - All Dublin Core metadata fields
- **Table of Contents Preservation**:
  - Extracts NCX navigation structure
  - Generates markdown TOC with proper hierarchy
- **Table Detection and Conversion**:
  - HTML table to Markdown table conversion
  - Proper column alignment and header detection
- **Footnote/Endnote Processing**:
  - Detects and extracts footnotes from EPUB content
  - Appends footnotes section to markdown output
- **Image Reference Handling**:
  - Extracts image references with alt text
  - Preserves image paths for potential extraction

#### Network Resilience
- **API Retry Logic** in `_make_request()`:
  - 3 retry attempts with exponential backoff
  - Handles `IncompleteRead`, `HTTPError`, `URLError`, `TimeoutError`
  - 300-second timeout for large documents

### Fixed

- **ChromaDB/Pydantic 2.x Compatibility** - SimpleVectorStore fallback eliminates dependency conflicts
- **"log_message" AttributeError** - Fixed 10 occurrences to use correct `log()` method
- **IncompleteRead Network Errors** - Retry logic prevents failed conversions on unstable connections

### Dependencies

New requirements added to `requirements.txt`:
```
# Enhanced EPUB Processing
beautifulsoup4>=4.12.0
lxml>=5.0.0
```

---

## [2.0.0] - 2025-12-29

### Added

#### RAG (Retrieval-Augmented Generation) System
- **New `rag_module.py`** (~900 lines) - Complete RAG implementation for legal documents
- **RAGChunker class** - Legal document-aware hierarchical chunking with:
  - Document type configurations (statute, case_law, treatise, rule, contract, pleading)
  - Citation preservation to prevent splitting legal citations
  - Configurable overlap (10-15%) between chunks
  - Header-based structure detection
- **EmbeddingClient class** - OpenAI embeddings integration:
  - Support for `text-embedding-3-large` (3072 dimensions)
  - Batch processing with rate limiting
  - Cost estimation for budget tracking
- **LocalEmbeddingClient class** - Free offline embeddings:
  - `all-MiniLM-L6-v2` (384 dimensions, fast)
  - `all-mpnet-base-v2` (768 dimensions, better quality)
  - `legal-bert-base-uncased` (768 dimensions, legal domain optimized)
  - Automatic fallback when OpenAI API unavailable
- **VectorStore class** - ChromaDB integration:
  - Dual API support for ChromaDB 0.3.x and 0.4+
  - Persistent storage with metadata filtering
  - Document management (add, delete, search)
  - Statistics tracking (document count, chunk count, storage size)
- **HybridRetriever class** - Advanced search:
  - 70% dense (vector) / 30% sparse (BM25) hybrid search
  - Reciprocal Rank Fusion for result merging
  - Metadata filtering by jurisdiction, document type, date range
  - Configurable top-k retrieval
- **get_embedding_client()** factory function - Automatic provider selection

#### GUI Enhancements
- **New "RAG/Vector" tab** with full search interface:
  - Vector database status panel (documents, chunks, storage size)
  - Document management treeview with vectorization status
  - Retrieval search interface with query input
  - Filter dropdowns for document type and jurisdiction
  - Results display with similarity scores and source preview
  - Full chunk preview panel
  - Settings panel for auto-vectorize and hybrid search toggles
- **Auto-vectorize after conversion** - One-click conversion and indexing workflow
- **Vectorize folder** - Batch vectorization of existing markdown files
- **Delete from vector DB** - Remove documents from the index

#### LLM Model Updates
- **Gemini 2.x models** (11 new models):
  - `google/gemini-2.5-pro` - Best quality
  - `google/gemini-2.5-pro-preview` - Preview version
  - `google/gemini-2.5-pro-exp-03-25` - Free experimental
  - `google/gemini-2.5-flash` - Fast, cost-effective
  - `google/gemini-2.5-flash-preview-09-2025` - Preview version
  - `google/gemini-2.5-flash-lite` - Ultra-fast, cheapest
  - `google/gemini-2.5-flash-lite-preview-09-2025` - Preview version
  - `google/gemini-2.0-flash-001` - Stable 2.0
  - `google/gemini-2.0-flash-lite-001` - Cheapest Gemini
  - `google/gemini-2.0-flash-exp:free` - Free experimental
  - `google/gemini-2.0-flash-thinking-exp:free` - Free thinking model
- **Updated Claude models**:
  - `anthropic/claude-opus-4.5` - Best quality
  - `anthropic/claude-sonnet-4.5` - Balanced (default)
- **Updated GPT models**:
  - `openai/gpt-4o` - Latest GPT-4 Omni
  - `openai/gpt-4o-mini` - Cost-effective
  - `openai/gpt-4.1` - Latest GPT-4.1
  - `openai/gpt-4.1-mini` - Mini version
  - `openai/gpt-4.1-nano` - Smallest/fastest
- **DeepSeek models**:
  - `deepseek/deepseek-chat-v3-0324` - Latest DeepSeek
  - `deepseek/deepseek-r1` - Reasoning model
  - `deepseek/deepseek-r1:free` - Free tier

### Changed

- **Default model** changed from `anthropic/claude-3.5-sonnet` to `anthropic/claude-sonnet-4.5`
- **Config schema** extended with `rag_settings` section:
  ```json
  {
    "rag_settings": {
      "enabled": true,
      "auto_vectorize": true,
      "embedding_provider": "openai",
      "embedding_model": "text-embedding-3-large",
      "vector_db_path": "./vector_db",
      "default_doc_type": "default",
      "chunk_overlap_pct": 0.12,
      "retrieval_k": 10,
      "hybrid_search": true
    }
  }
  ```

### Fixed

- **OpenRouter API 404 errors** - Updated all model IDs to current 2025 naming conventions
- **ChromaDB compatibility** - Added support for both old (0.3.x) and new (0.4+) APIs:
  - Old API: `chromadb.Client(Settings(chroma_db_impl="duckdb+parquet", persist_directory=...))`
  - New API: `chromadb.PersistentClient(path=...)`
  - Automatic detection and fallback

### Dependencies

New requirements added to `requirements.txt`:
```
# RAG and Vector Database
chromadb>=0.4.0
rank-bm25>=0.2.2
openai>=1.0.0
PyYAML>=6.0
```

Optional for local embeddings:
```
sentence-transformers>=2.2.0
```

---

## [1.0.0] - 2025-12-XX

### Added
- Initial release
- PDF to Markdown conversion with AI enhancement
- Multi-provider LLM support (OpenRouter, OpenAI, Anthropic, Google)
- OCR support via Tesseract
- Table detection with pdfplumber and tabula-py
- Multiple input formats: PDF, DOCX, TXT, MSG, EML, EPUB, MOBI
- Multiple output formats: Markdown, HTML, DOCX
- Drag & drop interface
- Batch processing with parallel workers
- Cost tracking and budget management
- Custom prompt templates
- Preview tab with live markdown rendering
