# Contributing to Doc-2-Markdown

Thank you for your interest in contributing to Doc-2-Markdown — a PDF-to-Markdown converter with AI enhancement, OCR, and batch processing.

## Getting Started

1. **Fork** the repository and clone your fork
2. **Install dependencies:** `uv venv -p 3.12 .venv && uv pip install -r requirements.txt -e ".[dev]"`
3. **Run tests:** `pytest tests/ -v` and `node --test tests/frontend.test.js tests/frontend_safe_render.test.js tests/frontend_rerun_copy.test.js`

## Project Structure

```
├── src/doc2md/
│   ├── api.py             # convert() and inspect()
│   ├── options.py         # ConvertOptions, AiOptions
│   ├── results.py         # ConversionResult, PageReport, InspectReport
│   ├── errors.py          # typed errors
│   ├── progress.py        # ProgressEvent, CancelToken
│   ├── config.py          # data dir, settings, local-only gate
│   ├── providers.py       # local and (gated) cloud AI clients
│   ├── readers/           # pdf, docx, text, email, ebook; DocumentConverter
│   ├── export.py          # no-clobber publishing, HTML/TXT/DOCX export
│   ├── batch.py, cli.py   # `doc2md` command
│   ├── lab/               # synthetic fixtures, scorer, expect.json, snapshots
│   ├── rag.py             # [rag] extra
│   └── gui/tk_app.py      # legacy desktop app ([gui] extra)
├── app.py                 # Flask web app
├── pdf_to_markdown.py, batch_convert.py, rag_module.py   # v2 re-export shims
├── pyproject.toml
└── tests/
    ├── golden/            # golden outputs and expect.json per fixture
    └── test_*.py
```

## How to Contribute

### Reporting Bugs

- Use GitHub Issues with the **bug** label
- Include: Python version, OS, steps to reproduce, error output
- Never attach client documents. Reproduce the problem with a synthetic file (see `doc2md.lab.synthetic`)

### Suggesting Features

- Open an issue with the **enhancement** label
- Describe your use case and proposed solution

### Submitting Pull Requests

1. Create a feature branch from `main`: `git checkout -b feature/your-feature`
2. Make your changes with clear, descriptive commits
3. Add or update tests in `tests/`
4. Ensure all tests pass: `pytest tests/ -v`
5. Open a PR against `main` with a clear description

## Code Style

- Follow PEP 8 for Python code
- Use type hints where practical
- Keep functions focused and well-documented with docstrings
- Use `pathlib.Path` over `os.path` where possible

## Testing

- Write tests using `pytest`
- Mock external dependencies (tkinter, API clients, file I/O)
- Cover edge cases: empty files, corrupt files, large files, unsupported formats
- Run: `pytest tests/ -v`
- The golden gate (`tests/test_golden.py`) must stay green. Accept an intended output change only with `DOC2MD_UPDATE_GOLDEN=1 pytest tests/test_golden.py` and a justification in the pull request
- All tests run with external network access blocked

## Adding Format Support

To add a new input format:

1. Add a lazy import function in `src/doc2md/_deps.py`
2. Add a reader in `src/doc2md/readers/` and dispatch to it in `DocumentConverter.convert_to_markdown`
3. Add the extension to `SUPPORTED_EXTENSIONS` in `src/doc2md/api.py`
4. Add a synthetic fixture, golden output and `expect.json`
5. Declare new dependencies in `pyproject.toml` (an extra if heavy) and `requirements.txt`

## Security

- Never commit API keys or credentials
- Use `config.example.json` as a template — actual configs are gitignored
- Be cautious with file path handling to prevent traversal attacks

## Questions?

Open an issue or reach out to the maintainers. We're happy to help!
