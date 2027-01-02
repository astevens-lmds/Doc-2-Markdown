"""Lab containment, redaction and gate (PR #9 review: blocking 2-5, medium 10)."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from tests.private_access import private_mode

import pdf_to_markdown as core
from doc2md import cli
from doc2md.lab import snapshot as lab_snapshot
from doc2md.lab import synthetic

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def fake_ocr(monkeypatch):
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", synthetic.FakeOcr())


@pytest.fixture
def lab_dir(tmp_path, monkeypatch):
    lab = tmp_path / "home" / "lab"
    monkeypatch.setenv("DOC2MD_LAB_DIR", str(lab))
    return lab


def build(name, folder):
    return synthetic.build(synthetic.BY_NAME[name], folder)


def run(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out, err = capsys.readouterr()
    return code, out, err


def mode(path):
    return private_mode(Path(path))


def all_text(folder):
    return "".join(p.read_text(errors="ignore") for p in Path(folder).rglob("*") if p.is_file())


# --- blocking 2: lab --out aliases -------------------------------------------------

def test_snapshot_out_inside_samples_by_case_alias_is_refused(tmp_path, capsys):
    samples = tmp_path / "Samples"
    build("note_txt", samples)
    if not (tmp_path / "samples").exists():
        pytest.skip("needs a case-insensitive volume (macOS default)")
    code, _, err = run(capsys, "lab", "snapshot", samples, "--out", tmp_path / "samples" / "out")
    assert code == 1 and "apart" in err
    assert sorted(p.name for p in samples.iterdir()) == ["note.txt"]


# --- blocking 3: lab fixtures --------------------------------------------------------

def test_fixtures_refuse_an_existing_destination_with_planted_links(tmp_path, capsys):
    outside = tmp_path / "unrelated.txt"
    outside.write_text("unrelated file")
    out = tmp_path / "fixtures"
    (out / "note_txt").mkdir(parents=True)
    (out / "note_txt" / "note.txt").symlink_to(outside)
    code, _, err = run(capsys, "lab", "fixtures", out)
    assert code == 1 and "already exists" in err
    assert outside.read_text() == "unrelated file"
    assert sorted(p.name for p in out.rglob("*")) == ["note.txt", "note_txt"]


def test_fixtures_refuse_a_linked_or_repository_destination(tmp_path, capsys):
    (tmp_path / "target").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "target")
    assert run(capsys, "lab", "fixtures", tmp_path / "link")[0] == 1
    (tmp_path / "dangling").symlink_to(tmp_path / "missing")
    assert run(capsys, "lab", "fixtures", tmp_path / "dangling")[0] == 1
    assert not (tmp_path / "missing").exists() and not any((tmp_path / "target").iterdir())
    in_repo = REPO / "fixtures-must-not-exist"
    code, _, err = run(capsys, "lab", "fixtures", in_repo)
    assert code == 1 and "outside any git repository" in err and not in_repo.exists()


def test_fixtures_into_a_fresh_private_folder(tmp_path, capsys):
    out = tmp_path / "fixtures"
    code, stdout, _ = run(capsys, "lab", "fixtures", out)
    assert code == 0 and mode(out) == 0o700
    assert sorted(p.name for p in out.iterdir()) == sorted(f.name for f in synthetic.FIXTURES)
    assert (out / "note_txt" / "note.txt").read_text() == synthetic.TXT_BODY
    assert "note_txt:" in stdout


# --- blocking 4: containment -------------------------------------------------------

def test_linked_samples_and_sidecars_are_not_followed(tmp_path, capsys):
    secret = tmp_path / "outside" / "secret.txt"
    secret.parent.mkdir()
    secret.write_text("OUTSIDE TEXT that must stay out of the snapshot")
    samples = tmp_path / "samples"
    build("note_txt", samples)
    (samples / "linked.txt").symlink_to(secret)
    (samples / "linked-dir").symlink_to(secret.parent, target_is_directory=True)
    sidecar_target = tmp_path / "outside" / "expect.json"
    sidecar_target.write_text(json.dumps({"contains": ["OUTSIDE SIDECAR"]}))
    (samples / "note.txt.expect.json").symlink_to(sidecar_target)
    out = tmp_path / "snap"
    assert run(capsys, "lab", "snapshot", samples, "--out", out)[0] == 0
    record = lab_snapshot.load(out)
    assert [e["name"] for e in record["files"].values()] == ["note.txt"]
    assert "OUTSIDE" not in all_text(out)
    (entry,) = record["files"].values()
    assert entry["expect_failures"] == [{"type": "expect.json", "index": 0}]


def test_label_must_be_one_plain_name(tmp_path, capsys, lab_dir):
    samples = tmp_path / "samples"
    build("note_txt", samples)
    for label in ("../elsewhere", "a/b", "..", ".hidden", ""):
        code, _, err = run(capsys, "lab", "snapshot", samples, "--label", label)
        assert code == 1 and "plain name" in err, label
    assert not (tmp_path / "home" / "elsewhere-").exists() and not lab_dir.exists()
    assert not list((tmp_path / "home").glob("elsewhere*"))
    code, _, err = run(capsys, "lab", "snapshot", samples, "--label", "baseline-1.0")
    assert code == 0
    (snap,) = lab_dir.iterdir()
    assert snap.name.startswith("baseline-1.0-")
    assert mode(lab_dir) == mode(lab_dir.parent) == mode(snap) == mode(snap / "outputs") == 0o700
    assert {mode(p) for p in snap.rglob("*") if p.is_file()} == {0o600}


def make_snapshot(folder, files, outputs=None):
    (folder / "outputs").mkdir(parents=True)
    (folder / "snapshot.json").write_text(json.dumps({"doc2md_snapshot": 1, "files": files}))
    for fid, text in (outputs or {}).items():
        (folder / "outputs" / f"{fid}.md").write_text(text)


def test_manifest_ids_are_validated_on_load(tmp_path, capsys):
    canary = tmp_path / "canary.md"
    canary.write_text("CANARY OUTSIDE BOTH SNAPSHOTS\n")
    entry = {"status": "ok", "sha256": "a"}
    make_snapshot(tmp_path / "a", {"../canary": entry})
    make_snapshot(tmp_path / "b", {"../canary": dict(entry, sha256="b")})
    code, out, err = run(capsys, "lab", "score", tmp_path / "b", "--against", tmp_path / "a")
    assert code == 1 and "Invalid snapshot manifest" in err and "CANARY" not in out + err
    for bad in ("ABCDEF012345", "0123456789a", "0123456789abc", "0123456789a/"):
        make_snapshot(tmp_path / bad.replace("/", "_"), {bad: entry})
        with pytest.raises(ValueError):
            lab_snapshot.load(tmp_path / bad.replace("/", "_"))


def test_compare_never_reads_linked_outputs(tmp_path):
    canary = tmp_path / "canary.md"
    canary.write_text("one\ntwo\nthree\n")
    fid = "0123456789ab"
    make_snapshot(tmp_path / "a", {fid: {"status": "ok", "sha256": "a"}}, {fid: "one\n"})
    make_snapshot(tmp_path / "b", {fid: {"status": "ok", "sha256": "b"}})
    (tmp_path / "b" / "outputs" / f"{fid}.md").symlink_to(canary)
    report = lab_snapshot.compare(tmp_path / "b", tmp_path / "a")
    assert report["changed"] == [{"id": fid, "added": 0, "removed": 0}]


def test_existing_snapshot_folder_must_be_empty_and_real(tmp_path, capsys):
    samples = tmp_path / "samples"
    build("note_txt", samples)
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    code, _, err = run(capsys, "lab", "snapshot", samples, "--out", tmp_path / "link")
    assert code == 1 and not any((tmp_path / "real").iterdir())


# --- blocking 5: redaction ---------------------------------------------------------

def test_reports_show_only_ids_and_assertion_types(tmp_path, capsys):
    samples = tmp_path / "samples"
    build("text_pdf", samples)
    (samples / "record.pdf.expect.json").write_text(json.dumps(
        {"absent": ["record.pdf"], "contains": ["Private phrase about the client"]}))
    out = tmp_path / "snap"
    code, stdout, err = run(capsys, "lab", "snapshot", samples, "--out", out)
    assert code == 0 and "record.pdf" not in stdout + err and "Private phrase" not in stdout + err
    for args in ((), ("--json",)):
        code, stdout, err = run(capsys, "lab", "score", out, *args)
        assert code == 1
        assert "record.pdf" not in stdout + err and "Private phrase" not in stdout + err
        assert "absent[0]" in stdout and "contains[0]" in stdout
    code, stdout, _ = run(capsys, "lab", "score", out, "--show-names")
    assert "unexpected text 'record.pdf'" in stdout and "Private phrase" in stdout
    # The literal text stays in the private snapshot.
    assert "Private phrase" in (out / "snapshot.json").read_text()


# --- medium 10: the gate checks status and errors on every outcome -----------------

def test_gate_fails_on_crashes_errors_and_unexpected_success(tmp_path, capsys):
    samples = tmp_path / "samples"
    samples.mkdir()
    (samples / "broken.pdf").write_bytes(b"%PDF-1.7 not really a PDF")
    (samples / "broken.pdf.expect.json").write_text(json.dumps({"status": "ok"}))
    build("note_txt", samples)
    (samples / "note.txt.expect.json").write_text(json.dumps({"error": "CorruptDocument"}))
    out = tmp_path / "snap"
    assert run(capsys, "lab", "snapshot", samples, "--out", out)[0] == 0
    record = lab_snapshot.load(out)
    failures = {e["name"]: [f["type"] for f in e["expect_failures"]] for e in record["files"].values()}
    assert failures == {"broken.pdf": ["error", "status"], "note.txt": ["error"]}
    code, stdout, _ = run(capsys, "lab", "score", out)
    assert code == 1 and "expect.json failures 3" in stdout

    # An expected error that happens is not a failure (class name or code).
    for expected in ("CorruptDocument", "CORRUPT", "ValueError"):
        (samples / "broken.pdf.expect.json").write_text(json.dumps({"error": expected}))
        (samples / "note.txt.expect.json").unlink(missing_ok=True)
        snap = tmp_path / f"ok-{expected}"
        assert run(capsys, "lab", "snapshot", samples, "--out", snap)[0] == 0
        assert run(capsys, "lab", "score", snap)[0] == 0, expected


# --- PR #9 re-review, blocking 4: lab races ------------------------------------------

SECRET = "OUTSIDE TEXT that must stay out of the snapshot"


def outside_secret(tmp_path):
    secret = tmp_path / "outside" / "note.txt"
    secret.parent.mkdir(exist_ok=True)
    secret.write_text(SECRET + "\n")
    return secret


def test_sample_swapped_for_a_link_during_the_run_is_refused(tmp_path):
    secret = outside_secret(tmp_path)
    samples = tmp_path / "samples"
    note = build("note_txt", samples)

    def swap(index, total, fid):
        note.unlink()
        note.symlink_to(secret)
    out = lab_snapshot.snapshot(samples, tmp_path / "snap", progress=swap)
    (entry,) = lab_snapshot.load(out)["files"].values()
    assert entry["status"] == "error" and entry["error"] == "UNSAFE_SOURCE"
    assert "OUTSIDE" not in all_text(out)


def test_sample_folder_swapped_for_a_link_during_the_run_is_refused(tmp_path):
    secret = outside_secret(tmp_path)
    samples = tmp_path / "samples"
    build("note_txt", samples / "sub")

    def swap(index, total, fid):
        (samples / "sub").rename(samples.parent / "sub-moved")
        (samples / "sub").symlink_to(secret.parent, target_is_directory=True)
    out = lab_snapshot.snapshot(samples, tmp_path / "snap", progress=swap)
    (entry,) = lab_snapshot.load(out)["files"].values()
    assert entry["status"] == "error" and entry["error"] == "UNSAFE_SOURCE"
    assert "OUTSIDE" not in all_text(out)


def test_outputs_folder_swapped_for_a_link_redirects_nothing(tmp_path):
    samples = tmp_path / "samples"
    build("note_txt", samples)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    out = tmp_path / "snap"

    def swap(index, total, fid):
        if os.name == "nt":
            with pytest.raises(PermissionError):
                (out / "outputs").rename(out / "outputs-held")
            return
        (out / "outputs").rename(out / "outputs-held")
        (out / "outputs").symlink_to(elsewhere, target_is_directory=True)
    lab_snapshot.snapshot(samples, out, progress=swap)
    assert list(elsewhere.iterdir()) == []
    assert [p.suffix for p in (out / ("outputs" if os.name == "nt" else "outputs-held")).iterdir()] == [".md"]


def test_hard_linked_samples_are_refused(tmp_path):
    secret = outside_secret(tmp_path)
    samples = tmp_path / "samples"
    samples.mkdir()
    (samples / "linked.txt").hardlink_to(secret)
    out = lab_snapshot.snapshot(samples, tmp_path / "snap")
    (entry,) = lab_snapshot.load(out)["files"].values()
    assert entry["status"] == "error" and entry["error"] == "UNSAFE_SOURCE"
    assert "OUTSIDE" not in all_text(out)


def test_conversion_and_score_use_the_same_bytes(tmp_path, monkeypatch):
    import doc2md.api
    samples = tmp_path / "samples"
    note = build("note_txt", samples)
    original = note.read_bytes()
    real_convert = doc2md.api.convert

    def convert_then_edit(*args, **kwargs):
        result = real_convert(*args, **kwargs)
        note.write_text("Completely different words replacing the sample.\n")
        return result
    monkeypatch.setattr(doc2md.api, "convert", convert_then_edit)
    out = lab_snapshot.snapshot(samples, tmp_path / "snap")
    (entry,) = lab_snapshot.load(out)["files"].values()
    assert entry["recall"] == 1.0
    assert entry["source_sha256"] == hashlib.sha256(original).hexdigest()


# --- PR #9 re-review follow-up: manifest values are validated before reports --------

@pytest.mark.parametrize("entry", [
    {"status": "ok", "expect_failures": [{"type": "Private client name", "index": 0}]},
    {"status": "ok", "expect_failures": [{"type": "contains", "index": "Private phrase"}]},
    {"status": "ok", "expect_failures": [{"type": "contains", "index": -1}]},
    {"status": "ok", "expect_failures": [{"type": "contains", "index": True}]},
    {"status": "ok", "expect_failures": ["Private phrase"]},
    {"status": "Private status text"},
    {"status": "ok", "recall": "Private recall text"},
    {"status": "ok", "pages": ["Private page"]},
])
def test_manifest_values_are_validated_before_reports(tmp_path, capsys, entry):
    make_snapshot(tmp_path / "a", {"0123456789ab": entry})
    for args in ((), ("--json",)):
        code, out, err = run(capsys, "lab", "score", tmp_path / "a", *args)
        assert code == 1 and "Invalid snapshot manifest" in err
        assert "Private" not in out + err


# --- PR #9 re-review, medium 3: lab fixtures under a concurrent writer --------------

def test_fixtures_link_planted_at_the_real_open_changes_nothing(tmp_path, capsys, monkeypatch):
    import dataclasses
    canary = tmp_path / "canary.txt"
    canary.write_text("CANARY unchanged")
    out = tmp_path / "fixtures"

    def plant_then_build(path):
        # A concurrent writer slips a link in at the destination just before
        # the TXT is written, after every up-front check has passed.
        destination = out / "note_txt"
        destination.mkdir(exist_ok=True)
        (destination / "note.txt").symlink_to(canary)
        synthetic.build_txt(path)
    fixtures = [dataclasses.replace(f, build=plant_then_build) if f.name == "note_txt" else f
                for f in synthetic.FIXTURES]
    monkeypatch.setattr(synthetic, "FIXTURES", fixtures)
    code, _, err = run(capsys, "lab", "fixtures", out)
    assert code == 1
    assert canary.read_text() == "CANARY unchanged"
    assert (out / "note_txt" / "note.txt").is_symlink()  # the planted link, not written through


def test_fixtures_publish_relative_to_a_held_folder(tmp_path, monkeypatch):
    # The destination is swapped for a link to another folder mid-run: the
    # remaining files still land in the folder that was created.
    out, elsewhere = tmp_path / "fixtures", tmp_path / "elsewhere"
    elsewhere.mkdir()
    import dataclasses
    swapped = []

    def swap_then_build(path):
        if not swapped:
            if os.name == "nt":
                with pytest.raises(PermissionError):
                    out.rename(tmp_path / "fixtures-held")
                swapped.append(True)
                return synthetic.build_txt(path)
            out.rename(tmp_path / "fixtures-held")
            out.symlink_to(elsewhere, target_is_directory=True)
            swapped.append(True)
        synthetic.build_txt(path)
    fixtures = [dataclasses.replace(f, build=swap_then_build) if f.name == "note_txt" else f
                for f in synthetic.FIXTURES]
    monkeypatch.setattr(synthetic, "FIXTURES", fixtures)
    synthetic.write_fixtures(out)
    assert list(elsewhere.iterdir()) == []
    held = out if os.name == "nt" else tmp_path / "fixtures-held"
    assert sorted(p.name for p in held.iterdir()) == sorted(f.name for f in synthetic.FIXTURES)
    assert (held / "note_txt" / "note.txt").read_text() == synthetic.TXT_BODY
    assert {mode(p) for p in held.rglob("*") if p.is_file()} == {0o600}


# --- PR #12 review, blocker 4: the benchmark never touches existing files ----------------

def test_bench_writes_only_into_a_fresh_private_run_folder(tmp_path, capsys):
    import os
    from doc2md.lab import bench
    out = tmp_path / "bench"
    out.mkdir()
    canary = out / "synthetic-text-1.pdf"
    canary.write_text("unrelated canary")
    referent = tmp_path / "referent.txt"
    referent.write_text("referent")
    (out / "out-text").mkdir()
    (out / "out-text" / "synthetic-text-1.md").symlink_to(referent)
    code, text, err = run(capsys, "lab", "bench", out, "--kind", "text", "--text-pages", "1", "--json")
    assert code == 0, err
    rows = json.loads(text)
    assert rows[0]["exit_code"] == 0
    assert canary.read_text() == "unrelated canary"
    assert (out / "out-text" / "synthetic-text-1.md").is_symlink() and referent.read_text() == "referent"
    first = Path(rows[0]["folder"])
    assert first.parent == out.resolve() and mode(first) == 0o700 and str(first) in err
    assert (first / "synthetic-text-1.pdf").is_file() and (first / "out-text" / "synthetic-text-1.md").is_file()
    code, text, _ = run(capsys, "lab", "bench", out, "--kind", "text", "--text-pages", "1", "--json")
    assert code == 0 and Path(json.loads(text)[0]["folder"]) != first  # every run gets its own folder

    # --reuse reads an existing synthetic PDF in OUT, never writes it, and refuses links.
    canary.unlink()
    bench.build("text", 1, canary)
    digest = hashlib.sha256(canary.read_bytes()).hexdigest()
    code, text, _ = run(capsys, "lab", "bench", out, "--kind", "text", "--text-pages", "1", "--reuse", "--json")
    assert code == 0 and json.loads(text)[0]["exit_code"] == 0
    assert hashlib.sha256(canary.read_bytes()).hexdigest() == digest
    os.link(canary, tmp_path / "second-name.pdf")
    code, _, err = run(capsys, "lab", "bench", out, "--kind", "text", "--text-pages", "1", "--reuse")
    assert code == 1 and "regular, single-link" in err
    (tmp_path / "second-name.pdf").unlink()
    canary.unlink()
    canary.symlink_to(referent)
    code, _, err = run(capsys, "lab", "bench", out, "--kind", "text", "--text-pages", "1", "--reuse")
    assert code == 1 and "regular, single-link" in err and referent.read_text() == "referent"
    with pytest.raises(ValueError):
        bench.bench(REPO / "bench-out", ("text",), {"text": 1})
    assert not (REPO / "bench-out").exists()
