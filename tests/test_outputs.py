from pathlib import Path
from unittest.mock import Mock

import pytest

import batch_convert
import pdf_to_markdown as core
from .test_safety import make_pdf


@pytest.mark.parametrize("fmt, suffix", [("markdown", "md"), ("txt", "txt")])
def test_batch_protects_notes_and_skips_existing_outputs(tmp_path, monkeypatch, capsys, fmt, suffix):
    make_pdf(tmp_path / "report.pdf", ["text"])
    notes = tmp_path / f"report.{suffix}"
    notes.write_text("original notes")
    args = ["batch", str(tmp_path), "--format", fmt, "--extensions", ".pdf"]
    monkeypatch.setattr("sys.argv", args)
    assert batch_convert.main() == 0
    assert notes.read_text() == "original notes"
    assert (tmp_path / "markdown" / notes.name).is_file()

    out = tmp_path / "exports"
    out.mkdir()
    existing = out / notes.name
    existing.write_text("edited output")
    args.extend(["-o", str(out)])
    convert = Mock(side_effect=AssertionError("should skip in preflight"))
    monkeypatch.setattr(batch_convert, "convert_file", convert)
    assert batch_convert.main() == 0
    convert.assert_not_called()
    assert "Skipping existing" in capsys.readouterr().out
    assert existing.read_text() == "edited output"


def test_publish_race_and_explicit_overwrite(tmp_path, monkeypatch):
    source, target = tmp_path / "sample.txt", tmp_path / "sample.html"
    source.write_text("source")

    def concurrent_export(content, staged):
        target.write_text("created during export")
        Path(staged).write_text("html")
        return True

    monkeypatch.setattr(core.ExportManager, "to_html", concurrent_export)
    with pytest.raises(FileExistsError):
        core.publish_output(source, target, "converted", "html")
    assert target.read_text() == "created during export"
    core.publish_output(source, target, "replacement", overwrite=True)
    assert target.read_text() == "replacement"
    with pytest.raises(ValueError):
        core.publish_output(source, source, "replacement", overwrite=True)


def test_desktop_rerun(tmp_path):
    source = tmp_path / "report.pdf"
    from .test_blank_pages import separator_pdf
    separator_pdf(source)
    folder = tmp_path / "Markdown Converted Files"
    folder.mkdir()
    original = folder / "report.md"
    original.write_text("keep edits")
    gui = Mock(is_paused=False, cancel_requested=False, config={}, converter=core.DocumentConverter(),
               latest_outputs={})
    gui.output_format.get.return_value = "markdown"
    for option in ("extract_images", "use_ocr", "use_tables", "use_vision", "wrap_xml"):
        getattr(gui, option).get.return_value = False
    item = dict(id="row", input_path=str(source), filename=source.name, output_path=str(original))
    for number in (2, 3):
        ok, _ = core.PDFToMarkdownApp.process_single_file(gui, item, False, None, None, None, None)
        assert ok
        assert original.read_text() == "keep edits"
        latest = folder / f"report ({number}).md"
        assert gui.latest_outputs[str(source)] == latest
        assert "Ordinary body text on page 3." in latest.read_text()


def test_recursive_batch_ignores_output_tree(tmp_path, monkeypatch):
    (tmp_path / "note.txt").write_text("source")
    monkeypatch.setattr("sys.argv", ["batch", str(tmp_path), "-r", "-f", "txt"])
    for _ in range(2):
        assert batch_convert.main() == 0
    assert (tmp_path / "markdown/note.txt").read_text() == "source"
    assert not (tmp_path / "markdown/markdown").exists()


def test_publish_without_hard_links_never_replaces(tmp_path, monkeypatch):
    """exFAT/FAT32/some SMB shares refuse os.link (errno 45/EPERM)."""
    import errno

    def no_links(*_args, **_kwargs):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(core.os, "link", no_links)
    source, target = tmp_path / "report.pdf", tmp_path / "report.md"
    source.write_text("source")
    assert core.publish_output(source, target, "first") == target
    assert target.read_text() == "first"
    with pytest.raises(FileExistsError):
        core.publish_output(source, target, "second")
    assert target.read_text() == "first"
    second = core.publish_output(source, target, "second", unique=True)
    assert second.name == "report (2).md" and second.read_text() == "second"
    assert target.read_text() == "first"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["report (2).md", "report.md", "report.pdf"]
