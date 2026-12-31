import os
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which("bash"), reason="macOS installer requires bash")
def test_installer_manifest(tmp_path):
    root = Path(__file__).resolve().parents[1]
    allowed = {"start_mac.sh", "app.py", "pdf_to_markdown.py", "rag_module.py", "requirements.txt",
               "frontend/index.html", "frontend/app.js", "frontend/index.css"}
    allowed |= {str(p.relative_to(root)) for p in (root / "src/doc2md").rglob("*.py")}
    for name in allowed | {"build_mac_installer.sh"}:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(root / name, tmp_path / name)
    for name in [".env", "frontend/.env", "logs/server.log", "vector_db/private", "config.json",
                 "custom_prompts.json", "user_data/sample.pdf", "jobs/result.md",
                 "src/doc2md/__pycache__/core.cpython-312.pyc", "src/doc2md/.env", "src/doc2md/notes.md"]:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("synthetic canary")
    # Stop immediately after staging, before invoking any disk-image tool.
    for tool, body in {"osacompile": "exit 0",
                       "hdiutil": 'cp -R "$5/Contents/Resources/app" manifest\nexit 42'}.items():
        stub = tmp_path / tool
        stub.write_text("#!/bin/bash\n" + body + "\n")
        stub.chmod(0o700)
    result = subprocess.run(["bash", "./build_mac_installer.sh"], cwd=tmp_path,
                            env={**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]})
    assert result.returncode == 42
    manifest = tmp_path / "manifest"
    assert {str(f.relative_to(manifest)) for f in manifest.rglob("*") if f.is_file()} == allowed
    assert not list(tmp_path.glob(".build_staging.*"))
