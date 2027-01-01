"""Contract tests for the doc2md core API (Phase 1)."""
import json
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

import doc2md
import pdf_to_markdown as core
from doc2md import options as options_module
from doc2md.lab import synthetic


@pytest.fixture
def fake_ocr(monkeypatch):
    fake = synthetic.FakeOcr()
    monkeypatch.setattr(core.DocumentConverter, "ocr_page", fake)
    return fake


def build(name, folder):
    return synthetic.build(synthetic.BY_NAME[name], folder)


def test_every_format_returns_a_typed_result_and_writes_nothing(tmp_path, monkeypatch, fake_ocr):
    sources = [build(f.name, tmp_path / "in" / f.name) for f in synthetic.FIXTURES
               if f.name != "encrypted_pdf"]
    work = tmp_path / "cwd"
    work.mkdir()
    monkeypatch.chdir(work)
    before = sorted(tmp_path.rglob("*"))
    for source in sources:
        result = doc2md.convert(source)
        assert isinstance(result, doc2md.ConversionResult)
        assert result.markdown.strip() and result.method
        assert result.source.name == source.name
        json.dumps(result.to_dict())
        if source.suffix.lower() in (".pdf", *doc2md.IMAGE_EXTENSIONS):
            assert [p.number for p in result.pages] == list(range(1, result.source.page_count + 1))
            assert {p.status for p in result.pages} <= {"ok", "blank", "failed"}
        else:
            assert result.pages == ()
    assert sorted(tmp_path.rglob("*")) == before


def test_page_statuses_and_partial(tmp_path, fake_ocr):
    blank = doc2md.convert(build("blank_page_pdf", tmp_path / "a"))
    assert [p.status for p in blank.pages] == ["ok", "blank", "ok"] and blank.status == "ok"
    assert blank.blank_pages == [2]
    failed = doc2md.convert(build("failed_ocr_pdf", tmp_path / "b"))
    assert failed.status == "partial" and failed.failed_pages == [1]
    assert "Page 1: local OCR failed (TimeoutError)." in failed.warnings
    assert any("doc2md models download" in w for w in failed.warnings)


@pytest.mark.parametrize("content, error, legacy", [
    (b"This is not a PDF at all", doc2md.CorruptDocument, ValueError),
    (b"", doc2md.CorruptDocument, ValueError),
])
def test_corrupt_documents(tmp_path, content, error, legacy):
    path = tmp_path / "broken.pdf"
    path.write_bytes(content)
    with pytest.raises(error) as caught:
        doc2md.convert(path)
    assert isinstance(caught.value, legacy) and caught.value.code == "CORRUPT"


def test_typed_errors(tmp_path):
    with pytest.raises(doc2md.DocumentNotFound):
        doc2md.convert(tmp_path / "missing.pdf")
    (tmp_path / "data.xyz").write_text("x")
    with pytest.raises(doc2md.UnsupportedFormat):
        doc2md.convert(tmp_path / "data.xyz")
    sealed = build("encrypted_pdf", tmp_path / "e")
    with pytest.raises(doc2md.EncryptedDocument) as caught:
        doc2md.convert(sealed)
    assert isinstance(caught.value, PermissionError)
    note = build("note_txt", tmp_path / "t")
    with pytest.raises(doc2md.InvalidOptions):
        doc2md.convert(note, doc2md.ConvertOptions(ai=doc2md.AiOptions(model="m")))
    with pytest.raises(ValueError):
        doc2md.ConvertOptions(tables="camelot")


def test_missing_dependency(tmp_path, monkeypatch):
    path = build("tables_docx", tmp_path)
    monkeypatch.setattr(core, "get_docx", Mock(return_value=None))
    with pytest.raises(doc2md.MissingDependency) as caught:
        doc2md.convert(path)
    assert isinstance(caught.value, ImportError)


@pytest.mark.parametrize("provider", ["openai", "anthropic", "google", "openrouter", "datalab"])
def test_cloud_providers_stay_disabled(tmp_path, monkeypatch, provider):
    monkeypatch.delenv("DOC2MD_ALLOW_CLOUD", raising=False)
    connect = Mock(side_effect=AssertionError("no sockets"))
    monkeypatch.setattr(socket.socket, "connect", connect)
    path = build("text_pdf", tmp_path)
    ai = doc2md.AiOptions(model="any", provider=provider, api_key="synthetic-key")
    assert "synthetic-key" not in repr(ai)
    with pytest.raises(doc2md.CloudDisabled) as caught:
        doc2md.convert(path, doc2md.ConvertOptions(ai=ai))
    assert isinstance(caught.value, PermissionError)
    connect.assert_not_called()


def test_local_ai_uses_loopback_client(tmp_path, monkeypatch):
    """The loopback 'local' provider still works through convert()."""
    monkeypatch.setattr(core, "verify_local_model", Mock())
    seen = []

    def complete(self, prompt, model, image=None):
        seen.append((self.base_url, model))
        return {"content": "cleaned record", "input_tokens": 7, "output_tokens": 2}

    monkeypatch.setattr(core.OpenRouterClient, "_complete", complete)
    path = build("text_pdf", tmp_path)
    result = doc2md.convert(path, doc2md.ConvertOptions(ai=doc2md.AiOptions(model="llama-local")))
    assert "cleaned record" in result.markdown
    assert seen == [("http://127.0.0.1:11434/v1/chat/completions", "llama-local")]
    assert result.usage.provider == "local" and result.usage.input_tokens == 7


def test_local_cloud_models_rejected(tmp_path):
    path = build("text_pdf", tmp_path)
    with pytest.raises(doc2md.ProviderError):
        doc2md.convert(path, doc2md.ConvertOptions(ai=doc2md.AiOptions(model="gpt-oss:120b-cloud")))


def test_progress_and_cancellation(tmp_path, fake_ocr):
    path = build("mixed_pdf", tmp_path)
    events = []
    doc2md.convert(path, progress=events.append)
    assert events and all(isinstance(e, doc2md.ProgressEvent) for e in events)
    assert events[-1].message == "Done" and events[-1].fraction == 1.0

    token = doc2md.CancelToken()
    token.cancel()
    with pytest.raises(doc2md.Cancelled):
        doc2md.convert(path, cancel=token)

    token = doc2md.CancelToken()
    calls = len(fake_ocr.calls)
    with pytest.raises(doc2md.Cancelled):
        doc2md.convert(path, progress=lambda event: token.cancel(), cancel=token)
    assert len(fake_ocr.calls) == calls  # stopped before the scanned page

    with pytest.raises(doc2md.Cancelled):
        doc2md.convert(path, cancel=doc2md.CancelToken(timeout=1e-9))


def test_options_mapping():
    assert doc2md.ConvertOptions().legacy_kwargs() == {
        "use_ocr": False, "use_tables": True, "use_tabula": False, "use_pymupdf4llm": True,
        "use_tika": False, "detect_headers": True, "include_metadata": True, "wrap_xml": False}
    assert doc2md.ConvertOptions.from_legacy(use_tables=True, use_tabula=True).tables == "tabula"
    assert doc2md.ConvertOptions.from_legacy(use_tables=False).tables == "off"
    assert options_module.LOCAL_URL == core.LOCAL_URL
    with pytest.raises(TypeError):
        doc2md.ConvertOptions.from_legacy(use_vision=True)


def test_inspect(tmp_path):
    report = doc2md.inspect(build("mixed_pdf", tmp_path / "m"))
    assert [p.kind for p in report.pages] == ["text", "scan", "text"] and report.scanned_pages == [2]
    assert report.source.page_count == 3
    report = doc2md.inspect(build("blank_page_pdf", tmp_path / "b"))
    assert [p.kind for p in report.pages] == ["text", "blank", "text"]
    assert doc2md.inspect(build("encrypted_pdf", tmp_path / "e")).encrypted
    assert not doc2md.inspect(build("note_txt", tmp_path / "t")).pages
    json.dumps(report.to_dict())


def test_import_is_light():
    """`import doc2md` must stay fast and load no heavy engine (MCP startup budget)."""
    heavy = ["pymupdf", "fitz", "pymupdf4llm", "chromadb", "torch", "tika", "tabula", "tkinter",
             "numpy", "requests", "docx", "extract_msg", "ebooklib", "pdfplumber", "doc2md.rag"]
    code = ("import sys, time; t = time.perf_counter(); import doc2md, doc2md.cli; "
            "elapsed = time.perf_counter() - t; "
            f"loaded = [m for m in {heavy!r} if m in sys.modules]; "
            "print(elapsed); print(','.join(loaded))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=Path(__file__).parents[1]).stdout.splitlines()
    assert float(out[0]) < 1.5
    assert out[1] == ""


def test_legacy_shims_import_without_heavy_modules():
    code = ("import sys; import pdf_to_markdown, rag_module as _r; "
            "print(','.join(m for m in ('chromadb','torch','tkinter','pymupdf4llm') if m in sys.modules))")
    # rag_module deliberately imports the RAG stack; check pdf_to_markdown alone too.
    out = subprocess.run([sys.executable, "-c", code.replace(", rag_module as _r", "")],
                         capture_output=True, text=True, check=True, cwd=Path(__file__).parents[1])
    assert out.stdout.strip() == ""


NOISY = (
    "import pymupdf, pymupdf4llm\n"
    "original = pymupdf4llm.to_markdown\n"
    "def noisy(*a, **k):\n"
    "    print()\n"
    "    pymupdf.message('=== Document parser messages ===')\n"
    "    print('Warning: RapidOCR is missing.')\n"
    "    return original(*a, **k)\n"
    "pymupdf4llm.to_markdown = noisy\n")


def library_code(source, before=""):
    """Install ``source`` inside pymupdf4llm's namespace, as library code."""
    return (f"import pymupdf4llm\n{before}"
            f"exec(compile({source!r}, pymupdf4llm.__file__, 'exec'), vars(pymupdf4llm))\n")


@pytest.mark.parametrize("order", ["library first", "doc2md first"])
def test_stdout_stays_clean(tmp_path, order):
    """No banner or print() may reach stdout during conversion (MCP stdio, --json).

    pymupdf4llm prints a "Document parser messages" banner through print() and
    pymupdf.message(); simulate both from inside the library so the test does
    not depend on its version.
    """
    path = build("text_pdf", tmp_path)
    first = "import doc2md.readers.pdf\n" if order == "doc2md first" else ""
    code = ("import logging, sys\n"
            "logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)\n"
            + library_code(NOISY, first) +
            "import doc2md\n"
            f"r = doc2md.convert({str(path)!r})\n"
            "assert r.method == 'pymupdf4llm' and sys.stdout is sys.__stdout__\n")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            cwd=Path(__file__).parents[1])
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "Document parser messages" in result.stderr  # kept, as a DEBUG log record
    assert "RapidOCR is missing" in result.stderr


def test_real_extraction_prints_nothing(tmp_path):
    path = build("text_pdf", tmp_path)
    code = f"import doc2md; doc2md.convert({str(path)!r})"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            cwd=Path(__file__).parents[1])
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_main_thread_stdout_survives_concurrent_extraction(tmp_path):
    """An MCP stdio server writes protocol frames while a worker converts.

    The extraction thread blocks inside pymupdf4llm (after its banner) until
    the main thread has written a frame through sys.stdout and sys.stdout.buffer.
    Every frame must arrive; no library noise may.
    """
    path = build("text_pdf", tmp_path)
    blocking = (
        "import threading\n"
        "inside, written = threading.Event(), threading.Event()\n"
        "original = to_markdown\n"
        "def to_markdown(*a, **k):\n"
        "    print('=== Document parser messages ===')\n"
        "    inside.set()\n"
        "    assert written.wait(10)\n"
        "    print('more library noise')\n"
        "    return original(*a, **k)\n")
    code = ("import json, logging, sys, threading\n"
            "logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)\n"
            + library_code(blocking) +
            "import doc2md\n"
            "out = {}\n"
            f"worker = threading.Thread(target=lambda: out.update(r=doc2md.convert({str(path)!r})))\n"
            "worker.start()\n"
            "assert pymupdf4llm.inside.wait(30)\n"
            "sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': 1}) + '\\n'); sys.stdout.flush()\n"
            "sys.stdout.buffer.write(b'{\"jsonrpc\": \"2.0\", \"id\": 2}\\n'); sys.stdout.buffer.flush()\n"
            "pymupdf4llm.written.set()\n"
            "worker.join(60)\n"
            "assert out['r'].method == 'pymupdf4llm'\n"
            "print(json.dumps({'jsonrpc': '2.0', 'id': 3}))\n")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            cwd=Path(__file__).parents[1], timeout=120)
    assert result.returncode == 0, result.stderr
    frames = [json.loads(line) for line in result.stdout.splitlines()]
    assert [f["id"] for f in frames] == [1, 2, 3]
    assert "Document parser messages" in result.stderr and "more library noise" in result.stderr


def test_library_output_redirect_is_thread_safe():
    import threading
    from doc2md.readers import pdf
    real, barrier = sys.stdout, threading.Barrier(4)

    def work():
        with pdf._library_output_to_log():
            barrier.wait()
            assert sys.stdout is real
    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sys.stdout is real


def test_callers_pymupdf_message_stream_is_restored_after_extraction(tmp_path):
    # PR #9 re-review follow-up: the caller's handler received the message
    # before conversion and lost the one afterwards.
    import io
    import pymupdf
    mine = io.StringIO()
    previous = pymupdf._g_out_message
    pymupdf.set_messages(stream=mine)
    try:
        pymupdf.message("before conversion")
        doc2md.convert(build("text_pdf", tmp_path))
        doc2md.convert(build("text_pdf_legacy", tmp_path / "legacy"))
        pymupdf.message("after conversion")
        assert pymupdf._g_out_message is mine
    finally:
        pymupdf._g_out_message = previous
    assert "before conversion" in mine.getvalue() and "after conversion" in mine.getvalue()


def test_nested_and_concurrent_redirects_restore_the_callers_stream():
    import io
    import threading
    import pymupdf
    from doc2md.readers import pdf
    mine = io.StringIO()
    previous = pymupdf._g_out_message
    pymupdf.set_messages(stream=mine)
    barrier = threading.Barrier(4)

    def work():
        with pdf._library_output_to_log():
            barrier.wait()
            with pdf._library_output_to_log():
                pass
            assert pymupdf._g_out_message is not mine
    try:
        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert pymupdf._g_out_message is mine
    finally:
        pymupdf._g_out_message = previous
