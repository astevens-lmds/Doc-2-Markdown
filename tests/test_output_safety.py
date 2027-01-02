"""Batch and convert output safety (PR #9 review: blocking 2, high 6, high 7)."""
import json
import os
import unicodedata
from pathlib import Path

import pytest

import pdf_to_markdown as core
from doc2md import cli
from doc2md._paths import is_within
from doc2md.lab import synthetic


@pytest.fixture(autouse=True)
def fake_ocr(monkeypatch):
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", synthetic.FakeOcr())


def build(name, folder):
    return synthetic.build(synthetic.BY_NAME[name], folder)


def run(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out, err = capsys.readouterr()
    return code, out, err


def case_insensitive(folder):
    probe = folder / "CaseProbe"
    probe.mkdir()
    try:
        return (folder / "caseprobe").exists()
    finally:
        probe.rmdir()


# --- blocking 2: directory aliases -------------------------------------------------

def test_case_alias_output_is_the_input_and_is_refused(tmp_path, capsys):
    if not case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive volume (macOS default)")
    folder = tmp_path / "Demo"
    build("text_pdf", folder)
    sibling = folder / "record.txt"
    sibling.write_text("ORIGINAL SIBLING, not selected by -e .pdf")
    with pytest.raises(SystemExit):
        run(capsys, "batch", folder, "-o", tmp_path / "demo", "-e", ".pdf", "-f", "txt", "--overwrite")
    assert sibling.read_text() == "ORIGINAL SIBLING, not selected by -e .pdf"
    assert sorted(p.name for p in folder.iterdir()) == ["record.pdf", "record.txt"]


def test_unicode_normalisation_alias_is_refused(tmp_path, capsys):
    nfc = tmp_path / unicodedata.normalize("NFC", "Dossier Dé")
    nfd = tmp_path / unicodedata.normalize("NFD", "Dossier Dé")
    build("note_txt", nfc)
    if not nfd.exists():
        pytest.skip("volume distinguishes Unicode normalisation forms")
    with pytest.raises(SystemExit):
        run(capsys, "batch", nfc, "-o", nfd, "--overwrite")
    assert sorted(p.name for p in nfc.iterdir()) == ["note.txt"]


def test_identity_containment_helper(tmp_path):
    root = tmp_path / "Root"
    (root / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(root, target_is_directory=True)
    assert is_within(root / "sub" / "not-yet" / "file.md", root)
    assert is_within(tmp_path / "link" / "new", root)
    assert not is_within(tmp_path / "elsewhere", root)
    if case_insensitive(tmp_path):
        assert is_within(tmp_path / "root" / "SUB" / "x", root)


def test_markdown_link_to_the_input_root(tmp_path, capsys):
    folder = tmp_path / "case"
    build("text_pdf", folder)
    build("note_txt", folder)
    (folder / "markdown").symlink_to(folder, target_is_directory=True)
    # As the default destination it is the input itself: refused.
    with pytest.raises(SystemExit):
        run(capsys, "batch", folder, "-r")
    assert sorted(p.name for p in folder.iterdir()) == ["markdown", "note.txt", "record.pdf"]
    # With an explicit destination it hides nothing.
    code, out, _ = run(capsys, "batch", folder, "-r", "-o", tmp_path / "out", "--json")
    data = json.loads(out)
    assert code == 0 and data["succeeded"] == 2
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == [
        ".doc2md-exports.json", "note.md", "record.md"]


# --- high 6: batch must not drop sources -------------------------------------------

def test_sources_in_a_markdown_folder_are_converted(tmp_path, capsys):
    folder = tmp_path / "case"
    build("text_pdf", folder / "markdown")          # a genuine PDF the user filed there
    build("scan_pdf", folder)
    build("note_txt", folder / "markdown" / "memos")  # a genuine TXT, no matching source
    # A previous default run's TXT export, recorded in that folder's manifest.
    assert run(capsys, "batch", folder, "-e", ".pdf", "-f", "txt")[0] == 0
    exported = folder / "markdown" / "scan.txt"
    before = exported.read_text()
    code, out, _ = run(capsys, "batch", folder, "-r", "-o", tmp_path / "out", "-e", ".pdf", ".txt", "--json")
    data = json.loads(out)
    converted = sorted(Path(r["input"]).relative_to(folder).as_posix() for r in data["results"])
    assert code == 0 and converted == ["markdown/memos/note.txt", "markdown/record.pdf", "scan.pdf"]
    assert [Path(p).relative_to(folder).as_posix() for p in data["exports"]] == ["markdown/scan.txt"]
    assert (tmp_path / "out" / "markdown" / "record.md").is_file()
    assert exported.read_text() == before


def test_only_the_selected_destination_is_excluded(tmp_path, capsys):
    folder = tmp_path / "case"
    build("note_txt", folder)
    build("note_eml", folder / "converted")
    code, out, _ = run(capsys, "batch", folder, "-r", "-o", folder / "converted", "--json")
    data = json.loads(out)
    assert code == 0 and [os.path.basename(r["input"]) for r in data["results"]] == ["note.txt"]


# --- high 7: partial results never replace complete work ---------------------------

def partial_fax(folder):
    Path(folder).mkdir(parents=True, exist_ok=True)
    return synthetic.build_partial_fax(Path(folder) / "fax.pdf")


@pytest.fixture
def batch_in_process(monkeypatch):
    """batch runs Docling windows in child processes, where this module's fake OCR
    does not exist; keep them in this process so the fake can fail page 1."""
    import doc2md.engine as engine
    real = engine.Execution
    monkeypatch.setattr(engine, "Execution", lambda **kw: real(**{**kw, "min_parallel_windows": 3}))


def test_convert_partial_never_replaces_existing_output(tmp_path, capsys):
    source = partial_fax(tmp_path / "in")
    target = tmp_path / "out" / "fax.md"
    target.parent.mkdir()
    target.write_text("complete reviewed transcript")
    code, _, err = run(capsys, "convert", source, "-o", target, "--overwrite")
    assert code == cli.EXIT_PARTIAL
    assert target.read_text() == "complete reviewed transcript"
    partial = tmp_path / "out" / "fax.partial.md"
    assert "extraction failed" in partial.read_text() and "fax.partial.md" in err
    # A second partial run never replaces the first partial file either.
    code, _, _ = run(capsys, "convert", source, "-o", target, "--overwrite")
    assert code == cli.EXIT_PARTIAL and (tmp_path / "out" / "fax.partial (2).md").is_file()
    # Without an existing file the partial result still goes to a .partial name.
    fresh = tmp_path / "fresh" / "fax.md"
    fresh.parent.mkdir()
    assert run(capsys, "convert", source, "-o", fresh)[0] == cli.EXIT_PARTIAL
    assert sorted(p.name for p in fresh.parent.iterdir()) == ["fax.partial.md"]


def test_batch_partial_never_replaces_existing_output(tmp_path, capsys, batch_in_process):
    folder = tmp_path / "case"
    partial_fax(folder)
    build("note_txt", folder)
    existing = folder / "markdown" / "fax.md"
    existing.parent.mkdir()
    existing.write_text("complete reviewed transcript")
    code, out, _ = run(capsys, "batch", folder, "--overwrite", "--json")
    data = json.loads(out)
    assert code == 1 and data["failed"] == 1 and data["succeeded"] == 1
    partial = next(r for r in data["results"] if r["status"] == "partial")
    assert partial["output"].endswith("fax.partial.md") and "fax.md kept" in partial["error"]
    assert existing.read_text() == "complete reviewed transcript"


# --- PR #9 re-review, blocking 2: an output root that contains the input ------------

def test_ancestor_output_root_never_reenters_the_input(tmp_path, capsys, monkeypatch):
    # From the parent: batch cases -r -o . -e .pdf -f txt --overwrite. The nested
    # cases/cases/record.pdf maps to ./cases/record.txt, an unselected original.
    monkeypatch.chdir(tmp_path)
    build("text_pdf", tmp_path / "cases" / "cases")
    original = tmp_path / "cases" / "record.txt"
    original.write_text("ORIGINAL, not selected by -e .pdf")
    with pytest.raises(SystemExit):
        run(capsys, "batch", "cases", "-r", "-o", ".", "-e", ".pdf", "-f", "txt", "--overwrite")
    assert original.read_text() == "ORIGINAL, not selected by -e .pdf"
    # No new file inside the input tree either, with or without --overwrite.
    original.unlink()
    with pytest.raises(SystemExit):
        run(capsys, "batch", "cases", "-r", "-o", ".", "-e", ".pdf", "-f", "txt")
    assert not original.exists()
    assert sorted(p.name for p in (tmp_path / "cases").iterdir()) == ["cases"]


def test_ancestor_output_root_outside_the_input_tree_is_allowed(tmp_path, capsys, monkeypatch):
    # The same ancestor destination is fine while no target lands in the input.
    monkeypatch.chdir(tmp_path)
    build("note_txt", tmp_path / "cases")
    code, _, _ = run(capsys, "batch", "cases", "-o", ".")
    assert code == 0 and (tmp_path / "note.md").is_file()
    assert sorted(p.name for p in (tmp_path / "cases").iterdir()) == ["note.txt"]


# --- PR #9 re-review, high 6: provenance is verified, never guessed from stems ------

def test_an_authored_file_sharing_a_source_stem_is_converted(tmp_path, capsys):
    # record.pdf and an independently authored markdown/record.txt: the TXT is
    # a source, not an export, because no doc2md manifest vouches for it.
    folder = tmp_path / "case"
    build("text_pdf", folder)
    authored = folder / "markdown" / "record.txt"
    authored.parent.mkdir()
    authored.write_text("Counsel's own notes on the record.\n")
    code, out, _ = run(capsys, "batch", folder, "-r", "-e", ".txt", "-o", tmp_path / "out", "--json")
    data = json.loads(out)
    assert code == 0 and [Path(r["input"]).relative_to(folder).as_posix() for r in data["results"]] == [
        "markdown/record.txt"]
    assert data["exports"] == [] and data["skipped"] == []
    assert "Counsel's own notes" in (tmp_path / "out" / "markdown" / "record.md").read_text()


def test_a_verified_same_format_export_is_left_out_and_reported(tmp_path, capsys):
    # A real default TXT-to-TXT export: note.txt -> markdown/note.txt.
    folder = tmp_path / "case"
    build("note_txt", folder)
    assert run(capsys, "batch", folder, "-f", "txt")[0] == 0
    export = folder / "markdown" / "note.txt"
    assert export.is_file()
    code, out, err = run(capsys, "batch", folder, "-r", "-o", tmp_path / "out", "--json")
    data = json.loads(out)
    assert code == 0 and [os.path.basename(r["input"]) for r in data["results"]] == ["note.txt"]
    assert data["results"][0]["input"] == str(folder / "note.txt")
    assert data["exports"] == [str(export)] and "previous doc2md export" in err
    # Once edited, it is no longer the verified export: it is converted.
    export.write_text(export.read_text() + "Reviewer addendum.\n")
    code, out, _ = run(capsys, "batch", folder, "-r", "-o", tmp_path / "out2", "--json")
    data = json.loads(out)
    assert code == 0 and data["exports"] == []
    assert sorted(Path(r["input"]).relative_to(folder).as_posix() for r in data["results"]) == [
        "markdown/note.txt", "note.txt"]


def test_a_linked_manifest_is_ignored(tmp_path, capsys):
    folder = tmp_path / "case"
    build("note_txt", folder)
    assert run(capsys, "batch", folder, "-f", "txt")[0] == 0
    manifest = folder / "markdown" / ".doc2md-exports.json"
    elsewhere = tmp_path / "manifest.json"
    manifest.rename(elsewhere)
    manifest.symlink_to(elsewhere)
    code, out, _ = run(capsys, "batch", folder, "-r", "-o", tmp_path / "out", "--json")
    data = json.loads(out)
    assert code == 0 and data["exports"] == [] and len(data["results"]) == 2


# --- PR #9 re-review, high 7: partials always exclusive; replace only what was seen -

def test_batch_fresh_partial_uses_the_partial_name(tmp_path, capsys, batch_in_process):
    folder = tmp_path / "case"
    partial_fax(folder)
    code, out, _ = run(capsys, "batch", folder, "--json")
    data = json.loads(out)
    assert code == 1 and data["results"][0]["output"].endswith("fax.partial.md")
    assert sorted(p.name for p in (folder / "markdown").iterdir()) == [".doc2md-exports.json", "fax.partial.md"]
    # A second run numbers the next partial; nothing is replaced.
    code, out, _ = run(capsys, "batch", folder, "--overwrite", "--json")
    assert json.loads(out)["results"][0]["output"].endswith("fax.partial (2).md")


def _create_during_conversion(monkeypatch, module, target, text="completed by another writer"):
    import doc2md
    original = doc2md.api.convert

    def converting(*args, **kwargs):
        result = original(*args, **kwargs)
        if target.exists():
            target.unlink()  # replaced by a different file (new inode)
        target.write_text(text)
        return result
    monkeypatch.setattr(module, "convert", converting)


@pytest.mark.parametrize("existing", [False, True])
def test_convert_overwrite_replaces_only_the_file_it_checked(tmp_path, capsys, monkeypatch, existing):
    import doc2md
    source = build("note_txt", tmp_path / "in")
    target = tmp_path / "out" / "note.md"
    target.parent.mkdir()
    if existing:
        target.write_text("the file present when the command started")
    _create_during_conversion(monkeypatch, doc2md, target)
    code, _, err = run(capsys, "convert", source, "-o", target, "--overwrite")
    assert code == 1 and "changed during conversion" in err
    assert target.read_text() == "completed by another writer"
    assert sorted(p.name for p in target.parent.iterdir()) == ["note.md"]


@pytest.mark.parametrize("existing", [False, True])
def test_batch_overwrite_replaces_only_the_file_it_checked(tmp_path, capsys, monkeypatch, existing):
    from doc2md import batch
    folder = tmp_path / "case"
    build("note_txt", folder)
    target = folder / "markdown" / "note.md"
    target.parent.mkdir()
    if existing:
        target.write_text("the file present when the plan was made")
    _create_during_conversion(monkeypatch, batch, target)
    code, out, _ = run(capsys, "batch", folder, "--overwrite", "--json")
    data = json.loads(out)
    assert code == 1 and data["failed"] == 1 and "changed during conversion" in data["results"][0]["error"]
    assert target.read_text() == "completed by another writer"
    assert sorted(p.name for p in target.parent.iterdir()) == ["note.md"]


def test_overwrite_still_replaces_the_checked_file(tmp_path, capsys):
    source = build("note_txt", tmp_path / "in")
    target = tmp_path / "out" / "note.md"
    target.parent.mkdir()
    assert run(capsys, "convert", source, "-o", target)[0] == 0
    first = target.read_text()
    code, _, err = run(capsys, "convert", source, "-o", target, "--overwrite")
    assert code == 0 and "Telephone note" in target.read_text()
    assert sorted(p.name for p in target.parent.iterdir() if not p.name.startswith("._")) == [
        ".doc2md-exports.json", ".doc2md-replaced", "note.md"]   # (exFAT adds ._ metadata files)
    [backup] = [p for p in (target.parent / ".doc2md-replaced").iterdir()
                if not p.name.startswith("._")]   # the previous export, never deleted
    assert backup.read_text() == first and backup.name.startswith("note.replaced-20")
    assert f"Moved the previous note.md to {backup}" in err


def test_edit_during_publication_keeps_same_inode(tmp_path, capsys, monkeypatch):
    """An edit saved after the export was verified, just before it is moved aside, moves with
    the file (the same inode) into .doc2md-replaced/."""
    from doc2md import export
    source = build("note_txt", tmp_path / "in")
    target = tmp_path / "note.md"
    assert run(capsys, "convert", source, "-o", target)[0] == 0
    inode = target.stat().st_ino
    install = export._install

    def edit(stage, src, dst, *args, **kwargs):
        if Path(src) == target:
            with open(target, "a") as stream:
                stream.write("late edit")
        return install(stage, src, dst, *args, **kwargs)

    monkeypatch.setattr(export, "_install", edit)
    assert run(capsys, "convert", source, "-o", target, "--overwrite")[0] == 0
    [backup] = [p for p in (tmp_path / ".doc2md-replaced").iterdir() if not p.name.startswith("._")]
    assert backup.stat().st_ino == inode and backup.read_text().endswith("late edit")
    assert "late edit" not in target.read_text()


# --- PR #12 review, blocker 3: every page failed is a failure, never a partial -------

def test_batch_all_pages_failed_writes_nothing(tmp_path, capsys):
    folder = tmp_path / "case"
    build("failed_ocr_pdf", folder)
    code, out, _ = run(capsys, "batch", folder, "--json")
    data = json.loads(out)
    assert code == 1 and data["failed"] == 1
    entry = data["results"][0]
    assert entry["status"] == "error" and entry["error_code"] == "ALL_PAGES_FAILED" and entry["output"] is None
    assert "pages 1 failed" in entry["error"]
    assert not [p for p in (folder / "markdown").iterdir() if p.suffix == ".md"]
