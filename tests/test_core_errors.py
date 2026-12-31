"""Typed errors, cancellation and the source hash (PR #9 review, medium 11)."""
import hashlib
import os
from unittest.mock import Mock

import pytest

import doc2md
import pdf_to_markdown as core
from doc2md.lab import synthetic


def build(name, folder):
    return synthetic.build(synthetic.BY_NAME[name], folder)


def long_epub(path):
    from ebooklib import epub
    book = epub.EpubBook()
    book.set_identifier("synthetic-long")
    book.set_title("Synthetic Manual")
    book.set_language("en")
    chapters = []
    for number in range(4):
        chapter = epub.EpubHtml(title=f"Part {number}", file_name=f"part{number}.xhtml")
        body = "".join(f"<p>Synthetic procedure {number}-{n} for routine filing.</p>" for n in range(300))
        chapter.content = f"<h1>Part {number}</h1>{body}"
        book.add_item(chapter)
        chapters.append(chapter)
    book.toc = chapters
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", *chapters]
    epub.write_epub(str(path), book)
    return path


def test_epub_ai_cleanup_stops_when_cancelled(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "verify_local_model", Mock())
    token, calls = doc2md.CancelToken(), []

    def complete(self, prompt, model, image=None):
        calls.append(model)
        token.cancel()  # cancel during the first AI call
        return {"content": "cleaned", "input_tokens": 1, "output_tokens": 1}
    monkeypatch.setattr(core.OpenRouterClient, "_complete", complete)
    source = long_epub(tmp_path / "manual.epub")
    options = doc2md.ConvertOptions(ai=doc2md.AiOptions(model="llama-local"))
    with pytest.raises(doc2md.Cancelled):
        doc2md.convert(source, options, cancel=token)
    assert len(calls) == 1


def test_source_removed_during_conversion_is_a_typed_error(tmp_path, monkeypatch):
    source = build("note_txt", tmp_path)
    original = core.DocumentConverter.convert_txt_to_markdown

    def read_then_remove(self, path):
        result = original(self, path)
        os.unlink(path)
        return result
    monkeypatch.setattr(core.DocumentConverter, "convert_txt_to_markdown", read_then_remove)
    with pytest.raises(doc2md.SourceUnreadable) as caught:
        doc2md.convert(source)
    assert isinstance(caught.value, doc2md.Doc2MdError) and caught.value.code == "UNREADABLE"


def test_hash_describes_the_converted_bytes(tmp_path, monkeypatch):
    source = build("note_txt", tmp_path)
    result = doc2md.convert(source)
    assert result.source.sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    assert result.source.size_bytes == source.stat().st_size
    original = core.DocumentConverter.convert_txt_to_markdown

    def edited_meanwhile(self, path):
        with open(path, "a", encoding="utf-8") as stream:
            stream.write("Added while converting.\n")
        return original(self, path)
    monkeypatch.setattr(core.DocumentConverter, "convert_txt_to_markdown", edited_meanwhile)
    with pytest.raises(doc2md.SourceUnreadable, match="changed during conversion"):
        doc2md.convert(source)


def test_reader_os_errors_are_typed(tmp_path, monkeypatch):
    source = build("note_txt", tmp_path)

    def vanished(self, path):
        raise FileNotFoundError(2, "No such file or directory", str(path))
    monkeypatch.setattr(core.DocumentConverter, "convert_txt_to_markdown", vanished)
    with pytest.raises(doc2md.SourceUnreadable):
        doc2md.convert(source)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_unreadable_sources_are_typed_for_convert_and_inspect(tmp_path):
    source = build("note_txt", tmp_path / "t")
    pdf = build("text_pdf", tmp_path / "p")
    for path in (source, pdf):
        path.chmod(0)
    try:
        with pytest.raises(doc2md.SourceUnreadable):
            doc2md.convert(source)
        with pytest.raises(doc2md.SourceUnreadable):
            doc2md.inspect(source)
        with pytest.raises(doc2md.SourceUnreadable):
            doc2md.inspect(pdf)
    finally:
        source.chmod(0o600)
        pdf.chmod(0o600)
    with pytest.raises(doc2md.DocumentNotFound):
        doc2md.inspect(tmp_path / "missing.pdf")
    with pytest.raises(doc2md.DocumentNotFound):
        doc2md.inspect(tmp_path)


def test_inspect_hash_matches_bytes(tmp_path):
    pdf = build("mixed_pdf", tmp_path)
    report = doc2md.inspect(pdf)
    assert report.source.sha256 == hashlib.sha256(pdf.read_bytes()).hexdigest()
