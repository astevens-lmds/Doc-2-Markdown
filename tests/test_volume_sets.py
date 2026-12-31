"""Split volumes are published as one set: never a mixed set presented as complete.

Synthetic records only. A publish is killed (``os._exit``, no cleanup, like
SIGKILL) after its Nth filesystem step (rename, link or no-replace rename); whatever is left must be the old complete
set, the new complete set, or a set whose index is clearly marked incomplete.
"""
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pymupdf
import pytest

from doc2md.batch import read_manifest, record_exports
from doc2md.export import publish_volumes, verify_volume_set

ROOT = Path(__file__).resolve().parents[1]


def note_pdf(path, pages, word):
    """``pages`` text pages whose notes say ``word``; Bates labels stay SYN0000001..."""
    with pymupdf.open() as pdf:
        for i in range(1, pages + 1):
            page = pdf.new_page(width=420, height=560)
            page.insert_text((36, 60), f"Section {i}", fontsize=16)
            for line in range(4):
                page.insert_text((36, 110 + 18 * line), f"{word} visit note {i}.{line} for a synthetic record.",
                                 fontsize=11)
            page.insert_text((300, 540), f"SYN{i:07d}", fontsize=9)
        pdf.save(path)
    return path


PUBLISH = textwrap.dedent("""
    import os, sys
    from pathlib import Path
    import doc2md
    from doc2md import Execution
    from doc2md.batch import read_manifest, record_exports
    from doc2md import export

    source, target, split, kill_after = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
    result = doc2md.convert(source, execution=Execution(workers=1))
    count = [0]

    def counted(call):
        def step(*args, **kwargs):
            value = call(*args, **kwargs)
            count[0] += 1
            if count[0] == kill_after:
                os._exit(9)  # like SIGKILL: no cleanup, no finally blocks
            return value
        return step
    os.link, os.rename = counted(os.link), counted(os.rename)
    export._rename_noreplace = counted(export._rename_noreplace)
    published = export.publish_volumes(source, target, result.body, split, overwrite=True,
                                       manifest=read_manifest(target.parent))
    record_exports(target.parent, published["digests"])
""")


def publish(source, target, split, kill_after=0):
    code = subprocess.run([sys.executable, "-c", PUBLISH, str(source), str(target), str(split), str(kill_after)],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    return code.returncode, code.stderr


def generation(path):
    text = path.read_text()
    return "new" if "Revised visit note" in text else "old" if "Original visit note" in text else "?"


def volumes_on_disk(folder, stem="record"):
    return sorted(p for p in folder.iterdir() if re.fullmatch(rf"{stem}\.vol\d+\.md", p.name))


def assert_never_mixed(folder):
    """The reader's view: complete means one generation, every listed volume present and unmodified."""
    index = folder / "record.index.md"
    state = verify_volume_set(index)
    if state["state"] == "complete":
        listed = [folder / name for name in state["volumes"]]
        assert {generation(p) for p in listed} in ({"old"}, {"new"}), state
        assert len(listed) == state["count"]
        return state
    # Anything else must be marked so a person opening the index sees it too.
    if index.exists():
        assert "INCOMPLETE" in index.read_text()
    return state


@pytest.mark.parametrize("kill_after", range(1, 13))
def test_interrupted_overwrite_never_leaves_a_mixed_set_marked_complete(tmp_path, kill_after):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 7, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")
    assert [generation(p) for p in volumes_on_disk(out)] == ["old"] * 4
    assert verify_volume_set(out / "record.index.md")["state"] == "complete"

    note_pdf(source, 7, "Revised")  # same name, same Bates labels, new text on every page
    code, _ = publish(source, out / "record.md", 2, kill_after)
    assert code == 9
    state = assert_never_mixed(out)
    if 2 < kill_after < 10:  # the reviewer's case: killed after a volume was replaced
        assert state["state"] != "complete"

    # A rerun with --overwrite finishes the interrupted publish.
    assert publish(source, out / "record.md", 2) == (0, "")
    state = verify_volume_set(out / "record.index.md")
    assert state["state"] == "complete" and not state["problems"]
    assert [generation(p) for p in volumes_on_disk(out)] == ["new"] * 4
    assert "ok 7, blank 0, failed 0" in (out / "record.index.md").read_text()
    assert not [p for p in out.iterdir() if p.name.startswith(".doc2md-stage-")]  # swept


def test_readers_detect_a_replaced_or_missing_volume(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 5, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")
    index = out / "record.index.md"
    assert verify_volume_set(index)["state"] == "complete"
    assert verify_volume_set(out / "record.vol02.md")["state"] == "complete"  # a volume finds its index
    (out / "record.vol02.md").write_text("edited\n")
    state = verify_volume_set(index)
    assert state["state"] == "incomplete" and "record.vol02.md" in " ".join(state["problems"])
    assert verify_volume_set(out / "record.vol02.md")["state"] == "incomplete"
    (out / "record.vol03.md").unlink()
    assert "record.vol03.md" in " ".join(verify_volume_set(index)["problems"])
    index.write_text(index.read_text().replace("ok 5", "ok 6"))  # an edited index proves nothing
    assert verify_volume_set(index)["state"] == "unverified"
    index.unlink()
    assert verify_volume_set(out / "record.vol01.md") == {
        "state": "unverified", "count": 0, "volumes": [], "problems": ["record.index.md: index missing"]}
    assert verify_volume_set(out / "notes.md")["state"] == "none"


def test_resplit_removes_only_unmodified_stale_volumes(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 9, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")
    assert len(volumes_on_disk(out)) == 5
    assert publish(source, out / "record.md", 4) == (0, "")  # five volumes become three
    assert [p.name for p in volumes_on_disk(out)] == ["record.vol01.md", "record.vol02.md", "record.vol03.md"]
    assert verify_volume_set(out / "record.index.md")["count"] == 3

    assert publish(source, out / "record.md", 2) == (0, "")  # back to five
    (out / "record.vol05.md").write_text("my notes\n")       # the user edits a volume
    assert publish(source, out / "record.md", 3) == (0, "")  # three volumes
    names = [p.name for p in volumes_on_disk(out)]
    assert "record.vol04.md" not in names                     # unmodified export: removed
    assert (out / "record.vol05.md").read_text() == "my notes\n"  # edited: kept
    assert verify_volume_set(out / "record.index.md")["state"] == "complete"


def test_volume_set_refuses_user_files_and_links(tmp_path):
    import doc2md
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 4, "Original")
    result = doc2md.convert(source, execution=doc2md.Execution(workers=1))
    (out / "record.vol02.md").write_text("mine\n")
    with pytest.raises(FileExistsError):
        publish_volumes(source, out / "record.md", result.body, 2)
    with pytest.raises(FileExistsError):  # not an export: never replaced, even with overwrite
        publish_volumes(source, out / "record.md", result.body, 2, overwrite=True, manifest=read_manifest(out))
    assert (out / "record.vol02.md").read_text() == "mine\n"
    assert sorted(p.name for p in out.iterdir()) == ["record.vol02.md"]  # nothing half-published
    (out / "record.vol02.md").unlink()
    (out / "record.index.md").symlink_to(tmp_path / "elsewhere.md")
    with pytest.raises(FileExistsError):
        publish_volumes(source, out / "record.md", result.body, 2, overwrite=True, manifest=read_manifest(out))
    assert not (tmp_path / "elsewhere.md").exists()
    (out / "record.index.md").unlink()

    # Partial results get one consistent numbered name for the whole set.
    first = publish_volumes(source, out / "record.partial.md", result.body, 2, unique=True)
    second = publish_volumes(source, out / "record.partial.md", result.body, 2, unique=True)
    assert first["index"].name == "record.partial.index.md"
    assert second["index"].name == "record.partial (2).index.md"
    assert [p.name for p in second["volumes"]] == ["record.partial (2).vol01.md", "record.partial (2).vol02.md"]
    assert verify_volume_set(second["index"])["state"] == "complete"
    record_exports(out, second["digests"])
    assert json.loads((out / ".doc2md-exports.json").read_text())["doc2md_exports"] == 1
    result.release()


def test_publish_without_overwrite_never_removes_stale_volumes(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    source = note_pdf(tmp_path / "record.pdf", 9, "Original")
    assert publish(source, out / "record.md", 2) == (0, "")   # five volumes, all in the manifest
    for name in ("record.index.md", "record.vol01.md", "record.vol02.md", "record.vol03.md"):
        (out / name).unlink()
    import doc2md
    result = doc2md.convert(source, execution=doc2md.Execution(workers=1))
    publish_volumes(source, out / "record.md", result.body, 4, manifest=read_manifest(out))  # no overwrite
    result.release()
    names = sorted(p.name for p in volumes_on_disk(out))
    assert names == ["record.vol01.md", "record.vol02.md", "record.vol03.md", "record.vol04.md",
                     "record.vol05.md"]   # vol04 and vol05 of the old set were left alone
    assert verify_volume_set(out / "record.index.md")["count"] == 3
    assert verify_volume_set(out / "record.vol05.md")["state"] == "incomplete"  # not part of this set
