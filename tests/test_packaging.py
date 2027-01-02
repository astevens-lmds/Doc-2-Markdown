import os
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="macOS installer requires bash")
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


# --- PR #9 review, low 12 ------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]


def _dockerignore_excludes(patterns, path):
    """Docker's rule: the last matching pattern wins; a pattern that matches a
    parent folder matches everything inside it. ``**`` spans folders."""
    import re

    def regex(pattern):
        out, i = "", 0
        while i < len(pattern):
            if pattern.startswith("**", i):
                out += ".*"
                i += 2
                if pattern.startswith("/", i):
                    out, i = out[:-2] + "(?:.*/)?", i + 1
            elif pattern[i] == "*":
                out, i = out + "[^/]*", i + 1
            elif pattern[i] == "?":
                out, i = out + "[^/]", i + 1
            else:
                out, i = out + re.escape(pattern[i]), i + 1
        return re.compile(out)
    parts = path.split("/")
    prefixes = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    excluded = False
    for raw in patterns:
        negate = raw.startswith("!")
        rx = regex(raw[1:] if negate else raw)
        if any(rx.fullmatch(prefix) for prefix in prefixes):
            excluded = not negate
    return excluded


def test_docker_context_holds_only_runtime_sources():
    patterns = [line.strip() for line in (ROOT / ".dockerignore").read_text().splitlines()
                if line.strip() and not line.startswith("#")]
    sent = ["pyproject.toml", "README.md", "LICENSE", "src/doc2md/__init__.py", "src/doc2md/api.py",
            "src/doc2md/readers/pdf.py", "src/doc2md/lab/snapshot.py"]
    canaries = [".env", "config.json", "jobs/0123/output.md", "logs/events.log", "vector_db/x",
                "src/samples/client.pdf", "src/doc2md/lab/private/canary.pdf", "src/doc2md/notes.md",
                "src/doc2md/.env", "src/doc2md/readers/nested/deeper/canary.docx",
                "src/doc2md/__pycache__/api.cpython-312.pyc", "src/doc2md/readers/__pycache__/pdf.cpython-312.pyc",
                "tests/golden/cases/text_pdf/output.md"]
    assert [p for p in sent if _dockerignore_excludes(patterns, p)] == []
    assert [p for p in canaries if not _dockerignore_excludes(patterns, p)] == []
    # Narrowing to *.py is safe only while the package ships no data files.
    shipped = subprocess.run(["git", "ls-files", "src/doc2md"], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout.split()
    assert shipped and all(name.endswith(".py") for name in shipped)
    copies = [line.split()[1:] for line in (ROOT / "Dockerfile").read_text().splitlines()
              if line.startswith("COPY")]
    assert copies == [["pyproject.toml", "README.md", "LICENSE", "./"], ["src/doc2md", "./src/doc2md"]]


def test_rag_local_extra_and_offline_model_are_documented():
    import tomllib
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]
    assert any(dep.startswith("sentence-transformers") for dep in extras["rag-local"])
    assert "lmds-doc2md[rag]" in extras["rag-local"]
    assert not any(dep.startswith("sentence-transformers") for dep in extras["rag"])
    readme = (ROOT / "README.md").read_text()
    assert "rag-local" in readme and "all-MiniLM-L6-v2" in readme and "HF_HUB_OFFLINE=1" in readme
    assert "local_files_only=True" in (ROOT / "src/doc2md/rag.py").read_text()


def test_v2_wildcard_exports():
    import batch_convert
    import pdf_to_markdown
    import rag_module
    import doc2md.rag
    namespace = {}
    exec("from batch_convert import *", namespace)
    assert {"DocumentConverter", "convert_file", "find_convertible_files", "SUPPORTED_EXTENSIONS",
            "OUTPUT_SUFFIX", "main"} <= set(namespace)
    namespace = {}
    exec("from rag_module import *", namespace)
    assert set(doc2md.rag.__all__) <= set(namespace)
    namespace = {}
    exec("from pdf_to_markdown import *", namespace)
    assert {"DocumentConverter", "load_config", "save_config", "PROVIDERS", "ClientFactory",
            "LocalClient", "ExportManager", "check_dependencies", "convert", "ConvertOptions"} <= set(namespace)
    assert batch_convert._check_availability is pdf_to_markdown._check_availability
    assert rag_module.RAGChunker is doc2md.rag.RAGChunker


def test_batch_convert_document_converter_patch_reaches_dispatch(tmp_path, monkeypatch):
    import batch_convert
    from doc2md.lab import synthetic
    calls = []

    class Patched(batch_convert.DocumentConverter):
        def convert_to_markdown(self, input_path, output_path=None, wrap_xml=False, **kwargs):
            calls.append(Path(input_path).name)
            return "# Patched dispatch\n", {"output_tokens": 1}
    monkeypatch.setattr(batch_convert, "DocumentConverter", Patched)
    source = synthetic.build(synthetic.BY_NAME["note_txt"], tmp_path / "in")
    result = batch_convert.convert_file(str(source), str(tmp_path / "out"))
    assert result["status"] == "success" and calls == ["note.txt"]
    assert (tmp_path / "out" / "note.md").read_text() == "# Patched dispatch\n"
    monkeypatch.undo()
    import doc2md.readers
    assert batch_convert.DocumentConverter is doc2md.readers.DocumentConverter is not Patched
