"""--overwrite must never replace or delete a folder (PR #9 third review, blocker 1)."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from doc2md.export import publish_output

ROOT = Path(__file__).resolve().parent.parent


def _setup(tmp_path):
    src = tmp_path / "in"
    src.mkdir()
    (src / "document.txt").write_text("hello world\n")
    keep = tmp_path / "out" / "document.md" / "inner" / "keep.txt"
    keep.parent.mkdir(parents=True)
    keep.write_text("precious")
    return src, keep


def _cli(*args):
    return subprocess.run([sys.executable, "-m", "doc2md", *args], capture_output=True, text=True,
                          cwd=ROOT, env={**{k: os.environ[k] for k in ("SystemRoot", "TEMP", "USERPROFILE", "LOCALAPPDATA") if k in os.environ},
                                         "PYTHONPATH": str(ROOT / "src"), "PATH": os.environ["PATH"]})


@pytest.mark.parametrize("command", ["batch", "convert"])
def test_overwrite_keeps_existing_directory(tmp_path, command):
    src, keep = _setup(tmp_path)
    out = tmp_path / "out"
    args = (["batch", str(src), "-o", str(out), "--overwrite"] if command == "batch"
            else ["convert", str(src / "document.txt"), "-o", str(out), "--overwrite"])
    result = _cli(*args)
    assert result.returncode != 0, result.stdout + result.stderr
    assert (out / "document.md").is_dir()
    assert keep.read_text() == "precious"
    assert sorted(p.name for p in out.iterdir()) == ["document.md"]


def test_publish_refuses_directory_and_symlink_targets(tmp_path):
    source = tmp_path / "a.txt"
    source.write_text("x")
    folder = tmp_path / "a.md"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "keep").write_text("k")
    with pytest.raises(FileExistsError):
        publish_output(source, folder, "content", overwrite=True)
    assert (folder / "sub" / "keep").read_text() == "k"
    link = tmp_path / "b.md"
    link.symlink_to(folder)
    with pytest.raises(FileExistsError):
        publish_output(source, link, "content", overwrite=True)
    assert link.is_symlink() and (folder / "sub" / "keep").exists()


def test_directory_swapped_in_after_planning_is_kept(tmp_path, monkeypatch):
    """A folder that appears at the target after the identity check is put back, never deleted."""
    from doc2md import export
    source = tmp_path / "a.txt"
    source.write_text("x")
    target = tmp_path / "a.md"
    target.write_text("old")
    expected = export.file_identity(target)
    real = export._replace_verified

    def swap(staged, tgt, exp, stage, record):
        Path(tgt).unlink()
        (Path(tgt) / "sub").mkdir(parents=True)
        (Path(tgt) / "sub" / "keep").write_text("k")
        return real(staged, tgt, exp, stage, record)

    monkeypatch.setattr(export, "_replace_verified", swap)
    with pytest.raises(FileExistsError):
        export.publish_output(source, target, "new", overwrite=True, expected=expected)
    kept = [p for p in tmp_path.rglob("keep")]
    assert kept and kept[0].read_text() == "k"
