from email.message import EmailMessage
from pathlib import Path
import socket
import struct
from unittest.mock import Mock

import docx
from ebooklib import epub
import pymupdf
import pytest

import pdf_to_markdown as core
import batch_convert


def make_pdf(path, pages):
    with pymupdf.open() as doc, pymupdf.open() as image:
        source = image.new_page(width=500, height=200)
        source.insert_text((50, 100), "SCANNED RECORD", fontsize=28)
        for kind in pages:
            page = doc.new_page(width=500, height=200)
            if kind == "scan":
                page.insert_image(page.rect, stream=source.get_pixmap(dpi=160).tobytes())
            else:
                page.insert_text((50, 100), "digital record for conversion", fontsize=16)
        doc.save(path)


def make_book(path):
    book = epub.EpubBook()
    book.set_identifier("test")
    book.set_title("Sample")
    book.set_language("en")
    chapter = epub.EpubHtml(title="One", file_name="one.xhtml")
    chapter.content = "<h1>One</h1><p>synthetic record for conversion</p>"
    book.add_item(chapter)
    book.toc = [chapter]
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", chapter]
    epub.write_epub(str(path), book)


@pytest.mark.parametrize("kind", ["text.pdf", "scan.pdf", "mixed.pdf", "note.docx",
                                  "note.eml", "note.epub", "note.txt", "note.msg", "note.mobi"])
def test_offline_batch(tmp_path, kind, monkeypatch):
    attempts = Mock(side_effect=AssertionError("No sockets expected"))
    monkeypatch.setattr(socket.socket, "connect", attempts)
    path = tmp_path / kind
    if path.suffix == ".pdf":
        make_pdf(path, {"text": ["text"], "scan": ["scan"],
                        "mixed": ["text", "scan"]}[path.stem])
    elif path.suffix == ".docx":
        doc = docx.Document()
        doc.add_paragraph("synthetic record")
        doc.save(path)
    elif path.suffix == ".eml":
        msg = EmailMessage()
        msg.set_content("synthetic record")
        path.write_bytes(msg.as_bytes())
    elif path.suffix == ".epub":
        make_book(path)
    elif path.suffix == ".mobi":
        # Palm database containing one uncompressed MOBI 6 HTML record.
        body = b"<html><body><p>synthetic record</p></body></html>"
        database = bytearray(96)
        database[60:68] = b"BOOKMOBI"
        header = bytearray(248)
        struct.pack_into(">HIIII", database, 76, 2, 96, 0, 96 + len(header), 1)
        struct.pack_into(">HHIHHI", header, 0, 1, 0, len(body), 1, 4096, 0)
        struct.pack_into(">4sIIIII", header, 16, b"MOBI", 232, 2, 65001, 1, 6)
        header[40:80] = b"\xff" * 40
        struct.pack_into(">IIII", header, 80, 2, 0, 0, 9)
        struct.pack_into(">I", header, 108, 2)
        struct.pack_into(">I", header, 244, 0xffffffff)
        path.write_bytes(database + header + body)
    elif path.suffix == ".msg":
        from extract_msg import OleWriter
        msg = OleWriter()
        msg.addEntry("__properties_version1.0", bytes(32))
        msg.addEntry("__substg1.0_1000001E", b"synthetic record")
        msg.write(str(path))
    else:
        path.write_text("synthetic record")
    result = batch_convert.convert_file(path, tmp_path / "out")
    assert result["status"] == "success", result
    output = Path(result["output"]).read_text().lower()
    assert "record" in output
    if kind in ("scan.pdf", "mixed.pdf"):
        assert "scanned record" in output
    if kind in ("text.pdf", "mixed.pdf"):
        assert "digital record" in output
    assert not path.with_suffix(".md").exists()
    attempts.assert_not_called()


@pytest.mark.parametrize("client", [core.OpenRouterClient, core.OpenAIClient,
                                    core.GoogleClient, core.AnthropicClient, core.DatalabClient])
def test_cloud_denied(client):
    with pytest.raises(PermissionError):
        client("test")


def test_disabled_switches_cannot_upload(tmp_path, monkeypatch):
    path = tmp_path / "test.pdf"
    make_pdf(path, ["text"])
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    client = core.DatalabClient("test")
    monkeypatch.delenv("DOC2MD_ALLOW_CLOUD")
    process = Mock(side_effect=AssertionError("unexpected upload"))
    monkeypatch.setattr(client, "process_document", process)
    core.DocumentConverter().convert_file(path, ai_client=client, use_ocr=False, use_ai=False)
    process.assert_not_called()


def test_failed_export_preserves_original(tmp_path, monkeypatch):
    path = tmp_path / "original.txt"
    path.write_text("original")
    assert batch_convert.convert_file(path, tmp_path, output_format="txt")["status"] == "error"
    assert path.read_text() == "original"
    out = path.with_suffix(".html")
    out.write_text("existing")

    def fail(text, target):
        Path(target).write_text("incomplete")
        return False
    monkeypatch.setattr(core.ExportManager, "to_html", fail)
    assert batch_convert.convert_file(path, tmp_path, output_format="html")["status"] == "error"
    assert out.read_text() == "existing"


def test_lazy_readers(tmp_path, monkeypatch):
    out = tmp_path / "note.docx"
    assert core.ExportManager.to_docx("synthetic record", out)
    converter = core.DocumentConverter()
    assert "synthetic record" in converter.convert_docx_to_markdown(out)[0]
    extracted = tmp_path / "mobi"
    extracted.mkdir()
    (extracted / "book.html").write_text("<p>synthetic record</p>")
    monkeypatch.setattr(core.get_mobi(), "extract", lambda path: (extracted, "book.html"))
    assert "synthetic record" in converter.convert_mobi_to_markdown("sample.mobi")[0]
    assert not extracted.exists()
    parser = Mock(return_value={"content": "parsed record"})
    monkeypatch.setattr(core.get_tika_parser(), "from_buffer", parser)
    assert converter.extract_text_tika(out) == "parsed record"
    assert parser.call_args.kwargs["serverEndpoint"] == "http://127.0.0.1:9998"


def test_nested_parallel_exports_and_collisions(tmp_path, monkeypatch):
    root, out = tmp_path / "in", tmp_path / "out"
    for name in ("a", "b"):
        (root / name).mkdir(parents=True)
        (root / name / "same.txt").write_text(name)
    monkeypatch.setattr("sys.argv", ["batch", str(root), "-o", str(out), "-r", "-w", "2"])
    assert batch_convert.main() == 0
    for name in ("a", "b"):
        assert (out / name / "same.md").read_text() == name
    (root / "a/same.eml").touch()
    assert batch_convert.main() == 1
    assert (out / "a/same.md").read_text() == "a"


def test_vision_fallback_and_partial(tmp_path, monkeypatch):
    path = tmp_path / "source.pdf"
    make_pdf(path, ["scan", "scan"])
    client = Mock()
    client.process_with_vision.side_effect = TimeoutError
    converter = core.DocumentConverter()
    ocr = Mock(side_effect=["recovered", ""])
    monkeypatch.setattr(converter, "ocr_page", ocr)
    text, _, info = converter.convert_file(path, use_vision=True, vision_model="vision",
                                            ai_client=client, use_ai=True)
    assert "recovered" in text and "Page 2 extraction failed" in text
    assert info["failed_pages"] == [2] and "vision failed" in info["warnings"][0]
    assert ocr.call_count == 2
    client.enhance_markdown.assert_not_called()


@pytest.mark.parametrize("fast", [True, False])
def test_table_of_contents_retained(tmp_path, fast):
    path = tmp_path / "source.pdf"
    make_pdf(path, ["text"])
    client = Mock()
    client.enhance_markdown.return_value = dict(content="Table of Contents", input_tokens=5, output_tokens=3)
    client.calculate_cost.return_value = 1
    text, _, info = core.DocumentConverter().convert_file(
        path, use_ai=True, ai_client=client, ai_model="example", use_pymupdf4llm=fast)
    assert "Table of Contents" in text and info["cost"] == 1


def test_docx_table_in_document_order(tmp_path):
    path = tmp_path / "table.docx"
    doc = docx.Document()
    doc.add_paragraph("Before table")
    table = doc.add_table(rows=2, cols=2)
    for row, cells in zip(table.rows, [("Name", "Value"), ("left|right", "42")]):
        for cell, value in zip(row.cells, cells):
            cell.text = value
    doc.add_paragraph("After table")
    doc.save(path)
    text, _, _ = core.DocumentConverter().convert_file(path)
    expected = "| Name | Value |\n| --- | --- |\n| left\\|right | 42 |"
    assert text.index("Before table") < text.index(expected) < text.index("After table")


@pytest.mark.parametrize("damage", ["error", "empty", "missing", "encoding"])
def test_epub_unreadable_item_warning(tmp_path, monkeypatch, damage):
    path = tmp_path / "sample.epub"
    make_book(path)
    book = epub.read_epub(str(path))
    if damage == "missing":
        book.spine.append(("missing", "yes"))
    else:
        item = epub.EpubHtml(uid="broken", file_name="broken.xhtml")
        item.get_content = Mock(return_value=b"" if damage == "empty" else b"<p>invalid \xff</p>",
                                side_effect=ValueError("private") if damage == "error" else None)
        book.add_item(item)
        book.spine.append(("broken", "yes"))
    monkeypatch.setattr(epub, "read_epub", lambda path: book)
    result = batch_convert.convert_file(path)
    assert "synthetic record" in Path(result["output"]).read_text()
    assert any("EPUB" in w and "3" in w for w in result["warnings"])
    assert "private" not in str(result["warnings"])


@pytest.mark.parametrize("tabula", [False, True])
def test_pdf_table_errors_warn(tmp_path, monkeypatch, tabula):
    path = tmp_path / "record.pdf"
    make_pdf(path, ["text"])
    reader = "get_tabula" if tabula else "get_pdfplumber"
    monkeypatch.setattr(core, reader, Mock(side_effect=RuntimeError("private")))
    _, _, metrics = core.DocumentConverter().convert_file(path, use_pymupdf4llm=False, use_tabula=tabula)
    assert any("table" in w.lower() for w in metrics["warnings"])
    assert "private" not in str(metrics["warnings"])


def test_image_extraction_errors_warn_and_existing_images_survive(tmp_path, monkeypatch):
    path = tmp_path / "scan.pdf"
    make_pdf(path, ["scan"])
    existing = tmp_path / "scan_images" / "page1_img1.png"
    existing.parent.mkdir()
    existing.write_bytes(b"original image")
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", Mock(return_value="scanned text"))
    monkeypatch.setattr(pymupdf.Document, "extract_image", Mock(side_effect=RuntimeError("private")))
    _, _, metrics = core.DocumentConverter().convert_file(path, extract_images=True)
    assert any("image" in w.lower() for w in metrics["warnings"])
    assert existing.read_bytes() == b"original image"
