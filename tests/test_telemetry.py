"""ONNX Runtime enables Microsoft telemetry by default on macOS; it must be off
before anything can import onnxruntime (PyMuPDF layout, ChromaDB).

PR #9 re-review, new blocker: a plain ``doc2md.convert()`` of a text PDF loads
onnxruntime, which wrote ``$TMPDIR/.ses``, a device ID and an event database
under ``~/Library/Application Support/Microsoft/DeveloperTools/.onnxruntime``
and attempted outbound HTTPS. Every entry point sets ``ORT_DISABLE_TELEMETRY=1``
unconditionally before any import.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SHIMS = ["pdf_to_markdown", "batch_convert", "rag_module", "app"]
# Fresh processes must not inherit the opt-out from pytest (conftest sets it).
CLEAN_ENV = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
# macOS kernel sandbox: no network at all, so a regression cannot phone home
# even while this test is failing.
NO_NETWORK = (["sandbox-exec", "-p", "(version 1)(allow default)(deny network*)"]
              if sys.platform == "darwin" and shutil.which("sandbox-exec") else [])


def _set_before_any_import(path):
    """The opt-out line comes before every import except ``import os as _os``."""
    lines = (ROOT / path).read_text().splitlines()
    setting = lines.index('_os.environ["ORT_DISABLE_TELEMETRY"] = "1"')
    first = next(i for i, line in enumerate(lines)
                 if line.startswith(("import ", "from ")) and line != "import os as _os"
                 and not line.startswith("from __future__"))
    return setting < first


def _run(code, env, cwd=ROOT):
    return subprocess.run([*NO_NETWORK, sys.executable, "-c", code], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=300)


@pytest.mark.parametrize("module", SHIMS)
def test_entry_points_disable_ort_telemetry_before_any_import(module):
    env = dict(CLEAN_ENV, ORT_DISABLE_TELEMETRY="0")  # a caller cannot re-enable it
    code = (
        "import sys, importlib, os\n"
        f"m = importlib.import_module({module!r})\n"
        "assert os.environ['ORT_DISABLE_TELEMETRY'] == '1', os.environ['ORT_DISABLE_TELEMETRY']\n"
    )
    assert _set_before_any_import(f"{module}.py")
    result = _run(code, env)
    assert result.returncode == 0, result.stderr[-2000:]


@pytest.mark.parametrize("path", ["src/doc2md/__init__.py", "src/doc2md/__main__.py", "src/doc2md/cli.py"])
def test_package_and_cli_set_the_opt_out_before_any_import(path):
    assert _set_before_any_import(path)


def test_importing_the_package_sets_the_opt_out():
    env = dict(CLEAN_ENV, ORT_DISABLE_TELEMETRY="0", PYTHONPATH=str(ROOT / "src"))
    result = _run("import os, doc2md; assert os.environ['ORT_DISABLE_TELEMETRY'] == '1'", env)
    assert result.returncode == 0, result.stderr[-2000:]


def test_launchers_disable_ort_telemetry():
    assert "export ORT_DISABLE_TELEMETRY=1" in (ROOT / "start_mac.sh").read_text()
    assert "ENV ORT_DISABLE_TELEMETRY=1" in (ROOT / "Dockerfile").read_text()


def _telemetry_files(home, tmp):
    found = [p for p in tmp.rglob("*") if p.name in (".ses", "deviceid")]
    found += [p for p in home.rglob("*") if p.name in (".ses", "deviceid") or ".onnxruntime" in p.parts]
    return found


@pytest.mark.parametrize("entry", ["package", "cli"])
def test_pdf_conversion_in_a_fresh_home_leaves_no_telemetry(tmp_path, entry):
    pytest.importorskip("onnxruntime")
    home, tmp, work = tmp_path / "home", tmp_path / "tmp", tmp_path / "work"
    for folder in (home, tmp, work):
        folder.mkdir()
    env = dict(CLEAN_ENV, HOME=str(home), TMPDIR=str(tmp), PYTHONPATH=str(ROOT / "src"),
               DOC2MD_DATA_DIR=str(tmp_path / "data"))
    if os.name == "nt":
        env.update(USERPROFILE=str(home), TEMP=str(tmp), TMP=str(tmp),
                   APPDATA=str(home / "Roaming"), LOCALAPPDATA=str(home / "Local"))
    builder = ("from pathlib import Path\n"
               "from doc2md.lab import synthetic\n"
               f"source = synthetic.build(synthetic.BY_NAME['text_pdf'], Path({str(work)!r}))\n")
    if entry == "package":
        code = builder + ("import sys, doc2md\n"
                          "result = doc2md.convert(source)\n"
                          "assert 'Synthetic' in result.markdown or result.markdown.strip()\n"
                          "print('ORT', 'onnxruntime' in sys.modules)\n")
    else:
        code = builder + ("import sys\nfrom doc2md import cli\n"
                          "code = cli.main(['convert', str(source), '-o', str(source.with_suffix('.md'))])\n"
                          "assert code == 0, code\n"
                          "print('ORT', 'onnxruntime' in sys.modules)\n")
    result = _run(code, env, cwd=work)
    assert result.returncode == 0, result.stderr[-3000:]
    # The scenario is only meaningful if the conversion loaded onnxruntime.
    assert "ORT True" in result.stdout
    assert _telemetry_files(home, tmp) == []
    assert not (home / "Library" / "Application Support" / "Microsoft").exists()


def test_entry_points_force_hugging_face_offline():
    for rel in ["src/doc2md/__init__.py", "src/doc2md/cli.py", "app.py", "batch_convert.py",
                "rag_module.py", "pdf_to_markdown.py"]:
        head = (ROOT / rel).read_text()[:3000]
        assert '_os.environ["HF_HUB_OFFLINE"] = "1"' in head, rel
        assert '_os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"' in head, rel
    assert "HF_HUB_OFFLINE=1" in (ROOT / "start_mac.sh").read_text()
    assert "HF_HUB_OFFLINE=1" in (ROOT / "Dockerfile").read_text()


def test_force_hub_offline_patches_preimported_hub(monkeypatch):
    import sys
    import types
    fake = types.ModuleType("huggingface_hub")
    fake.constants = types.SimpleNamespace(HF_HUB_OFFLINE=False, HF_HUB_DISABLE_TELEMETRY=False)
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake)
    from doc2md.rag import _force_hub_offline
    _force_hub_offline()
    assert fake.constants.HF_HUB_OFFLINE and fake.constants.HF_HUB_DISABLE_TELEMETRY
