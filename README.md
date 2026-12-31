# PDF-MD Converter

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**Version 2.4.3 · Internal firm use only.** Convert PDF, DOCX, TXT, MSG, EML, EPUB and MOBI documents to Markdown on this computer.

## Local processing

AI starts off. Ordinary conversion and local OCR require no provider, key or network connection. Install Tesseract for scans. A partial result lists unreadable PDF pages for review. Keep the originals.

For optional AI, run a trusted local inference server with remote forwarding disabled. In Settings enter its OpenAI-compatible base URL (for example `http://127.0.0.1:11434/v1`), the exact installed model ID and whether that model accepts images. Confirm in Settings that the runtime processes everything on this computer, save, then enable AI on the Convert screen. Changing the URL clears that confirmation. The app accepts only loopback addresses, bypasses environment proxies and rejects redirects. It rejects cloud-tagged names and checks Ollama’s `/api/show` metadata before listing a configured model and again before sending text or images. Ollama on port 11434 must answer this check. Other ports can host compatible servers without that API.

**A loopback address cannot prove local processing.** The app cannot detect a proxy, SSH tunnel or runtime that forwards requests while claiming to be local. Never connect one. If you cannot verify the runtime, leave AI off.

AI enhancement supports PDF and EPUB. Force OCR is PDF-only. With AI off, it uses local Tesseract. With AI on, it sends page images to the selected vision model and falls back to Tesseract if vision fails. Check the destination before selecting a file.

Cloud integrations are disabled unless the process environment explicitly sets `DOC2MD_ALLOW_CLOUD` to `1`. No shipped launcher or setting enables them. Keep this variable unset for firm documents. With the gate open, a selected cloud provider can receive extracted text, page images or, for DataLabs, an entire PDF. The optional desktop OpenAI embedding client uses the same gate.

## Installation

Use Python 3.12. On macOS with Homebrew Python 3.12 installed, run `./start_mac.sh`. It creates a separate environment on first launch. To run from source on other systems or in an existing checkout, use the following commands.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python app.py
```

On Windows, activate with `.venv\Scripts\activate`. Open `http://127.0.0.1:5005/`. The legacy desktop command `python pdf_to_markdown.py` also requires Python's Tk extension. Optional Tika parsing uses an already running server at `127.0.0.1:9998`.

Direct launches store settings, logs and jobs in the source directory unless `DOC2MD_DATA_DIR` specifies another directory. Keep this directory private and outside synced folders. The web UI displays whether a key is saved. Saved keys are stored in the local settings file.

## Usage Examples

### Legacy desktop mode

```bash
python pdf_to_markdown.py
```

Drag files into the desktop app or browse to select them. Configure the local endpoint, model and acknowledgement in web Settings before launching the desktop app. Desktop reruns create numbered files such as `report (2).md` unless **Skip Existing** is selected.

### Batch Processing (CLI)

```bash
python batch_convert.py ./pdfs --recursive --output ./markdown --workers 4
```

Without `--output`, results go under `<input_dir>/markdown/`. Recursive conversion preserves relative folders and ignores the output tree. Existing destinations are skipped with a message. Conflicting planned names and aliases to input files stop the batch before conversion. Use `--dry-run` to inspect the plan. Safe publication requires a destination filesystem that supports hard links.

### Supported Input Formats

| Format | Extension | Notes |
|--------|-----------|-------|
| PDF | `.pdf` | Native text + OCR for scanned |
| Word | `.docx` | Preserves paragraphs, headings and tables |
| Plain Text | `.txt` | Direct conversion |
| Email | `.msg`, `.eml` | Extracts headers and message body |
| eBook | `.epub`, `.mobi` | Chapter-aware conversion |

### Output Sample

Given a legal PDF, the converter produces clean Markdown:

```markdown
[[PAGE_START: 1]]

# Motion for Summary Judgment

## I. Statement of Facts

The plaintiff filed the original complaint on **January 15, 2024**...

> "The duty of care requires that the defendant exercise reasonable
> diligence in maintaining the property." *Smith v. Jones*, 123 F.3d 456 (2024)

## II. Legal Standard

Summary judgment is appropriate when there is no genuine dispute
as to any material fact.[^1]

[^1]: Fed. R. Civ. P. 56(a).

[[PAGE_START: 2]]
```

### DOCX Conversion

Word documents preserve headings, tables, and formatting:

```markdown
# Employment Agreement

## 1. Parties

This Employment Agreement ("Agreement") is entered into between
**Acme Corporation** ("Employer") and **Jane Doe** ("Employee").

## 2. Term

| Provision       | Detail              |
|-----------------|---------------------|
| Start Date      | March 1, 2025       |
| Initial Term    | 2 years             |
| Renewal         | Automatic, annually |
```

### Email Conversion (MSG/EML)

Emails are converted with metadata headers and attachment listings:

```markdown
# Re: Discovery Response — Smith v. Jones

| Field   | Value                              |
|---------|------------------------------------|
| From    | opposing.counsel@lawfirm.com       |
| To      | andrew@lmdslaw.com                 |
| Date    | January 15, 2025 3:42 PM           |
| Subject | Re: Discovery Response — Smith v. Jones |

Please find attached our responses to Interrogatories 1-15.
We object to Request No. 12 on grounds of attorney-client privilege.

**Attachments:** discovery_responses.pdf, privilege_log.xlsx
```

### EPUB Conversion

eBooks are converted with table of contents and chapter structure:

```markdown
# The Law of Contracts (5th Edition)

## Table of Contents

1. [Formation of Contracts](#ch1)
2. [Consideration](#ch2)
3. [Capacity and Legality](#ch3)

---

## Chapter 1: Formation of Contracts

### 1.1 Offer and Acceptance

An offer is a manifestation of willingness to enter into a bargain...

> "An acceptance must be the mirror image of the offer."
> *Restatement (Second) of Contracts § 59*
```

### Scanned PDF with OCR

For scanned documents, OCR extracts text with page markers:

```markdown
[[PAGE_START: 1]]

# DEPOSITION TRANSCRIPT

**Case:** Martinez v. City Hospital
**Witness:** Dr. Robert Chen, M.D.
**Date:** February 3, 2025

Q: Doctor, can you state your qualifications?
A: I am board-certified in emergency medicine with 15 years
of experience at City Hospital...

[[PAGE_START: 2]]
```

### macOS Launcher Notes

The macOS launcher (`start_mac.sh`, and the `Doc-2-Markdown.app` bundle built from it) stores its Python virtual environment and runtime data in `~/Library/Application Support/Doc-2-Markdown/` — not inside the app bundle. This lets the launcher work the same way whether you run it from a source checkout, from `/Applications`, or directly from a mounted `.dmg` (whose filesystem is read-only).

The launcher uses a dedicated Python 3.12 environment in that directory. Deleting the whole directory also removes settings, results and checkpoints.

The web UI listens on **port 5005** by default. Port 5000 is avoided because recent macOS versions bind it to AirPlay Receiver (via Control Center), which will return HTTP 403 to any other listener. Override with the `DOC2MD_PORT` environment variable if needed:

```bash
DOC2MD_PORT=8080 ./start_mac.sh
```

### Resuming an Interrupted Conversion

The web app gives each upload a new job ID and an isolated folder under `jobs/`. Re-uploading the same document can reuse completed text-enhancement chunks if the input, model, endpoint, prompt and converter version match. Vision and whole-PDF processing do not resume. Outputs and interrupted checkpoints contain document content. The web app restores job history at startup and removes jobs older than seven days by default. Change the retention period in Settings (1–365 days). Download results you want to keep. Delete a job or choose **Delete all finished jobs** to remove saved results and checkpoints immediately. Active jobs and downloaded copies are unaffected. Older outputs without saved metadata appear with a recovered filename.

Use a private, single-user computer. Anyone with access to the loopback server can load the page and obtain the session token, including another local OS user.

The served page supplies a per-launch token through a meta element. API clients must send it in the `X-Session-Token` header for protected routes. `POST /api/convert` returns a queued job ID. Poll `GET /api/convert/status/<job_id>` and download complete or partial results with `GET /api/download?job_id=<job_id>`. `GET /api/jobs` lists current and retained jobs without their document text. `DELETE /api/jobs/<job_id>` removes an inactive job and its files. `DELETE /api/jobs` removes all inactive jobs.

### Docker Usage

```bash
docker build -t pdf-md-converter .
docker run --network none -v "$PWD/input:/input:ro" -v "$PWD/output:/output" pdf-md-converter
```

## License

This build is for internal firm use only. PyMuPDF and pymupdf4llm are AGPL-3.0 dependencies. The project source license is in [LICENSE](LICENSE).

## Contributing

Contributions welcome! Please open an issue or submit a pull request.

## Acknowledgments

Built with assistance from Claude (Anthropic) for code optimization and legal document processing patterns.
