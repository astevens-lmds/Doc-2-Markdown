"""Golden gate: every synthetic fixture must convert byte-for-byte as before.

Run ``DOC2MD_UPDATE_GOLDEN=1 pytest tests/test_golden.py`` only for an
intended output change, and justify the diff in the pull request.
"""
import json
import math
import os
from pathlib import Path

import pymupdf
import pytest

import pdf_to_markdown as core
from doc2md.lab import score as scoring
from doc2md.lab import expect as expect_module
from doc2md.lab import synthetic

CASES = Path(__file__).parent / "golden" / "cases"
UPDATE = os.environ.get("DOC2MD_UPDATE_GOLDEN") == "1"
# Scanned and complex fixtures that route through Tier 1 Docling when models are installed.
DOCLING_GOLDENS = frozenset({
    "table_pdf", "scan_pdf", "mixed_pdf", "scan_blank_back_pdf",
    "scan_bates_pdf", "table_bates_pdf", "tiff_bates",
})


def _configure_docling_golden(name, monkeypatch):
    from doc2md import models
    if name in DOCLING_GOLDENS:
        host_dir = models.platform_models_dir()
        if not models.models_ready(host_dir):
            pytest.skip("Docling models not installed; run 'doc2md models download'")
        monkeypatch.setenv("DOC2MD_MODELS_DIR", str(host_dir))
    elif name == "failed_ocr_pdf":
        # Simulate missing Docling models so FakeOcr's TimeoutError exercises the fallback failure path.
        monkeypatch.setenv("DOC2MD_MODELS_DIR", "")


def page_statuses(source, metrics):
    ext = source.suffix.lower()
    if ext == ".pdf":
        with pymupdf.open(source) as doc:
            count = len(doc)
    elif ext in (".tif", ".tiff", ".jpg", ".jpeg", ".png"):
        count = int(metrics.get("page_count") or 1)
    else:
        return []
    failed, blank = set(metrics.get("failed_pages") or ()), set(metrics.get("blank_pages") or ())
    return ["failed" if n in failed else "blank" if n in blank else "ok" for n in range(1, count + 1)]


def convert_legacy(fixture, tmp_path, monkeypatch):
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", synthetic.FakeOcr())
    source = synthetic.build(fixture, tmp_path / "in")
    target = tmp_path / "out" / (source.stem + ".md")
    _, written, metrics = core.DocumentConverter().convert_file(source, target, **fixture.options)
    return source, Path(written).read_bytes(), metrics


def observed_expectation(fixture, markdown, statuses, metrics):
    scores = scoring.score(markdown, fixture.reference)
    return {
        "fixture": fixture.name,
        "source": fixture.filename,
        "options": fixture.options,
        "error": None,
        "status": "partial" if "failed" in statuses else "ok",
        "pages": statuses,
        "warnings": metrics.get("warnings", []),
        "structure": {k: scores[k] for k in ("headings", "list_items", "table_rows", "page_markers")},
        "min": {"recall": math.floor(scores["recall"] * 100) / 100,
                "order": math.floor(scores["order"] * 100) / 100},
        "max": {"dup": math.ceil(scores["dup"] * 100) / 100, "replacement_chars": 0},
    }


def check_expectation(expect, markdown, statuses, metrics, reference, method=None):
    failures = expect_module.evaluate(expect, markdown=markdown, statuses=statuses,
                                      warnings=metrics.get("warnings", []), method=method,
                                      reference=reference)
    assert failures == []


@pytest.mark.parametrize("name", [f.name for f in synthetic.FIXTURES])
def test_golden_legacy_api(name, tmp_path, monkeypatch):
    _configure_docling_golden(name, monkeypatch)
    fixture = synthetic.BY_NAME[name]
    case = CASES / name
    expect_file, golden = case / "expect.json", case / "output.md"
    expect = json.loads(expect_file.read_text()) if expect_file.exists() else None

    if expect and expect.get("error"):
        with pytest.raises(Exception) as caught:
            convert_legacy(fixture, tmp_path, monkeypatch)
        assert expect["error"] in [cls.__name__ for cls in type(caught.value).__mro__]
        assert not (tmp_path / "out").exists() or not any((tmp_path / "out").iterdir())
        return

    source, data, metrics = convert_legacy(fixture, tmp_path, monkeypatch)
    markdown = data.decode("utf-8")
    statuses = page_statuses(source, metrics)
    if UPDATE:
        case.mkdir(parents=True, exist_ok=True)
        golden.write_bytes(data)
        if expect is None:
            expect = observed_expectation(fixture, markdown, statuses, metrics)
            expect_file.write_text(json.dumps(expect, indent=2) + "\n")
    assert golden.exists(), f"Missing golden output for {name}"
    assert data == golden.read_bytes(), f"Golden output changed for {name}"
    check_expectation(expect, markdown, statuses, metrics, fixture.reference)


@pytest.mark.parametrize("name", [f.name for f in synthetic.FIXTURES])
def test_golden_core_api(name, tmp_path, monkeypatch):
    """doc2md.convert() returns the same bytes, statuses and warnings, and writes nothing."""
    import doc2md

    _configure_docling_golden(name, monkeypatch)
    fixture = synthetic.BY_NAME[name]
    expect = json.loads((CASES / name / "expect.json").read_text())
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", synthetic.FakeOcr())
    source = synthetic.build(fixture, tmp_path / "in")
    before = sorted(tmp_path.rglob("*"))
    options = doc2md.ConvertOptions.from_legacy(**fixture.options)
    if expect.get("error"):
        with pytest.raises(doc2md.Doc2MdError) as caught:
            doc2md.convert(source, options)
        assert expect["error"] in [cls.__name__ for cls in type(caught.value).__mro__]
        assert type(caught.value).__name__ == expect.get("core_error", type(caught.value).__name__)
        assert sorted(tmp_path.rglob("*")) == before
        return
    result = doc2md.convert(source, options)
    assert sorted(tmp_path.rglob("*")) == before
    assert result.markdown.encode("utf-8") == (CASES / name / "output.md").read_bytes()
    statuses = [page.status for page in result.pages]
    metrics = {"warnings": list(result.warnings)}
    check_expectation(expect, result.markdown, statuses, metrics, fixture.reference, result.method)
    assert result.status == expect["status"]
    assert result.source.sha256 and result.source.size_bytes == source.stat().st_size
