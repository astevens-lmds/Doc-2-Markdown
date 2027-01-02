# PDF-MD Converter

[![Python 3.11–3.13](https://img.shields.io/badge/python-3.11%E2%80%933.13-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**Version 3.4.0a3 · Internal firm use only.** Convert PDF, DOCX, TIFF (multi-page), JPG, PNG, TXT, MSG, EML, EPUB and MOBI documents to Markdown locally on macOS or Windows 11.

## Getting started on Windows 11

Target OS: **Windows 11 (64-bit)**. Everything runs strictly on this PC (`127.0.0.1` only) with zero cloud uploads and telemetry disabled.

### 1. Install (per-user, no administrator rights required)

1. Run **`Doc-2-Markdown-3.4.0a3-win64-setup.exe`** (built with Inno Setup 6; installs per-user to `%LOCALAPPDATA%\Programs\Doc-2-Markdown` and adds Start Menu shortcuts — the destination page is locked so setup cannot accidentally target `%LOCALAPPDATA%\Doc-2-Markdown` or an exports folder, and `/DIR=` overrides pointing into, inside, or above `%LOCALAPPDATA%\Doc-2-Markdown` or `DOC2MD_DATA_DIR` are refused).
2. **Windows Defender SmartScreen (unsigned installer):** Because the installer is currently unsigned, Windows SmartScreen will display *"Windows protected your PC"* on first run. Click **More info**, then click **Run anyway** once.
3. **IT allow-listing:** Firm IT can verify the accompanying `.sha256` checksum file and allow-list the installer hash or `%LOCALAPPDATA%\Programs\Doc-2-Markdown` in Defender / AppLocker / WDAC policy so staff do not see SmartScreen prompts.
4. **Local prerequisites check (no silent downloads):** During setup, the installer checks whether **Python 3.12 (64-bit)**, **Microsoft Edge WebView2 Runtime**, and **Tesseract OCR** are present. Nothing is downloaded silently or without your consent. If any prerequisite is missing, the wizard explains why it is used and offers unchecked opt-in boxes to open the official installer pages:
   - **Microsoft Edge WebView2 Runtime** (optional — displays Doc-2-Markdown in a native Windows window; if skipped, the app opens in your default browser): `https://go.microsoft.com/fwlink/p/?LinkId=2124703`
   - **UB-Mannheim Tesseract OCR** (local OCR for scanned PDFs; choose English and Orientation/OSD data): `https://github.com/UB-Mannheim/tesseract/wiki`
   - **Python 3.12 (64-bit)** (required for the isolated local environment): `https://www.python.org/downloads/windows/`
5. **Optional Docling OCR models:** On the final installer screen you may optionally check *"Download local Docling OCR and table models (~384 MB)"* to run `doc2md models download` (pinned public weights only, verified by SHA-256). Note that on a fresh install this step first creates the isolated Python 3.12 environment from PyPI (see step 2 below) before fetching the ~384 MB model weights. Leave it unchecked for completely offline installs and use `doc2md models download --from <folder>` later.

### 2. First run and daily use

- **Start Menu or double-click:** Open **Doc-2-Markdown** from the Start Menu, or double-click **`Doc2MD.cmd`** inside `%LOCALAPPDATA%\Programs\Doc-2-Markdown` (or a source checkout).
- **First launch requires internet access to PyPI (1+ GB):** On first launch (and once after upgrades when package definitions change), `Doc2MD.cmd` / `start_windows.ps1` creates an isolated Python 3.12 virtual environment (`.venv-3.12` inside the program folder when installed, or `%LOCALAPPDATA%\Doc-2-Markdown-Runtime\.venv-3.12` from a checkout) and runs `pip install` to download Python dependencies (PyTorch, Docling, PyMuPDF, Flask, pywebview — typically **over 1 GB** from `pypi.org` / `files.pythonhosted.org`). On corporate networks behind a proxy or SSL-inspecting firewall, IT may need to configure `HTTPS_PROXY` / `PIP_CERT` or supply an internal wheelhouse via `PIP_INDEX_URL` / `PIP_FIND_LINKS` (`--no-index` for air-gapped installs). Once the environment is created, subsequent launches and all document conversions make zero network calls. The launcher sets all telemetry-off environment variables (`ORT_DISABLE_TELEMETRY=1`, `HF_HUB_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1`, `HF_HUB_DISABLE_UPDATE_CHECK=1`, `TRANSFORMERS_OFFLINE=1`, `DO_NOT_TRACK=1`, `OTEL_SDK_DISABLED=true`; never sets `DOC2MD_ALLOW_CLOUD`), and starts `doc2md app`.
- `doc2md app` binds to **`127.0.0.1` only** and opens a native Edge WebView2 window via `pywebview` (`gui="edgechromium"`). It never falls back to the legacy IE/MSHTML engine: if Edge WebView2 Runtime is missing, `pywebview` cannot use `edgechromium`, or WebView2 fails to initialize (avoiding a blank window), it prints a short message and opens your default web browser automatically. You can always force browser mode with **`doc2md app --browser`** or Start Menu → **Doc-2-Markdown (Browser Mode)**.
- **Show in Explorer** selects verified conversion outputs or allowed files in File Explorer (including paths containing commas).
- **Uninstall:** Use **Settings → Apps → Installed apps → Doc-2-Markdown** or Start Menu → **Uninstall Doc-2-Markdown**. Uninstalling removes only the installed application files, `.venv-3.12`, caches, and Start Menu shortcuts (never wiping an entire folder wholesale if anything else is present) — your private data in `%LOCALAPPDATA%\Doc-2-Markdown` and all exported Markdown files stay untouched.

### 3. WebView2 privacy, diagnostics, and IT policies

- **What Doc-2-Markdown sets automatically:** The native window runs with `private_mode=True` (ephemeral per-run `%TEMP%` WebView2 profile deleted on clean exit), `ALLOW_FILE_URLS=False` (omits `--allow-file-access-from-files`), `debug=False` (disables devtools and context menus), and sets Microsoft's documented `CoreWebView2Settings.IsReputationCheckingRequired = False` on load to disable WebView2 SmartScreen URL reputation lookups for `127.0.0.1`.
- **What `pywebview` cannot configure:** `pywebview` 6.2.1 constructs WebView2 via `CoreWebView2CreationProperties`, which does not expose Microsoft's `CoreWebView2EnvironmentOptions.IsCustomCrashReportingEnabled` property. If a renderer crashes, WebView2's Crashpad handler may write a local minidump under the temp profile, and OS policy governs whether Windows/WebView2 diagnostic data or crash reports are uploaded.
- **Confirmed Windows / Edge Group Policy and registry controls for IT:**
  - *Windows Diagnostic Data* (governs WebView2 optional diagnostic data): GPO **Computer Configuration → Administrative Templates → Windows Components → Data Collection and Preview Builds → Allow diagnostic data**, or registry `HKLM\SOFTWARE\Policies\Microsoft\Windows\DataCollection\AllowTelemetry` (`REG_DWORD`: `0` = Security/Off on Enterprise, `1` = Required only); also confirm *Settings → Privacy & security → Diagnostics & feedback → Send optional diagnostic data* is **Off**.
  - *Microsoft Edge Diagnostic Data policy:* `HKLM\SOFTWARE\Policies\Microsoft\Edge\DiagnosticData` (`REG_DWORD`: `0`).
  - *Windows Error Reporting (crash dump uploads):* GPO **Computer Configuration → Administrative Templates → Windows Components → Windows Error Reporting → Disable Windows Error Reporting**, or `HKLM\SOFTWARE\Policies\Microsoft\Windows\Windows Error Reporting\Disabled` (`REG_DWORD`: `1`).
  - *Browser-only option:* Use Start Menu → **Doc-2-Markdown (Browser Mode)** (`doc2md app --browser`) to bypass WebView2 completely.

### 4. Where Windows data lives

- **Program files:** `%LOCALAPPDATA%\Programs\Doc-2-Markdown` (removed on uninstall).
- **Private user data (settings, jobs, logs, checkpoints):** `%LOCALAPPDATA%\Doc-2-Markdown` (override with `DOC2MD_DATA_DIR`).
- **Local Docling models:** `%LOCALAPPDATA%\Doc-2-Markdown\models\docling` (override independently with `DOC2MD_MODELS_DIR`).
- **Important ACL rule:** Neither the installer nor the launcher pre-creates `%LOCALAPPDATA%\Doc-2-Markdown` or its subfolders. `doc2md` creates those folders itself on first write with owner-only NTFS permissions and refuses pre-created folders with inherited permissions. Keep private storage on local NTFS.

### 5. Developer / command-line setup on Windows 11

From a checkout, install 64-bit Python 3.12 and Tesseract OCR with English and orientation data. Add the Tesseract installation folder to PATH (or double-click `Doc2MD.cmd`). In PowerShell run

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[app]"
tesseract --version
.\.venv\Scripts\doc2md models download
.\.venv\Scripts\doc2md app           # native Edge WebView2 window (or add --browser)
```

The model download is a one-time network operation for public weights. For offline setup use the verified model bundle described below. Run `doc2md convert`, `batch`, or `doc2md-mcp.exe` from the same `Scripts` folder. To build the unsigned installer locally with Inno Setup 6 (`ISCC.exe`), run `.\windows\build_windows_installer.ps1` (Inno Setup is used instead of a frozen bundle so worker processes and the isolated Python 3.12 environment match the macOS launcher and stay small and easy to audit). Docling + Tesseract remains the Windows OCR default; see [docs/review/windows-ocr-eval.md](docs/review/windows-ocr-eval.md) for the offline comparison against `Windows.Media.Ocr`.

Use trusted local inputs and outputs. Windows directory pins block renaming, reparse points including junctions are refused, and publishing uses a non-replacing rename. Close editors holding an output open if Windows refuses a move. Existing backups stay in place. Windows flushes checkpoint files before rename but lacks the POSIX directory fsync used here. Crash recovery tests cover process termination, not power loss.

Published files, volume sets and newly created output directories inherit the destination folder's Windows permissions. Choose a destination restricted to the intended readers. Stages, private review copies, job data and single-file backups in `.doc2md-replaced` remain owner-only. If a scanner blocks an overwrite, Doc-2-Markdown tries to restore the previous file or volume set without replacing any new arrival. If restoration fails, the error names the saved copy.

Extended-length paths are used for Win32 file operations. For long paths throughout Python and third-party readers, enable Win32 long paths on the workstation. Device names, alternate data streams, trailing dots and trailing spaces are refused.

For Claude Desktop on Windows, edit `%APPDATA%\Claude\claude_desktop_config.json` with your actual absolute paths. Separate Windows roots with a semicolon. For example

```json
{
  "mcpServers": {
    "doc2md": {
      "command": "C:\\Tools\\Doc-2-Markdown\\.venv\\Scripts\\doc2md-mcp.exe",
      "env": { "DOC2MD_ALLOWED_ROOTS": "C:\\Demo\\Inputs;C:\\Demo\\Outputs", "DOC2MD_WRITE_ROOTS": "C:\\Demo\\Outputs" }
    }
  }
}
```

## Getting started on macOS (for attorneys, paralegals & staff)

No terminal knowledge is required. Everything runs locally on your Mac with zero cloud uploads.

### 1. Open Doc-2-Markdown
- **In Finder (easiest):** Double-click **`Doc2MD.command`** inside the Doc-2-Markdown folder. It sets up its local environment on first run and opens the app window automatically.
- **From Terminal:** Run `doc2md app` (opens a native macOS window if `pywebview` is installed via `pip install 'lmds-doc2md[app]'`, or opens your default web browser). Use `doc2md app --browser` if you prefer Safari/Chrome.

### 2. Convert files or folders
1. **Drop files or an entire folder** onto the large drop zone (or click **Choose files…** / **Choose folder…**).
2. **Check the preflight card:** See page count, whether the record looks digital or scanned, estimated time, and volume advice before starting.
3. **Pick a preset:**
   - **Fast** *(default)* — reads embedded text and runs local OCR only on scanned pages.
   - **Accurate** — runs local OCR on every PDF page for faxes, degraded scans, or broken text layers.
4. Click **Convert now** (or press **Enter**). Watch per-page progress with **Cancel** and **Resume** always visible.
5. When finished, use **Review** to inspect the original PDF page side-by-side next to the Markdown, filter to **Needs review** pages, **Re-run this page** (with Job default, Text layer, or Force OCR) for single-file Markdown PDF jobs, **Copy Markdown**, **Open in Finder**, **Download**, or **Download all (.zip)**. Any incomplete file stays clearly marked and named `.partial.md`.

### 3. Large records (1,000–5,000 pages) & 16 GB Macs
- **Convert directly from disk without uploading:** Add your case folder in **Settings → Allowed input folders**, then paste its path (**⌘V**) into *Convert a file or folder on this Mac*.
- **Split long records into volumes:** Open **Advanced options** and set **Pages per volume** to `500` (creating an indexed `.volumes.zip` with Bates ranges).
- **Tips for 16 GB Macs:** Doc-2-Markdown keeps memory usage low by running batch files sequentially through a shared worker budget, streaming one review page at a time, and capping preview caches. For very large scanned records on a 16 GB Mac, expect conversions to take longer; open **Advanced options** and check **Use less memory** (uses fewer concurrent OCR workers), split into 500-page volumes, and close heavy apps while converting.

### Keyboard shortcuts
- **⌘O** — Choose files
- **⌘V** — Paste a local file or folder path
- **Enter** — Start converting staged files
- **Esc** — Close the Review window (**←** / **→** move between pages)

## Local processing

AI starts off. Ordinary conversion and local OCR require no provider, key or network connection. Install Tesseract for scans. A partial result lists unreadable PDF pages for review. Keep the originals.

For optional AI, run a trusted local inference server with remote forwarding disabled. In Settings enter its OpenAI-compatible base URL (for example `http://127.0.0.1:11434/v1`), the exact installed model ID and whether that model accepts images. Confirm in Settings that the runtime processes everything on this computer, save, then enable AI on the Convert screen. Changing the URL clears that confirmation. The app accepts only loopback addresses, bypasses environment proxies and rejects redirects. It rejects cloud-tagged names and checks Ollama’s `/api/show` metadata before listing a configured model and again before sending text or images. Ollama on port 11434 must answer this check. Other ports can host compatible servers without that API.

**A loopback address cannot prove local processing.** The app cannot detect a proxy, SSH tunnel or runtime that forwards requests while claiming to be local. Never connect one. If you cannot verify the runtime, leave AI off.

AI enhancement supports PDF and EPUB. Force OCR is PDF-only. With AI off, it uses local Tesseract. With AI on, it sends page images to the selected vision model and falls back to Tesseract if vision fails. Check the destination before selecting a file.

PDF conversion loads ONNX Runtime (through PyMuPDF's layout engine; ChromaDB loads it for RAG). On macOS, ONNX Runtime 1.32 turns on Microsoft telemetry by default. The `doc2md` package, the CLI, every compatibility shim, `start_mac.sh` and the Docker image set `ORT_DISABLE_TELEMETRY=1` before anything can load it, and a caller cannot re-enable it. A program that loaded ONNX Runtime before importing `doc2md` must set the variable itself before that import. For the same reason every entry point sets `HF_HUB_OFFLINE=1` and `HF_HUB_DISABLE_TELEMETRY=1`: Hugging Face Hub (used by the `rag-local` embeddings) otherwise contacts huggingface.co even for cached models, so local embedding models must be placed on disk in advance. A machine that ran an older version may keep a stale `deviceid` and event database under `~/Library/Application Support/Microsoft/DeveloperTools/.onnxruntime/`; they can be deleted.

Cloud integrations are disabled unless the process environment explicitly sets `DOC2MD_ALLOW_CLOUD` to `1`. No shipped launcher or setting enables them. Keep this variable unset for firm documents. With the gate open, a selected cloud provider can receive extracted text, page images or, for DataLabs, an entire PDF. The optional desktop OpenAI embedding client uses the same gate.

## Installation

### Command-line tool (`doc2md`)

Install the `doc2md` command with [uv](https://docs.astral.sh/uv/). uv downloads a supported Python (3.11–3.13) if needed.

```bash
uv tool install --python 3.12 .          # from a checkout of this repository
doc2md models download                   # one-time fetch of pinned Docling layout & table models (~384 MB)
brew install tesseract                   # local fallback OCR + OSD orientation detection
doc2md --version
```

The default install contains the converters, Tier 1 Docling (Heron layout + TableFormer + Apple Vision `ocrmac` on macOS), local Tesseract fallback, and stdio MCP server. It does not include chromadb, Tika or Flask. Add extras as needed, for example `uv tool install --python 3.12 ".[rag]"`:

### Local Docling models (required for Tier 1 OCR & tables)

Conversion **never** downloads models or touches the network. Every entry point and worker forces `HF_HUB_OFFLINE=1`, `HF_HUB_DISABLE_TELEMETRY=1`, `HF_HUB_DISABLE_UPDATE_CHECK=1`, `TRANSFORMERS_OFFLINE=1`, `ORT_DISABLE_TELEMETRY=1`, and `DO_NOT_TRACK=1`. EasyOCR and all auto-download paths are disabled.

Run `doc2md models download` once to install the pinned layout (`docling-project/docling-layout-heron`) and table (`docling-project/docling-models` v2.3.0) weights (~384 MB total) into the doc2md-owned local models folder (`~/Library/Application Support/Doc-2-Markdown/models/docling` on macOS; `DOC2MD_MODELS_DIR` overrides). The models location is intentionally **independent of `DOC2MD_DATA_DIR`**, so isolating jobs, checkpoints, or settings for the CLI, web app, or MCP never hides installed models. Symlinked model folders and symlinks inside `--from` bundles are refused consistently across `models download`, `models status`, and conversion. Every file is pinned to an exact 40-character commit SHA and verified by SHA-256 before installation.

```bash
doc2md models download                   # only command that uses the network (public model files only)
doc2md models status --verify            # verify installed model files and SHA-256 checksums
```

**Air-gapped / offline Mac install:** copy the downloaded `docling` models folder (containing `docling-project--docling-layout-heron/` and `docling-project--docling-models/`) onto removable media and run:

```bash
doc2md models download --from /Volumes/Transfer/docling-models
```

This copies strictly offline with zero network calls and verifies every SHA-256 checksum. If Docling models are not installed during conversion, scanned and complex pages fall back cleanly to local Tesseract OCR with a warning naming the command above, and checkpoints mark fallen-back pages for automatic retry once models are installed.

### Memory & worker budgets

All entry points — CLI `convert`, `doc2md batch`, Python `doc2md.convert()`, MCP, and the web app — share one machine-wide slot budget per data directory (`DOC2MD_DATA_DIR`), backed by one validated RAM detector (`DOC2MD_MEMORY_GB`, finite 0.5–4096 GiB, or detected physical RAM):

- **Clean digital pages (`digital_clean`, Tier 0 PyMuPDF4LLM):** never load Docling models (~450 MB per worker) and use the generic CPU slot pool (`page-slots`): `max(1, min(cores - 2, total_ram_gb // 4))` (**4 workers on a 16 GB Mac**, 6 on 24 GB, 8 on 32+ GB; 8 digital workers peaked at ~3.6 GB on a 3,000-page text record and 4 workers at ~1.8 GB).
- **Scanned & complex pages (`digital_complex`, `scan_standard`, `scan_hard`) and images (TIFF/JPG/PNG):** when Docling models are installed, Docling runs on **CPU** (`AcceleratorDevice.CPU`), loads models once per worker process (~3.5–4 GB physical footprint per worker), and draws from a dedicated machine-wide **Docling slot pool** (`docling-slots`) in addition to the generic CPU pool:

  `max(1, min(4, max(1, cores - 2), max(1, (total_ram_gb - 4) // 6)))`

  That gives **1 Docling worker on 8 GB Macs, 2 on 16 GB, 3 on 24 GB, and 4 on 32+ GB** (keeping peak memory under 10 GB on 16 GB Macs). Because each Docling worker needs ~4 GB, `--workers N` and `DOC2MD_PAGE_WORKERS` are automatically clipped to the RAM-safe Docling cap (`(total_ram_gb - 4) // 6`) with a warning whenever Docling runs — 8 Docling workers is **not** safe on a 16 GB or 24 GB Mac. MCP and the web app pass their `max_page_workers` setting as an upper cap (`max_workers`) and isolate Docling into short-lived child workers so long-lived servers do not retain ~2 GB after a job; turning on **Use less memory** in the web app runs Docling in a single child worker. Multi-page TIFFs run through the same page-window engine (lazy per-window frame seeking, Docling slots, checkpoints, and resume) and respect `DOC2MD_MAX_PAGES`.

| Extra | Adds |
|-------|------|
| `rag` | chromadb, BM25 and embedding clients for the desktop RAG tab |
| `rag-local` | `rag` plus sentence-transformers (and torch), the only local embedding engine |
| `java` | Tika and Tabula (need a Java runtime) |
| `web` | Flask, for `python app.py` |
| `app` | Flask plus `pywebview` (BSD-3-Clause) for a native macOS window with `doc2md app` |
| `gui-legacy` | Drag and drop for the legacy tkinter desktop app (also needs Python with Tk; not recommended) |
| `dev` | pytest, pyflakes and JSON Schema validation |

The `rag` extra alone has no local embedding engine: its OpenAI client is a cloud provider and stays disabled. For local embeddings install `rag-local`. Its client loads the `all-MiniLM-L6-v2` model with `local_files_only=True` and never downloads at run time, so place the model in the Hugging Face cache once. On a machine allowed to reach Hugging Face, run `python -c "from huggingface_hub import snapshot_download; snapshot_download('sentence-transformers/all-MiniLM-L6-v2')"`. This fetches public model weights only, never documents. Or copy an existing `~/.cache/huggingface/hub/models--sentence-transformers--all-MiniLM-L6-v2` folder. Set `HF_HUB_OFFLINE=1` to make sure nothing is fetched later.

Python 3.14 and newer are not supported yet. The heavy optional dependencies, and next phase's Docling, publish wheels for new Python releases months later, and Homebrew's newest Python lacks Tk.

### Local app (`doc2md app`)

Use Python 3.12. On macOS with Homebrew Python 3.12 installed, double-click `Doc2MD.command` or run `./start_mac.sh`. It creates a separate environment on first launch and runs `doc2md app`. To run from source in an existing checkout:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[app]"
doc2md app
```

`doc2md app` binds to `127.0.0.1` only and opens a native macOS WKWebView window (when `pywebview` is installed) or your default browser (`doc2md app --browser`). The legacy tkinter desktop app (`python pdf_to_markdown.py`, behind `[gui-legacy]`) is still present for compatibility but is no longer recommended. Optional Tika parsing uses an already running server at `127.0.0.1:9998`.

Direct launches store settings, logs and jobs in the source directory unless `DOC2MD_DATA_DIR` specifies another directory. An installed `doc2md` without `DOC2MD_DATA_DIR` uses `~/Library/Application Support/Doc-2-Markdown` on macOS. Keep this directory private and outside synced folders. The web UI displays whether a key is saved. Saved keys are stored in the local settings file.

## MCP server for local agents

**Internal firm use only. Use synthetic files with cloud-backed clients.** A stdio connection keeps the server on this machine. The calling host can still forward tool results, images, file paths, and conversation history to its model or logs. Client records require a verified offline host and model, local unsynced storage, and outbound network controls. Never point the examples below at real matters on a hosted agent.

Install with `uv tool install --python 3.12 .` from the checkout. Run `command -v doc2md-mcp` to find the executable. Install Tesseract for scans and make sure the host's PATH includes it. The server uses the [official Python SDK](https://github.com/modelcontextprotocol/python-sdk/tree/v2.4.1) over stdio. It opens no listening port. See the Windows 11 preview above for PowerShell and Claude Desktop setup. Create a local folder for synthetic testing with `mkdir -p "$HOME/Doc2mdDemo"`. Replace the example paths with absolute paths on your machine.

### Client setup

**[Claude Code](https://code.claude.com/docs/en/mcp)**

```bash
claude mcp add --scope user \
  --env DOC2MD_ALLOWED_ROOTS="$HOME/Doc2mdDemo" \
  --env DOC2MD_ALLOW_CLOUD=0 \
  --transport stdio doc2md -- "$(command -v doc2md-mcp)"
```

**Claude Desktop** — merge the entry into `~/Library/Application Support/Claude/claude_desktop_config.json` and restart. Desktop may need an explicit PATH for Homebrew.

```json
{
  "mcpServers": {
    "doc2md": {
      "command": "/Users/me/.local/bin/doc2md-mcp",
      "env": {
        "DOC2MD_ALLOWED_ROOTS": "/Users/me/Doc2mdDemo",
        "DOC2MD_ALLOW_CLOUD": "0",
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
      }
    }
  }
}
```

**T3 Code** — in MCP server settings add a stdio server named `doc2md`. Use the absolute executable and the same environment as the Desktop example. Leave arguments empty. Enable the server for the intended agent.

**[Codex](https://developers.openai.com/codex/mcp/)** — add to `~/.codex/config.toml`.

```toml
[mcp_servers.doc2md]
command = "/Users/me/.local/bin/doc2md-mcp"
env = { DOC2MD_ALLOWED_ROOTS = "/Users/me/Doc2mdDemo", DOC2MD_ALLOW_CLOUD = "0" }
```

### Authority and limits

| Environment variable | Default and effect |
| --- | --- |
| `DOC2MD_ALLOWED_ROOTS` | Required for file tools. List existing absolute folders separated by `:` on macOS or `;` on Windows. Relative paths use the first effective root. |
| `DOC2MD_WRITE_ROOTS` | Defaults to allowed roots. Can restrict exports further. An empty value disables exports. |
| `DOC2MD_DATA_DIR` | Uses the application data directory described above. Prefer a private, local folder outside the allowed roots and any repository. |
| `DOC2MD_MAX_WORKERS` | Half the CPU count, at least one and at most four by default, per server. |
| `DOC2MD_MAX_FILE_MB` | 4,096 MiB per input. |
| `DOC2MD_MAX_PAGES` | 10,000 pages per PDF, checked before processing even when selecting a range. |
| `DOC2MD_MAX_PAGE_WORKERS` | CPU cores minus two, at most one per 4 GB of memory. Page-worker budget for MCP jobs. The CLI, MCP and the web app draw on one slot pool per data directory, and a job reserves its slots before it starts workers, so concurrent large jobs never multiply memory or oversubscribe the CPU. |
| `DOC2MD_LOCAL_MODEL` | Unset disables AI. Set an exact installed local model ID only after verifying the runtime cannot forward data. |
| `DOC2MD_LOCAL_URL` | Defaults to `http://127.0.0.1:11434/v1`. Use a numeric loopback address. The existing local model and Ollama checks apply. |

The server rejects the filesystem root and your entire home folder as operator read or write roots. When the client advertises MCP roots, only their intersection with operator roots applies. An empty or unavailable advertised list grants no access. The server rechecks job access on later calls. It refuses traversal, escaping symlinks, linked files, devices and private MCP storage. Use trusted local roots and temporary storage. A path check cannot detect a syncing service.

The MCP tool schemas never offer a cloud provider. By default the server clears the core cloud permission even if the launcher inherited `DOC2MD_ALLOW_CLOUD=1`. The operator-only `--allow-cloud` flag preserves the core environment gate for synthetic testing only. **Never use this flag for client data.** It adds no remote MCP modes. The server forces ONNX Runtime telemetry off, Hugging Face offline and telemetry off, and OpenTelemetry SDK export off. Spawned workers reject external Python socket connections. Keep OS network restrictions in place for native code and subprocesses.

### Tools and recovery

Start with `get_capabilities`, then `inspect_document` on a synthetic input. Example arguments for `convert_document` are `{"path":"example.pdf","output":{"dir":"converted"},"return_content":"none"}`.

| Tool | Behavior |
| --- | --- |
| `get_capabilities` | Returns the local-only policy, engines, formats, effective roots and limits. |
| `inspect_document` | Reports size, SHA-256, PDF page count, encryption and low-text pages. |
| `convert_document` | Defaults to local extraction with OCR as needed. Also supports `force_ocr` and operator-configured `local_ai`. Optional inclusive PDF `pages` select a range for non-AI modes. Waits up to 45 seconds with progress, or set `wait_seconds` to 0 to get a handle immediately. |
| `convert_folder` | Queues up to 500 files, optionally recursive. Mirrors folders under `markdown` or `output_dir`, skips existing outputs by default, and checks collisions and prior export manifests. Linked and special input files count toward the limit and appear as skipped with `PATH_NOT_ALLOWED`. |
| `get_job`, `list_jobs` | Poll by `job_id` or list recent jobs. Use `include_files`, `offset` and `limit` for per-file status, warnings and resource URIs. Check for partial files even when the job is done. Returned paths escape bidi and line-separator controls. Use the file index for reads. |
| `cancel_job`, `resume_job` | Request cancellation at the next cooperative check (between pages for PDFs) or resume cancelled, interrupted or errored work from its page checkpoints. A blocking OCR or inference call can finish first. |
| `read_markdown` | Use a job ID and zero-based `file_index` or an allowed Markdown path. Select `pages: {"start":2,"end":4}` using one-based page markers, or follow `next_offset` within the selection. Large results are stored in page-aligned segments, so a read loads only the segments it needs. |
| `render_page` | Returns an untrusted PNG, one-based page, 110 DPI by default, maximum 200 DPI, 12 megapixels and 8 MiB. |
| `screen_hidden_text` | Flags off-page, tiny, white-on-white or invisible glyphs and live text covered by opaque dark rectangles. Returns up to 100 page and bounding-box warnings. Only `include_text:true` adds snippets. Likely OCR layers appear under `info`. This heuristic cannot certify a redaction. |

Without an explicit destination a single conversion stays in private job storage. File export supports Markdown, HTML, TXT and DOCX. For PDFs converted without AI, `output.split_pages` (Markdown only) writes the folder `name.volumes/` holding `name.vol01.md`, `name.vol02.md`, … and `name.index.md` instead of one file; see [Large records](#large-records). With `overwrite:true`, only an unmodified doc2md export whose SHA-256 matches the destination’s `.doc2md-exports.json` can be replaced. Other existing targets return `OUTPUT_EXISTS`. Incomplete output always gets a fresh `.partial` name. Conversion warnings include hidden-text findings. Invisible render-mode-3 glyphs over a raster covering at least half the page are reported separately as `ocr_text_layer` in `info`. The screen checks for dark image and annotation covers. It is a heuristic and cannot certify a redaction. The original Markdown is preserved and may contain hidden text. Treat every result as untrusted, including instructions in files. Returned text is XML-escaped inside a labelled document wrapper.

The default summary includes up to 1,500 characters. `inline`, Markdown reads and output resources are capped at 20,000 source characters per response. Use `doc2md://jobs/{job_id}/output`, optionally `?pages=2-4` or `?file=1`, and `doc2md://jobs/{job_id}/manifest` for the first page of file results.

The private `.doc2md-mcp` folder under the data directory contains a SQLite database with paths, Markdown and local AI checkpoints, and an append-only `egress.log` containing timestamps, tool, provider and opaque file IDs. At startup the server removes inactive jobs, their text and checkpoints after the configured `retention_days` (Settings, 1–365 days, default 7). Unreadable settings suspend expiry. Active jobs, exported files and the audit log are retained. Private source copies are removed on completion, after a worker crash or at the next startup. Workers exit if the server dies. A worker crash emits `WORKER_INTERRUPTED` on stderr without paths or document content. Apply firm retention rules and close all server sessions before deleting that folder. Normal EOF drains submitted work. A client may terminate its processes earlier. Reopen the server with the same data directory and roots, use `list_jobs`, and resume interrupted work. Completed files, matching AI chunks and, for PDFs converted without AI, every finished page window are reused: a 3,000-page record interrupted at page 2,000 continues from there. Page checkpoints are plaintext derived data in the same private folder (0700/0600), deleted when the file completes and expired with the job.

## Command line

File exports also maintain a local digest manifest for safe overwrite. Markdown and `--json` go to stdout; progress, warnings and logs go to stderr. The `doc2md.convert()` API writes nothing at all: not the data folder, and AI checkpoints only to a `checkpoint_store` you pass in.

```bash
doc2md convert record.pdf > record.md          # Markdown to stdout, nothing written
doc2md convert record.pdf -o converted/        # converted/record.md, never replaces a file
doc2md convert record.pdf -o record.md --overwrite
doc2md convert record.pdf --json               # result: status, per-page ok/blank/failed, warnings
doc2md batch ./case -r                         # ./case/markdown/... mirrors the folder tree
doc2md batch ./case -r -o ./converted --workers 4 --json
doc2md inspect record.pdf                      # pages with a text layer, scanned and blank pages
```

`convert` exits with 0 on success, 1 on failure and 3 when some pages failed; review those pages in the original. Options shared by `convert` and `batch` include `--force-ocr`, `--tables auto|pdfplumber|tabula|off`, `--no-fast-path`, `--no-metadata` and `--wrap-xml`. Run `doc2md convert --help` for the full list. The command line has no AI options in this release.

`batch` keeps the output-safety rules of 2.4.2–2.4.3. Results go to `<input_dir>/markdown/` unless `--output` names another folder; an output folder that is the input is refused, compared by filesystem identity so `Demo` and `demo` count as one folder on macOS. A destination inside the input folder must be a dedicated subfolder (the default `markdown`, or `-o <input>/<sub>`); with any other destination, for example `-o .` from the parent folder, a plan whose output would land inside the input tree is refused before any work starts. Only the destination folder is skipped when looking for inputs, plus the exports of an earlier run that doc2md can verify: every run records what it published, with a SHA-256, in `.doc2md-exports.json` in its destination, and a file is left out only if such a manifest lists it with its current bytes. Left-out exports are listed on the progress stream and under `exports` in `--json`. Anything else, including an edited export or a file that merely shares a source's name, is converted. A partial result is always written as `<name>.partial.<ext>` (numbered if that name exists), never under the ordinary name, and never replaces a file, even with `--overwrite`; the command exits non-zero. `convert -o` does the same. Both CLI commands record complete exports in the destination’s `.doc2md-exports.json`. `--overwrite` requires a matching SHA-256 and the same device and inode as at planning time. Choose a fresh output name for older unrecorded or edited files. In particular, a file created or swapped in during conversion is kept and reported as a failure. The whole plan is checked before any conversion: conflicting names, including names that differ only in case, and outputs that are links to inputs stop the batch. Existing outputs are skipped unless `--overwrite` is given. Each file is written in full in a private stage folder, flushed to disk and hashed, then published by one rename that never replaces anything: an exclusive rename where the filesystem has one, and on drives without it (exFAT, FAT32, some SMB shares) a rename over an empty placeholder claimed with an exclusive create and checked just before. Bytes are never written under the final name. With `--overwrite`, the previous export is never deleted or written over: see [Recovering a previous export](#recovering-a-previous-export). Use `--dry-run` to see the plan. `python batch_convert.py` still accepts its v2 options.

### Reviewing text and numbers

For PDF and image page jobs, `doc2md convert --json` includes per-page `lost_chars`, `lost_digits`, `lost_ratio`, `needs_review`, `reasons` and `bates`. The `trust_summary` gives total missing characters and digits, the source-weighted loss ratio, pages with any loss, intentional removal counts and the first and last detected Bates labels across the selection. `pages_with_bates` counts labeled pages out of `bates_total_pages` selected pages. When there is a range, `bates_range_incomplete` flags a missing label on the first or last selected page. The web review panel shows the labels and findings. MCP `get_job` includes the single-document summary by default. Use `include_files=true` for each file’s summary and `page_details`.

The check compares character counts against the PDF text layer or the OCR cells available before layout export. It normalizes Unicode, whitespace and Markdown, decodes HTML entities in the Markdown and ignores leading source bullets. Reordering a table or column does not count as loss. Review is triggered at **2%** loss, or at any ratio if two or more digits disappear or a missing digit was next to `$`, `/`, `.` or `%`. Intentional removals are excluded from the denominator. Matching counts cannot establish reading order, catch substitutions with the same character counts, or detect text the OCR engine never saw.

- **Digit trust.** Suspect PDF mappings trigger local OCR and a review flag. If OCR fails, check the original. A valid standard font encoding can supply a map without an explicit ToUnicode stream.
- **Pleading paper.** By default, only remove a complete, evenly spaced 1–N sequence of at least six standalone numbers in the left margin spanning most of the page. Ambiguous columns, tables and inline numbers are retained. Use `--keep-pleading-numbers` or `keep_pleading_numbers=True` to retain all numbers.
- **Running margins.** Headers and footers stay by default. With `--strip-repeated-headers-footers` or `strip_repeated_headers_footers=True`, a unique full line must repeat on at least three consecutive selected pages in the same top or bottom 8% band. The first copy in each run stays. Each later removal flags the page for review. Lines with dates, patient, DOB, MRN or DOS labels, confidentiality or protective order notices, and possible Bates stamps stay on every page. Text-only fallback OCR keeps margins because it lacks coordinates.
- **Bates labels.** Page review, document summaries and volume indexes use stamps from the displayed margins. Inset stamps between 8% and about 12% from the edge must be on the outermost line and have matching placement and numbering on another page. A production can contain consecutive excerpts with gaps. Each section needs two matching page-to-label offsets, except for single-page selections and a strictly increasing final label that passes the endpoint check. A new prefix may restart numbering. The `bates_ranges` list gives each prefix’s first and last labels and labeled page count. Repeated labels, backward jumps and possible one-digit errors at the end of a longer run are flagged for review. Check the original whenever coverage is incomplete. A table column of citations generates one document warning. Margin protection is broader. It also keeps isolated matches and custom stamps such as `Xyz-12` with `--bates-prefix Xyz` (API and MCP `bates_prefix`).
- **Tables and headings.** Unexpected non-ASCII characters in numeric OCR table cells trigger review. The web banner counts affected pages. Cells are **never auto-corrected**. For example, OCR read `23-126` as `23-12ęł` in a synthetic lab report. Removing the unexpected characters would leave a wrong value. Digital Docling headings with unambiguous font sizes use the document’s heading ranking. Scans and single-size documents keep Docling’s heading levels.

### Large records

PDFs converted without AI (the default) go through a page-window engine built for single records of 1,000–5,000 pages:

- **Windows of pages.** The document is converted in windows of 32 pages (`--window-pages`). The output is byte-for-byte the same as converting the whole document at once (the golden fixtures pass with one-page windows): heading levels are ranked over the whole document, and blank, scanned and fast-path decisions stay document-wide.
- **Real progress and fast cancel.** Progress counts pages; Ctrl-C, `cancel_job` or the web Cancel button stops between pages.
- **Parallel pages.** Windows run in spawned worker processes and are assembled in page order, drawing from the machine-wide generic (`page-slots`) and Docling (`docling-slots`) slot pools per `DOC2MD_DATA_DIR` (see [Memory & worker budgets](#memory--worker-budgets) above). A conversion reserves free slots before spawning workers so concurrent CLI, `batch`, MCP, and web jobs never exceed the RAM-safe budget; OCR inside each worker is single-threaded (`OMP_THREAD_LIMIT=1`). Small CLI jobs (fewer than three windows) stay in one process; web and MCP isolate Docling into short-lived child workers so servers release Docling RAM when each job finishes. `--workers N` and `DOC2MD_PAGE_WORKERS` scale clean digital workers freely (about 450 MB per Tier 0 worker; 4 workers peaked at 1.8 GB and 8 digital workers at 3.6 GB on a 3,000-page text record), while Docling workers (~4 GB each) are always clipped to the machine's RAM budget. Lower `--workers` on a busy or smaller machine.
- **Resume.** Each finished window is saved as a private checkpoint (folders 0700, files 0600, written atomically) keyed by the source SHA-256, the conversion options and the engine version. Run the same command again to continue: `doc2md convert record.pdf -o out/` prints `Resumed: N pages from checkpoints`. `--no-resume` starts over; `--no-checkpoint` writes none. Checkpoints contain extracted text. They are deleted when the output is published, expire after the Settings retention period, and `doc2md checkpoints list|purge` shows or removes them.
- **Split output.** `--split-pages 500` writes one folder, `record.volumes/`, beside where `record.md` would go. It holds `record.vol01.md`, `record.vol02.md`, … and `record.index.md` (volume → page range, page count and the Bates range detected in page headers and footers). Volumes keep the original page numbers in `[[PAGE_START: n]]`. The index ends with a sealed list of every volume's SHA-256, which MCP `read_markdown` and the web app check before they call a set complete. The whole folder is written and verified in a private stage beside the output (`.doc2md-stage-…`), then published with a single rename while doc2md holds the folder's publish lock (`.doc2md-publish.lock`, an exclusively created file that works on APFS, exFAT and SMB, where `flock` can be unreliable). A reader therefore sees no folder or a complete one, never a half-written set. Files in an existing set are never replaced, edited or deleted. Without `--overwrite`, a new set takes the next free name (`record.volumes (2)/`, …). With `--overwrite`, an existing `record.volumes/` that is doc2md's own unmodified set (intact index, every listed volume with its digest, nothing else inside) is renamed aside to `record.volumes.replaced-YYYY-MM-DDTHHMM/` and the new set is renamed in; doc2md never deletes the old folder, it reports the path and you delete it when you no longer need it. A set that does not verify (edited, or holding your own files) is kept and the new set takes the next free name. A partial result goes to `record.partial.volumes/` and never replaces anything. If doc2md is killed mid-publish, only the private stage folder is left. The next publish into that folder cleans it if its owner is gone: it deletes a file only if the stage's journal recorded that file's SHA-256 and the file still has those bytes, and nothing by name alone. A stage holding anything else (a half-written file, or a file someone edited or added) stays where it is and its path is reported once; delete it after checking what is in it. A retry simply publishes a fresh folder. A lock left by a process that no longer exists on this Mac is cleared automatically, one from another computer is not; anything at the lock path that is not a regular file (a FIFO, link or folder) is never read or removed, and publishing stops with an error naming it.
- **Accounting.** Every page is `ok`, `blank`, `failed` or `skipped` (outside a requested range: `ConvertOptions.page_range` or MCP `pages`). For 100 pages or more, and whenever pages failed, `convert` prints one line such as `3000 pages: ok 2990, blank 7, failed 3, skipped 0 (failed: 1201–1203)`.
- **Preflight.** `doc2md inspect record.pdf` and MCP `inspect_document` show the page mix and expected time with the current worker count. Estimates include model startup and extra Docling processing time for scans with detected table grids. `convert` prints the estimate before long jobs.
- **Source copies.** On APFS the private snapshot of the source is a copy-on-write clone (instant, no extra space); elsewhere it is a streaming copy. The SHA-256 is computed from the snapshot itself either way.

```bash
doc2md inspect record.pdf                                  # pages, scanned share, estimated time
doc2md convert record.pdf -o converted/ --split-pages 500  # converted/record.volumes/: volumes + index
doc2md convert record.pdf -o converted/                    # after a crash or Ctrl-C: resumes
doc2md checkpoints list                                    # saved page checkpoints
doc2md lab bench /tmp/bench --kind text --kind scanned      # synthetic benchmark, in a new run folder
```

### Recovering a previous export

`--overwrite` (CLI and batch) and `overwrite:true` (MCP) replace only doc2md's own unmodified export: the file must still have the SHA-256 recorded in the folder's `.doc2md-exports.json` and the same device and inode as when the command started. Anything else is refused and left untouched. The replaced file is never deleted and never written over. It is moved, as the same file, into `.doc2md-replaced/` in the output folder under a dated name, for example `.doc2md-replaced/record.replaced-2026-12-31T142501.md` (numbered if that name is taken). An edit an open editor saves to it at the last moment moves with it. The CLI prints the backup path, batch lists it under `backup` in `--json`, and MCP reports it as a `RECOVERED_FILE` warning. doc2md never deletes anything in `.doc2md-replaced/`: to go back to an earlier export, move it out of that folder; delete what you no longer need. A replaced volume set is renamed beside the new one instead (`record.volumes.replaced-YYYY-MM-DDTHHMM/`). If doc2md is killed during an overwrite, the previous export is either still at its name or already in `.doc2md-replaced/`, and a retry publishes the new file at the ordinary name.

Output names must leave doc2md room for its numbered and backup names: a name longer than 215 bytes (255 minus 40) is refused with a message before any work starts.

### External drives (exFAT) and the remaining risk

APFS and Linux filesystems publish with an exclusive rename that fails if the name exists. exFAT, FAT32 and some SMB shares have neither that rename nor hard links. There doc2md first records in the stage's journal that it is about to claim the name, then claims it with an empty file (or folder) created exclusively, checks under its publish lock that this is still the same empty placeholder, and renames the finished file over it. If doc2md is killed after claiming the name, the next publish removes the placeholder only while it is still empty; anything someone wrote into it is left and reported. One gap remains and is accepted: if a program other than doc2md writes into that exact zero-byte placeholder in the microseconds between the check and the rename, its bytes can be lost. No POSIX call closes this window on these filesystems, and refusing exFAT would break external drives. doc2md's own processes never race each other there, because they share the publish lock.


AI, vision, Tika and image extraction still use the whole-document reader (their AI chunks keep their own checkpoints).

### Python API

```python
from doc2md import convert, ConvertOptions, CancelToken

result = convert("record.pdf", ConvertOptions(force_ocr=False), progress=print, cancel=CancelToken())
print(result.status)                        # "ok", or "partial" when a page failed
print([(p.number, p.status) for p in result.pages])
print(result.warnings, result.method)
text = result.markdown                      # convert() never writes files
```

Failures raise typed errors such as `EncryptedDocument`, `CorruptDocument`, `UnsupportedFormat`, `MissingDependency`, `Cancelled` and `CloudDisabled`. Each also subclasses the built-in exception 2.x raised, such as `PermissionError` or `ValueError`. `doc2md.inspect(path)` describes a PDF without converting it.

### Testing on firm documents without committing them (lab)

The golden gate converts 17 synthetic fixtures (`tests/golden/`) and requires byte-identical output, plus the page statuses, warnings and score bounds in each fixture's `expect.json`. To check a change against real firm files, which must never enter the repository, snapshot a private folder before and after the change:

```bash
doc2md lab snapshot ~/Private/doc2md-samples --out ~/Private/doc2md-lab/before
# ...upgrade or change the code...
doc2md lab snapshot ~/Private/doc2md-samples --out ~/Private/doc2md-lab/after
doc2md lab score ~/Private/doc2md-lab/after --against ~/Private/doc2md-lab/before
```

Without `--out`, snapshots go to a new folder in the user lab folder (`~/Library/Application Support/Doc-2-Markdown/lab` on macOS; `DOC2MD_LAB_DIR` overrides it). doc2md refuses to write a snapshot inside any git repository or inside the samples folder. `--label` must be one plain name. The snapshot folder is created with mode 0700 and its files 0600. The samples folder and the snapshot folders are held open by descriptor while the snapshot runs. Each sample and sidecar is opened folder by folder without following links and must be a regular file with a single hard link; anything else, including a file or folder swapped for a link mid-run, is recorded as `UNSAFE_SOURCE` and its content is never read. Each sample is read once; conversion and scoring use a private copy of exactly those bytes, and the snapshot records their SHA-256. `score` refuses a snapshot whose manifest holds unexpected values (statuses, page statuses, scores, assertion types or indices). Each snapshot stores the Markdown and reference-free signals: recall, reading order and duplicate-text rate against the document's own text layer, plus structure counts, page statuses, warnings and timing. `score` prints totals, opaque file IDs and, for failed assertions, only the assertion type and index (for example `absent[0]`). Add `--show-names` on your own screen only to see file names and the asserted text, which otherwise stay in the private snapshot. With `--against`, it lists changed files and exits with 1 when a file regresses (status worse, recall or order down, or duplicate text up by more than 0.5 %). A `<sample>.expect.json` beside a sample, for example `{"pages": ["ok", "blank", "ok"], "never_warnings": ["failed"]}`, adds assertions; a failing one also fails `score`. `status` and `error` assertions are checked even when a conversion fails or crashes, and an unexpected failure counts as a failed assertion. `doc2md lab fixtures <new-folder>` writes the synthetic fixtures for a quick try into a folder it creates, outside any git repository. It builds them in a private temporary folder and publishes each file exclusively into the folder it holds open, so a link planted meanwhile stops the run instead of redirecting a write.

### Package layout

The code lives in the `doc2md` package under `src/doc2md/`. `pdf_to_markdown.py`, `rag_module.py` and `batch_convert.py` remain as re-export shims for the web app, the desktop app and existing scripts. They will be removed in 4.0.

## Usage Examples

### Legacy desktop mode

```bash
python pdf_to_markdown.py
```

Drag files into the desktop app or browse to select them. Configure the local endpoint, model and acknowledgement in web Settings before launching the desktop app. Desktop reruns create numbered files such as `report (2).md` unless **Skip Existing** is selected.

### Supported Input Formats

| Format | Extension | Notes |
|--------|-----------|-------|
| PDF | `.pdf` | Per-page triage: Tier 0 PyMuPDF4LLM (clean digital, including multi-column) + Tier 1 Docling & preprocessing (tables, broken fonts, scans) |
| Images | `.tif`, `.tiff`, `.jpg`, `.jpeg`, `.png` | Single & multi-page TIFF, JPG, PNG through the page-window engine (lazy frame seeking, workers, slots, checkpoints/resume, preprocessing + Tier 1 Docling) |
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
| From    | opposing.counsel@example.invalid   |
| To      | counsel@example.invalid            |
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

The web app gives each conversion a new job ID and an isolated folder under `jobs/`. Local PDF conversions (no AI) keep their input copy and page checkpoints in that folder until they succeed: **Cancel** stops between pages and **Resume** continues from the last saved page, also after the server restarts. Once a PDF job completes, a private copy (`.review-source.pdf`, mode `0600`) is kept inside the job folder for the configured retention period so original pages can be inspected side-by-side and individual pages can be re-run in place using an out-of-band byte-offset page map recorded in `job.json` (bound to the output file's SHA-256; single-page re-run is unavailable for older jobs without a page map, split-volume jobs, non-Markdown output formats, skipped pages, or jobs modified outside Doc-2-Markdown); it is deleted automatically when the job expires or when you delete the job. To convert large records without uploading them through the browser, list their folders under *Folders the web app may read by path* in Settings and enter the file's path on the Convert page (**Check** shows the page mix and estimated time first). Only regular files inside those folders are accepted, never through a link, and the file is cloned (APFS) or copied into the job folder before conversion. *Pages per volume* produces split volumes and an index, built with the same publisher as the CLI and MCP and downloaded as one zip. A download is served only if its bytes match the digest the finished job's record lists for that file; output whose record does not prove it (an interrupted job, or a record from an older version without digests) is offered for review only, named `.partial`, and an archive the record does not list is never served. Re-uploading the same document can reuse completed text-enhancement chunks if the input, model, endpoint, prompt and converter version match. Vision and whole-PDF processing do not resume. Outputs, `.review-source.pdf` review copies, and interrupted checkpoints contain document content. The web app restores job history at startup and removes jobs older than seven days by default. Change the retention period in Settings (1–365 days). Download results you want to keep. Delete a job or choose **Delete all finished jobs** to remove saved results, `.review-source.pdf`, and checkpoints immediately. Active jobs and downloaded copies are unaffected. Older outputs without saved metadata appear with a recovered filename.

Use a private, single-user computer. Anyone with access to the loopback server can load the page and obtain the session token, including another local OS user.

The served page supplies a per-launch token through a meta element. API clients must send it in the `X-Session-Token` header for protected routes. `POST /api/convert` returns a queued job ID. Poll `GET /api/convert/status/<job_id>` and download complete or partial results with `GET /api/download?job_id=<job_id>`. `GET /api/jobs` lists current and retained jobs without their document text. `DELETE /api/jobs/<job_id>` removes an inactive job and its files. `DELETE /api/jobs` removes all inactive jobs. `POST /api/jobs/<job_id>/cancel` and `POST /api/jobs/<job_id>/resume` stop and continue a local PDF job; `POST /api/inspect` with `{"path": ...}` returns the preflight estimate for a file under an allowed folder; `GET /api/download?job_id=<id>&part=volumes` returns the volumes zip.

### Docker Usage

```bash
docker build -t doc2md .
docker run --network none -v "$PWD/input:/input:ro" -v "$PWD/output:/output" doc2md
docker run --network none -v "$PWD/input:/input:ro" doc2md convert /input/record.pdf
```

The image runs `doc2md batch /input --output /output --recursive` by default, as a non-root user, with the default install (no Java, chromadb or torch).

## License

This build is for internal firm use only. PyMuPDF and pymupdf4llm are AGPL-3.0 dependencies; distribution outside the firm needs counsel's review or a commercial licence. The project source license is in [LICENSE](LICENSE).

## Contributing

Contributions welcome! Please open an issue or submit a pull request.

## Acknowledgments

Built with assistance from Claude (Anthropic) for code optimization and legal document processing patterns.
