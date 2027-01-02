# Windows Built-In OCR Evaluation (`Windows.Media.Ocr` vs Docling + Tesseract)

- **Date:** 2027-01-02
- **Release:** `3.4.0a3` (Phase 6b)
- **Recommendation:** **Keep Docling + Tesseract as the Windows 11 default. Do not enable or ship `Windows.Media.Ocr` as a default or opt-in engine at this time.**

## Executive Summary

We benchmarked Windows' built-in WinRT OCR engine (`Windows.Media.Ocr.OcrEngine` via the PyWinRT `winrt-*` packages) directly against the current Windows default (**Docling + Tesseract CLI**) on the repository's synthetic scan corpus — **19 synthetic fixtures (42 pages total)** covering standard scans, two-column consults, rotated/skewed scans, low-contrast noisy faxes, multi-page TIFFs, broken-ToUnicode digit scans, a scanned clinical laboratory table, and multi-page Bates-stamped legal/medical productions (including unstamped record-field controls with MRN/Order/Accession numbers).

Both engines ran inside the exact same **Docling Tier 1 pipeline** (Heron layout + TableFormer accurate + deterministic preprocessing + `doc2md.engine.trust` Bates validation) on a Windows 10.0.26100 (`windows-latest` / Windows Server 2025, same WinRT 24H2 kernel family as Windows 11 24H2) runner under the **16 GB memory profile** (`DOC2MD_MEMORY_GB=16`, single worker).

### Headline Metrics

| Metric | Docling + Tesseract *(current default)* | Docling + `Windows.Media.Ocr` (`winrt`) | Winner |
| --- | ---: | ---: | --- |
| **Mean Character Error Rate (CER)** | `0.0601` (6.01%) | `0.0529` (5.29%) | WinRT *(driven by 1 fax fixture)* |
| **Mean Digit Error Rate (DER)** | **`0.0024` (0.24%)** | `0.0454` (4.54%) | **Tesseract (19× lower DER)** |
| **Bates Stamps Found / Expected** | **`24 / 25` (96.0%)** | `14 / 25` (56.0%) | **Tesseract** |
| **Bates Dropped (Flagged)** | **`1` (`1` flagged)** | `7` (`2` flagged) | **Tesseract** |
| **Wrong Bates Labels *(hard gate: must be 0)*** | **`0`** | **`4` (FAIL)** | **Tesseract** |
| **Lab Table Structure F1 (`scan_lab_report_pdf`)** | `0.9444` (DER `0.0000`) | `0.9577` (DER `0.0125`) | Mixed *(Tesseract 0% digit error)* |
| **Total Wall Time (42 pages)** | `92.77 s` (`0.45 pages/s`) | **`60.19 s` (`0.70 pages/s`)** | **WinRT (1.54× faster)** |
| **Peak RSS (16 GB profile)** | **`1,585.2 MB`** | `2,038.9 MB` (+453.7 MB) | **Tesseract** |
| **Process Peak Working Set** | **`2,338.2 MB`** | `2,647.9 MB` (+309.7 MB) | **Tesseract** |
| **Outbound Network Attempts** | **`0`** | **`0`** | Tie (both strictly offline) |

**Bottom line:** While `Windows.Media.Ocr` is ~1.54× faster in-process and substantially better on very faint low-contrast faxes (`scan_fax_pdf`), it **fails the hard zero-wrong-Bates-label safety gate** (4 wrong Bates labels vs Tesseract's 0), drops 7 of 25 expected Bates stamps (including all 5/5 in `bates_shared_footers_scan`), has a **19× higher Digit Error Rate** (4.54% vs 0.24%, including numeric lab errors), and consumes **+310–454 MB more RAM** per worker. For legal and medical records where wrong Bates labels and misread dosages/lab digits are unacceptable, **Docling + Tesseract remains the clear winner**.

---

## Methodology & Reproducibility

- **Harness:** [`scripts/eval_windows_ocr.py`](../../scripts/eval_windows_ocr.py)
- **Raw synthetic results:** [`docs/review/windows-ocr-eval.json`](windows-ocr-eval.json) *(synthetic fixtures only; exact JSON emitted by `--json` on the runner below)*
- **Runner environment:** Windows Server 2025 (`10.0.26100`), Python `3.12.10` (64-bit), `DOC2MD_MEMORY_GB=16`, `docling-slim`, pinned Heron layout + TableFormer models, Tesseract CLI (`eng` + OSD), PyWinRT (`winrt-Windows.Media.Ocr`, `winrt-Windows.Graphics.Imaging`, `winrt-Windows.Globalization`, `winrt-Windows.Security.Cryptography`, `winrt-Windows.Storage.Streams`).
- **WinRT local recognizer:** `OcrEngine.available_recognizer_languages = ["en-US"]`, `max_image_dimension = 10000`.
- **Apples-to-apples integration:** To isolate OCR recognition quality from layout differences, `Windows.Media.Ocr` was plugged directly into Docling's `StandardPdfPipeline` as a `BaseOcrModel` subclass emitting word-level `TextCell` bounding boxes (identical to `TesseractOcrCliModel`), passing through the exact same preprocessing, Heron layout, TableFormer, and `doc2md.engine.trust` Bates validation stages.
- **Metrics:**
  - **CER:** Normalized Levenshtein edit distance on lowercase, Markdown-stripped body text divided by reference character length.
  - **DER:** Levenshtein edit distance on extracted digit sequences (`0-9`) divided by reference digit count.
  - **Bates accounting:** Per-page comparison of validated `page.bates` labels against ground truth — exact match (`found`), omitted (`dropped`, tracking whether `needs_review` or `bates_range_incomplete` flagged it), and any mismatched or false-positive label (`wrong`, hard requirement: `0`).

---

## Offline & Privacy Verification

- **WinRT local-only architecture:** `Windows.Media.Ocr.OcrEngine` executes on-device using the local Windows OCR language packs installed under Windows (`OcrEngine.available_recognizer_languages` reported `["en-US"]` locally on the runner). It has no cloud endpoint, accepts only in-memory `SoftwareBitmap` objects (`GRAY8` / `BGRA8`), and requires no account or network access.
- **Python socket guard (and its scope):** `scripts/eval_windows_ocr.py` sets all 7 telemetry-off environment variables (`ORT_DISABLE_TELEMETRY=1`, `HF_HUB_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1`, `HF_HUB_DISABLE_UPDATE_CHECK=1`, `TRANSFORMERS_OFFLINE=1`, `DO_NOT_TRACK=1`, `OTEL_SDK_DISABLED=true`) and patches `socket.socket.connect` / `connect_ex` to block and record non-loopback Python socket attempts across the entire 19-fixture run. Both `tesseract` and `winrt` recorded **`0` Python outbound socket attempts**. **Scope caveat:** this Python-level guard cannot observe native OS sockets opened inside `tesseract.exe` or native WinRT (`Windows.Media.Ocr`) DLLs; full OS-level offline proof requires running on an air-gapped PC or under Windows Firewall outbound-deny rules.

---

## Per-Fixture Results (19 Synthetic Fixtures, 42 Pages)

| Fixture | Category | Pages | CER (Tess → WinRT) | DER (Tess → WinRT) | Recall (T → W) | Bates Found/Exp (T → W) | Wrong Bates (T / W) | Time (T → W) |
| --- | --- | ---: | --- | --- | --- | --- | :---: | --- |
| `scan_pdf` | scan | 1 | `0.0000` → `0.0000` | — → — | `1.000` → `1.000` | — | 0 / 0 | `11.39s` → `2.06s` |
| `scan_bates_pdf` | bates | 1 | `0.0000` → `0.0333` | `0.0000` → `0.1364` | `1.000` → `0.973` | `1/1` → `0/1` | 0 / 0 | `2.86s` → `1.75s` |
| `tiff_bates` | bates | 1 | `0.0000` → `0.0331` | `0.0000` → `0.1364` | `1.000` → `0.972` | `1/1` → `1/1` | 0 / 0 | `2.48s` → `1.59s` |
| `scan_blank_back_pdf` | scan | 2 | `0.1290` → `0.1290` | — → — | `1.000` → `1.000` | — | 0 / 0 | `3.81s` → `2.95s` |
| `mixed_pdf` | scan | 3 | `0.0503` → `0.0503` | — → — | `1.000` → `1.000` | — | 0 / 0 | `2.89s` → `1.61s` |
| `bad_digits_pdf` | lab | 1 | `0.0000` → `0.0000` | `0.0000` → `0.0000` | `1.000` → `1.000` | — | 0 / 0 | `2.02s` → `1.31s` |
| `scan_standard_pdf` | scan | 1 | `0.0000` → `0.0000` | `0.0000` → `0.0000` | `1.000` → `1.000` | — | 0 / 0 | `2.98s` → `1.56s` |
| `scan_twocol_consult_pdf` | bates | 1 | `0.0000` → `0.0047` | `0.0000` → `0.0000` | `1.000` → `1.000` | `1/1` → `1/1` | 0 / 0 | `4.05s` → `1.86s` |
| `scan_rotated_90_pdf` | scan | 1 | `0.0116` → `0.0000` | — → — | `0.962` → `1.000` | — | 0 / 0 | `2.30s` → `1.59s` |
| `scan_skewed_pdf` | scan | 1 | `0.0000` → `0.0000` | `0.0000` → `0.0000` | `1.000` → `1.000` | — | 0 / 0 | `3.45s` → `2.33s` |
| `scan_fax_pdf` | scan | 1 | `0.3486` → `0.0000` | — → — | `0.652` → `1.000` | — | 0 / 0 | `3.14s` → `2.20s` |
| `multipage_tiff` | scan | 2 | `0.0315` → `0.0315` | `0.0000` → `0.0000` | `1.000` → `1.000` | — | 0 / 0 | `2.92s` → `2.44s` |
| `scan_lab_report_pdf` | lab | 1 | `0.1421` → `0.1624` | **`0.0000`** → `0.0125` | `0.974` → `0.961` | `1/1` → `1/1` | 0 / 0 | `4.39s` → `3.77s` |
| `bates_shared_footers_scan` | bates | 5 | `0.0285` → `0.0585` | **`0.0000`** → `0.1856` | `1.000` → `0.968` | **`5/5`** → **`0/5`** | 0 / 0 | `8.66s` → `6.58s` |
| `bates_prefix_abc_scan` | bates | 4 | `0.0261` → `0.0240` | `0.0000` → `0.0000` | `0.989` → `1.000` | `3/4` *(1 flagged)* → `4/4` | 0 / 0 | `6.78s` → `5.28s` |
| `bates_prefix_def_scan` | bates | 4 | `0.0316` → `0.0237` | `0.0000` → `0.0000` | `1.000` → `1.000` | **`4/4`** → **`0/4`** | **0 / 4** | `6.78s` → `5.17s` |
| `bates_prefix_smith_scan` | bates | 4 | `0.0229` → `0.0229` | `0.0000` → `0.0000` | `1.000` → `1.000` | `4/4` → `4/4` | 0 / 0 | `6.92s` → `5.16s` |
| `bates_record_fields_stamped` | bates | 4 | `0.1548` → `0.2127` | `0.0156` → `0.0938` | `0.938` → `0.955` | `4/4` → `3/4` *(1 flagged)* | 0 / 0 | `7.17s` → `5.28s` |
| `bates_record_fields_unstamped` | bates | 4 | `0.1655` → `0.2187` | `0.0179` → `0.0714` | `0.933` → `0.962` | — | 0 / 0 | `7.05s` → `5.17s` |

*(Note: `scan_pdf` includes one-time Docling model cold-load overhead on the first fixture of the Tesseract run; steady-state per-page time is ~1.7–2.2 s/page for Tesseract vs ~1.3–1.6 s/page for WinRT.)*

---

## Detailed Failure Analysis

1. **4 wrong Bates labels on `bates_prefix_def_scan` (`DEF_00000041`–`DEF_00000044`):**
   `Windows.Media.Ocr` achieves `0.0000` DER on this fixture (all digits are recognized), yet all 4 validated Bates labels are **wrong** because `Windows.Media.Ocr` drops/splits the underscore `_` in `DEF_00000041`, emitting `DEF` and `00000041` as separate words or omitting `_` so the validated sequence becomes `DEF00000041`–`DEF00000044` instead of `DEF_00000041`–`DEF_00000044`. Because the altered sequence is still monotonically increasing across all 4 pages, it passes sequence validation silently with the wrong prefix punctuation. Tesseract preserved the underscore and achieved **4/4 exact matches, 0 wrong labels**.
2. **Severe Bates and digit loss on shared footers & small margin text (`bates_shared_footers_scan`, `scan_bates_pdf`, `tiff_bates`, `bates_record_fields_*`):**
   On 9–10 pt margin headers and shared footers, `Windows.Media.Ocr` dropped or misread digits at 7%–19% DER (`0.1856` on `bates_shared_footers_scan`, `0.1364` on `scan_bates_pdf` and `tiff_bates`, `0.0938` on `bates_record_fields_stamped`). In `bates_shared_footers_scan`, it missed **all 5/5** Bates stamps (`0/5` vs Tesseract's `5/5`). On `scan_lab_report_pdf`, WinRT had `0.0125` DER vs Tesseract's `0.0000` DER (perfect clinical digits).
3. **Where `Windows.Media.Ocr` did outperform Tesseract:**
   - **Very low-contrast gray faxes (`scan_fax_pdf`):** `0.0000` CER / `1.000` recall vs Tesseract's `0.3486` CER / `0.652` recall.
   - **Single-page `ABC0000041` header (`bates_prefix_abc_scan`):** `4/4` vs Tesseract's `3/4` (where Tesseract dropped page 1 and safely flagged `bates_range_incomplete=True`).
   - **Speed:** 1.54× faster overall (`60.19 s` vs `92.77 s`) by avoiding per-page `tesseract.exe` process spawn.
4. **Memory on the 16 GB profile:**
   `Windows.Media.Ocr` runs in-process and kept WinRT OCR native models resident alongside PyTorch/Docling, raising Peak RSS from `1,585.2 MB` to `2,038.9 MB` (+454 MB) and Peak Working Set from `2,338.2 MB` to `2,647.9 MB` (+310 MB). Both stay within the 10 GB cap for 2 Docling workers on 16 GB Windows PCs, though Tesseract leaves more headroom.

---

## Recommendation

1. **Keep Docling + Tesseract as the sole Windows 11 OCR backend (no default change, no opt-in engine shipped in 3.4.0a3).**
   - `Windows.Media.Ocr` did **not** clearly win: it failed the hard `0 wrong Bates labels` gate (4 wrong labels), lost 40% of expected Bates stamps, had 19× higher digit error rate, and used more memory.
2. **Preserve `scripts/eval_windows_ocr.py` for future re-evaluation** if Microsoft ships an updated Windows OCR model or if a future phase considers a narrow fax-only fallback (strictly excluding Bates stamp extraction unless validated with zero wrong labels).
3. **Manual firm-PC verification:** No Windows OCR setting is exposed to staff; the firm-PC check should verify Docling + UB-Mannheim Tesseract on synthetic scans and confirm all Bates and lab fixtures convert accurately.
