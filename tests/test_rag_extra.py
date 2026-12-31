"""RAG is an optional extra: it loads lazily and never weighs on the core."""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


def probe(code):
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                          cwd=ROOT).stdout.strip()


def test_rag_module_import_defers_heavy_engines():
    loaded = probe("import sys, rag_module, doc2md.rag; "
                   "print(','.join(m for m in ('chromadb','torch','onnxruntime','sentence_transformers') "
                   "if m in sys.modules))")
    assert loaded == ""


def test_core_never_imports_rag():
    loaded = probe("import sys, doc2md, doc2md.cli, pdf_to_markdown; "
                   "print('doc2md.rag' in sys.modules, 'rag_module' in sys.modules)")
    assert loaded == "False False"


def test_rag_works_without_chromadb(tmp_path):
    """Blocking chromadb (as when the [rag] extra is absent) falls back cleanly."""
    out = probe("import sys; sys.modules['chromadb'] = None\n"
                "import doc2md.rag as rag\n"
                "rag.HAS_CHROMADB = False\n"
                f"print(type(rag.get_vector_store({str(tmp_path / 'vs')!r})).__name__)")
    assert out == "SimpleVectorStore"


@pytest.mark.skipif(not __import__("importlib.util").util.find_spec("chromadb"),
                    reason="[rag] extra not installed")
def test_chromadb_loads_on_first_use(tmp_path):
    import doc2md.rag as rag
    store = rag.get_vector_store(str(tmp_path / "vs"))
    assert type(store).__name__ == "VectorStore" and rag.chromadb is not None
