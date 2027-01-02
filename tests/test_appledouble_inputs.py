"""macOS writes ``._name`` AppleDouble companions beside files copied to exFAT, FAT
or SMB volumes. They are metadata, not documents: batch and MCP folder conversion
must not take ``._record.pdf`` as input (it failed and made the batch exit 1).
Synthetic files only."""
import os

import pytest
import pymupdf

from doc2md import cli
from doc2md._paths import APPLEDOUBLE_MAGIC, is_appledouble


def _pdf(path, text):
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), text)
        pdf.save(path)


def _folder(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    _pdf(inputs / "record.pdf", "Synthetic record")
    (inputs / "._record.pdf").write_bytes(APPLEDOUBLE_MAGIC + b"\x00\x02\x00\x00Mac OS X" + b"\x00" * 64)
    _pdf(inputs / "._named.pdf", "A real PDF whose name starts with dot underscore")
    return inputs


def test_detector_checks_the_header_not_just_the_name(tmp_path):
    inputs = _folder(tmp_path)
    assert is_appledouble(inputs / "._record.pdf")
    assert not is_appledouble(inputs / "._named.pdf")
    assert not is_appledouble(inputs / "record.pdf")
    (inputs / "._link.pdf").symlink_to(inputs / "._record.pdf")
    assert not is_appledouble(inputs / "._link.pdf")


def test_batch_leaves_out_appledouble_companions(tmp_path, capsys):
    inputs = _folder(tmp_path)
    out = tmp_path / "out"
    assert cli.main(["batch", str(inputs), "-o", str(out)]) == 0
    capsys.readouterr()
    assert sorted(os.listdir(out)) == ["._named.md", ".doc2md-exports.json", "record.md"]


def test_mcp_folder_plan_leaves_out_appledouble_companions(tmp_path, monkeypatch):
    from doc2md import mcp_documents
    from doc2md.security import Limits, PathPolicy, private_dir
    inputs = _folder(tmp_path)
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(tmp_path))
    policy = PathPolicy(private_dir(tmp_path / "private"), Limits(), [tmp_path])
    spec = mcp_documents.plan(policy, dict(mode="local_ocr", folder=str(inputs), output_dir=str(tmp_path / "out"),
                                           recursive=False, extensions=[], overwrite=False, skip_existing=False,
                                           max_files=100))
    assert sorted(os.path.basename(i["source"]) for i in spec["items"]) == ["._named.pdf", "record.pdf"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="NTFS has no FIFO directory entries")
def test_a_fifo_named_like_a_companion_never_blocks(tmp_path):
    fifo = tmp_path / "._waiting.pdf"
    os.mkfifo(fifo)
    assert not is_appledouble(fifo)   # returns at once instead of waiting for a writer


def test_mcp_never_reads_a_hard_linked_candidate(tmp_path, monkeypatch):
    """A hard-linked ._x.pdf is rejected by the regular-file check before any byte is read."""
    from doc2md import _paths, mcp_documents
    from doc2md.security import Limits, PathPolicy, private_dir
    inputs = _folder(tmp_path)
    os.link(inputs / "._record.pdf", tmp_path / "elsewhere")
    monkeypatch.setenv("DOC2MD_ALLOWED_ROOTS", str(tmp_path))
    policy = PathPolicy(private_dir(tmp_path / "private"), Limits(), [tmp_path])
    seen = []
    real = _paths.is_appledouble
    monkeypatch.setattr(mcp_documents, "is_appledouble", lambda name, dir_fd=None: seen.append(name) or real(name, dir_fd))
    spec = mcp_documents.plan(policy, dict(mode="local_ocr", folder=str(inputs), output_dir=str(tmp_path / "out"),
                                           recursive=False, extensions=[], overwrite=False, skip_existing=False,
                                           max_files=100))
    assert "._record.pdf" not in seen
    assert sum(1 for i in spec["items"] if i.get("skip")) == 1


def test_detector_never_reads_a_hard_linked_file(tmp_path):
    inputs = _folder(tmp_path)
    os.link(inputs / "._record.pdf", tmp_path / "other")
    assert not is_appledouble(inputs / "._record.pdf")
