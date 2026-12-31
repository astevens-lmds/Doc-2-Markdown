"""ONNX Runtime enables Microsoft telemetry by default on macOS; it must be off
before anything can import onnxruntime (PyMuPDF layout, ChromaDB)."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("module", ["pdf_to_markdown", "batch_convert", "rag_module", "app"])
def test_entry_points_disable_ort_telemetry_before_any_import(module):
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    env["ORT_DISABLE_TELEMETRY"] = "0"  # a caller cannot re-enable it
    code = (
        "import sys, importlib, os\n"
        f"m = importlib.import_module({module!r})\n"
        "assert os.environ['ORT_DISABLE_TELEMETRY'] == '1', os.environ['ORT_DISABLE_TELEMETRY']\n"
    )
    assert "ORT_DISABLE_TELEMETRY" in (ROOT / f"{module}.py").read_text()[:2000]
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-2000:]


def test_launchers_disable_ort_telemetry():
    assert "export ORT_DISABLE_TELEMETRY=1" in (ROOT / "start_mac.sh").read_text()
    assert "ENV ORT_DISABLE_TELEMETRY=1" in (ROOT / "Dockerfile").read_text()
