from unittest.mock import Mock

import pymupdf
import pytest

import batch_convert
import pdf_to_markdown as core
from .test_safety import make_pdf


def separator_pdf(path, scanned=False):
    with pymupdf.open() as doc, pymupdf.open() as blank:
        white = blank.new_page(width=500, height=200).get_pixmap().tobytes()
        for number in (1, 2, 3):
            page = doc.new_page(width=500, height=200)
            if number != 2:
                page.insert_text((30, 100), f"Ordinary body text on page {number}.")
            elif scanned:
                page.insert_image(page.rect, stream=white)
        doc.save(path)


@pytest.mark.parametrize("scanned", [False, True])
def test_separator_preserves_fast_path_and_ai(tmp_path, monkeypatch, scanned):
    path = tmp_path / "record.pdf"
    separator_pdf(path, scanned)
    converter = core.DocumentConverter()
    monkeypatch.setattr(converter, "ocr_page", Mock(return_value="  "))
    text, _, metrics = converter.convert_file(path)
    assert metrics["failed_pages"] == [] and metrics["blank_pages"] == [2]
    assert "extraction_method: pymupdf4llm" in text
    assert "extraction failed" not in text and "# Ordinary" not in text
    assert "Ordinary body text on page 1." in text and "Ordinary body text on page 3." in text
    assert all(f"[[PAGE_START: {i}]]" in text for i in (1, 2, 3))
    client = Mock()
    client.enhance_markdown.return_value = dict(content="enhanced", input_tokens=5, output_tokens=1)
    _, output, metrics = converter.convert_file(path, use_ai=True, ai_model="model", ai_client=client,
                                                  unique_output=True)
    assert output.name == "record (2).md" and "enhanced" in output.read_text()
    client.enhance_markdown.assert_called_once()
    assert batch_convert.convert_file(path)["status"] == "success"


def test_scan_with_blank_back(tmp_path, monkeypatch):
    path = tmp_path / "scan.pdf"
    make_pdf(path, ["scan"])
    with pymupdf.open(path) as doc:
        page = doc.new_page()
        page.draw_rect(page.rect, fill=(.99, .99, .99), color=None)
        doc.saveIncr()
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", Mock(side_effect=["scanned record", " \n"]))
    text, _, metrics = core.DocumentConverter().convert_file(path)
    assert metrics["blank_pages"] == [2] and not metrics["failed_pages"]
    assert "scanned record" in text and "extraction failed" not in text


def test_empty_ocr_on_visible_content_warns(tmp_path, monkeypatch):
    path = tmp_path / "image.pdf"
    make_pdf(path, ["scan"])
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", Mock(return_value=" "))
    _, _, metrics = core.DocumentConverter().convert_file(path)
    assert not metrics["failed_pages"] and not metrics["blank_pages"]
    assert any("Page 1" in w and "no OCR text" in w for w in metrics["warnings"])


def test_failed_ocr_warns_about_skipped_ai(tmp_path, monkeypatch):
    path = tmp_path / "scan.pdf"
    make_pdf(path, ["scan"])
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", Mock(side_effect=TimeoutError))
    client = Mock()
    text, _, metrics = core.DocumentConverter().convert_file(path, use_ai=True, ai_client=client, ai_model="model")
    assert metrics["failed_pages"] == [1] and "Page 1 extraction failed" in text
    assert any("AI enhancement" in warning and "1" in warning for warning in metrics["warnings"])
    client.enhance_markdown.assert_not_called()


def test_faint_scanner_background_keeps_body_formatting(tmp_path, monkeypatch):
    path = tmp_path / "record.pdf"
    separator_pdf(path)
    with pymupdf.open(path) as doc:
        page = doc[1]
        page.draw_rect((5, 5, 20, 20), color=None, fill=(.99, .99, .99))
        doc.saveIncr()
    ocr = Mock(return_value="  ")
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", ocr)
    text, _, metrics = core.DocumentConverter().convert_file(path)
    assert metrics["blank_pages"] == [2] and not metrics["failed_pages"]
    assert "extraction_method: pymupdf4llm" in text and "# Ordinary" not in text
    ocr.assert_called_once()


def test_vision_skipped_with_tika_is_visible(tmp_path, monkeypatch):
    path = tmp_path / "record.pdf"
    separator_pdf(path)
    monkeypatch.setattr(core.DocumentConverter, "extract_text_tika", lambda self, path: "local result")
    client = Mock()
    _, _, metrics = core.DocumentConverter().convert_file(
        path, use_ai=True, use_tika=True, use_vision=True, ai_client=client, vision_model="example")
    assert any("skipped" in w for w in metrics["warnings"])
    client.process_with_vision.assert_not_called()
