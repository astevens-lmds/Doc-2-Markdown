"""doc2md CLI: convert | batch | inspect | lab."""
import errno
import json
import subprocess
import sys
from pathlib import Path

import pytest

import pdf_to_markdown as core
from doc2md import cli
from doc2md.lab import snapshot as lab_snapshot
from doc2md.lab import synthetic

CASES = Path(__file__).parent / "golden" / "cases"


@pytest.fixture(autouse=True)
def fake_ocr(monkeypatch):
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", synthetic.FakeOcr())


def build(name, folder):
    return synthetic.build(synthetic.BY_NAME[name], folder)


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_convert_to_stdout_matches_golden(tmp_path, capsys):
    source = build("text_pdf", tmp_path)
    code, out, _ = run(capsys, "convert", str(source))
    assert code == 0 and out == (CASES / "text_pdf" / "output.md").read_text()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["record.pdf"]  # nothing written


def test_convert_json_is_the_only_stdout(tmp_path, capsys):
    source = build("blank_page_pdf", tmp_path)
    code, out, _ = run(capsys, "convert", str(source), "--json")
    data = json.loads(out)
    assert code == 0 and data["status"] == "ok" and data["method"] == "pymupdf4llm"
    assert [p["status"] for p in data["pages"]] == ["ok", "blank", "ok"]
    assert data["markdown"] == (CASES / "blank_page_pdf" / "output.md").read_text()


def test_convert_output_never_clobbers(tmp_path, capsys):
    source = build("note_txt", tmp_path / "in")
    target = tmp_path / "out" / "note.md"
    target.parent.mkdir()
    target.write_text("attorney notes")
    code, _, err = run(capsys, "convert", str(source), "-o", str(target))
    assert code == 1 and "--overwrite" in err and target.read_text() == "attorney notes"
    code, _, _ = run(capsys, "convert", str(source), "-o", str(target), "--overwrite")
    assert code == 1 and target.read_text() == "attorney notes"
    target.unlink()
    assert run(capsys, "convert", str(source), "-o", str(target))[0] == 0
    assert run(capsys, "convert", str(source), "-o", str(target), "--overwrite")[0] == 0
    target.write_text("edited")
    assert run(capsys, "convert", str(source), "-o", str(target), "--overwrite")[0] == 1
    assert target.read_text() == "edited"
    code, _, _ = run(capsys, "convert", str(source), "-o", str(target.parent), "-f", "html")
    assert code == 0 and (target.parent / "note.html").is_file()
    code, _, err = run(capsys, "convert", str(source), "-o", str(source), "--overwrite")
    assert code == 1 and "same file" in err


def test_convert_partial_and_errors(tmp_path, capsys):
    (tmp_path / "p").mkdir()
    code, out, err = run(capsys, "convert", str(synthetic.build_partial_fax(tmp_path / "p" / "fax.pdf")))
    assert code == cli.EXIT_PARTIAL and "extraction failed" in out and "Partial: pages 1 failed" in err
    # Every page failed: a failure, not a partial result, and nothing is written.
    code, out, err = run(capsys, "convert", str(build("failed_ocr_pdf", tmp_path / "f")))
    assert code == cli.EXIT_FAILED and not out and "No page could be converted: pages 1 failed" in err
    target = tmp_path / "f" / "fax.md"
    code, out, err = run(capsys, "convert", str(tmp_path / "f" / "fax.pdf"), "-o", str(target), "--json")
    assert code == cli.EXIT_FAILED and json.loads(out)["error"]["code"] == "ALL_PAGES_FAILED"
    assert json.loads(out)["error"]["failed_ranges"] == "1"
    assert sorted(p.name for p in target.parent.iterdir()) == ["fax.pdf"]
    code, out, _ = run(capsys, "convert", str(build("encrypted_pdf", tmp_path / "e")), "--json")
    assert code == 1 and json.loads(out)["error"]["code"] == "ENCRYPTED"
    code, _, err = run(capsys, "convert", str(tmp_path / "missing.pdf"))
    assert code == 1 and "not found" in err


def test_batch_separate_folder_skip_and_overwrite(tmp_path, capsys):
    folder = tmp_path / "case"
    build("note_txt", folder)
    build("note_eml", folder)
    notes = folder / "note.md"
    notes.write_text("ATTORNEY NOTES")
    code, out, _ = run(capsys, "batch", str(folder), "--json")
    data = json.loads(out)
    assert code == 0 and data["succeeded"] == 2 and notes.read_text() == "ATTORNEY NOTES"
    assert (folder / "markdown" / "note.md").is_file() and (folder / "markdown" / "request.md").is_file()
    edited = folder / "markdown" / "note.md"
    edited.write_text("edited output")
    code, out, _ = run(capsys, "batch", str(folder))
    assert code == 0 and "Skipping existing output" in out and edited.read_text() == "edited output"
    code, _, _ = run(capsys, "batch", str(folder), "--overwrite")
    assert code == 1 and edited.read_text() == "edited output"
    with pytest.raises(SystemExit):
        cli.main(["batch", str(folder), "-o", str(folder)])


def test_batch_publishes_without_hard_links(tmp_path, capsys, monkeypatch):
    """exFAT/FAT/SMB refuse os.link; publishing falls back to an exclusive create."""
    def no_links(*_args, **_kwargs):
        raise OSError(errno.ENOTSUP, "Operation not supported")
    monkeypatch.setattr(core.os, "link", no_links)
    folder = tmp_path / "usb"
    build("note_txt", folder)
    code, _, _ = run(capsys, "batch", str(folder), "-o", str(tmp_path / "out"))
    assert code == 0 and "Telephone note" in (tmp_path / "out" / "note.md").read_text()


def test_batch_ignores_previous_default_output_tree(tmp_path, capsys):
    folder = tmp_path / "case"
    build("note_txt", folder)
    assert run(capsys, "batch", str(folder), "-r")[0] == 0
    code, out, _ = run(capsys, "batch", str(folder), "-r", "-o", str(tmp_path / "elsewhere"))
    assert code == 0 and "Found 1 file" in out
    assert (tmp_path / "elsewhere" / "note.md").is_file()


def test_inspect(tmp_path, capsys):
    code, out, _ = run(capsys, "inspect", str(build("mixed_pdf", tmp_path)))
    assert code == 0 and "scan_standard    2" in out and "digital_clean    1, 3" in out
    code, out, _ = run(capsys, "inspect", str(build("mixed_pdf", tmp_path)), "--json")
    data = json.loads(out)
    assert data["scanned_pages"] == [2]
    assert [p["triage"] for p in data["pages"]] == ["digital_clean", "scan_standard", "digital_clean"]
    assert data["triage_counts"]["digital_clean"] == 2 and data["triage_counts"]["scan_standard"] == 1


def test_lab_snapshot_score_and_gate(tmp_path, capsys):
    samples = tmp_path / "private"
    build("text_pdf", samples)
    build("tables_docx", samples)
    (samples / "summary.docx.expect.json").write_text(json.dumps({"contains": ["Discharge Summary"]}))
    code, out, _ = run(capsys, "lab", "snapshot", str(samples), "--out", str(tmp_path / "a"))
    assert code == 0 and "files 2: 2 ok" in out
    assert run(capsys, "lab", "snapshot", str(samples), "--out", str(tmp_path / "b"))[0] == 0
    code, out, _ = run(capsys, "lab", "score", str(tmp_path / "b"), "--against", str(tmp_path / "a"))
    assert code == 0 and "2 same" in out and "summary.docx" not in out and "record.pdf" not in out
    code, out, _ = run(capsys, "lab", "score", str(tmp_path / "b"), "--show-names")
    assert code == 0

    # A drop in recall against the baseline fails the gate.
    record = json.loads((tmp_path / "a" / "snapshot.json").read_text())
    for entry in record["files"].values():
        if entry["name"] == "record.pdf":
            entry["recall"] = 1.5
    (tmp_path / "a" / "snapshot.json").write_text(json.dumps(record))
    code, out, _ = run(capsys, "lab", "score", str(tmp_path / "b"), "--against", str(tmp_path / "a"))
    assert code == 1 and "REGRESSION" in out

    # A failing expect.json beside a sample fails too.
    (samples / "summary.docx.expect.json").write_text(json.dumps({"contains": ["Not in the file"]}))
    assert run(capsys, "lab", "snapshot", str(samples), "--out", str(tmp_path / "c"))[0] == 0
    code, out, _ = run(capsys, "lab", "score", str(tmp_path / "c"))
    assert code == 1 and "contains[0]" in out and "Not in the file" not in out
    code, out, _ = run(capsys, "lab", "score", str(tmp_path / "c"), "--show-names")
    assert code == 1 and "missing text 'Not in the file'" in out


def test_lab_refuses_repo_and_sample_folders(tmp_path, capsys):
    samples = tmp_path / "private"
    build("note_txt", samples)
    repo_out = Path(__file__).parents[1] / "lab-output-must-not-exist"
    code, _, err = run(capsys, "lab", "snapshot", str(samples), "--out", str(repo_out))
    assert code == 1 and "outside any git repository" in err and not repo_out.exists()
    code, _, err = run(capsys, "lab", "snapshot", str(samples), "--out", str(samples / "snap"))
    assert code == 1 and "apart" in err
    assert lab_snapshot.git_root(lab_snapshot.default_lab_dir()) is None


def test_module_entry_point():
    out = subprocess.run([sys.executable, "-m", "doc2md", "--version"], capture_output=True, text=True,
                         check=True)
    assert out.stdout.startswith("doc2md 3.4.0a3")
