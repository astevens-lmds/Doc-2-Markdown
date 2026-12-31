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
from .golden import score as scoring
from .golden import synthetic

CASES = Path(__file__).parent / "golden" / "cases"
UPDATE = os.environ.get("DOC2MD_UPDATE_GOLDEN") == "1"


def page_statuses(source, metrics):
    if source.suffix.lower() != ".pdf":
        return []
    with pymupdf.open(source) as doc:
        count = len(doc)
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


def check_expectation(expect, markdown, statuses, metrics, reference):
    assert expect["status"] == ("partial" if "failed" in statuses else "ok")
    assert statuses == expect["pages"]
    assert metrics.get("warnings", []) == expect["warnings"]
    for needle in expect.get("contains", []):
        assert needle in markdown
    for needle in expect.get("absent", []):
        assert needle not in markdown
    scores = scoring.score(markdown, reference)
    for key, value in expect.get("structure", {}).items():
        assert scores[key] == value, key
    for key, value in expect.get("min", {}).items():
        assert scores[key] >= value, (key, scores[key])
    for key, value in expect.get("max", {}).items():
        assert scores[key] <= value, (key, scores[key])


@pytest.mark.parametrize("name", [f.name for f in synthetic.FIXTURES])
def test_golden_legacy_api(name, tmp_path, monkeypatch):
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
    check_expectation(expect, result.markdown, statuses, metrics, fixture.reference)
    assert result.status == expect["status"]
    assert result.method == expect["method"]
    assert result.source.sha256 and result.source.size_bytes == source.stat().st_size
