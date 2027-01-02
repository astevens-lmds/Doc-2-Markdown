import json
from unittest.mock import Mock, MagicMock

import pytest
import requests

import pdf_to_markdown as core


@pytest.mark.parametrize("url", ["https://example.org/v1", "http://192.168.1.2", "file:///tmp/test",
    "http://127.0.0.1@10.0.0.2", "http://127.0.0.1\\@external", "http://[::ffff:10.0.0.1]",
    "http://localhost.example.com", "http://127.0.0.1?redirect=x"])
def test_loopback_only(url):
    with pytest.raises(ValueError):
        core.LocalClient(url)


@pytest.mark.parametrize("url", ["http://127.0.0.2/v1", "http://[::1]:1234/v1", "http://localhost/v1"])
def test_local_endpoint(url):
    assert core.LocalClient(url).base_url.endswith("/v1/chat/completions")


@pytest.fixture
def transport(monkeypatch):
    request = Mock()
    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(core.time, "sleep", Mock())
    return request


def response(payload, status=200):
    result = MagicMock(status_code=status, headers={})
    result.__enter__.return_value = result
    result.json.return_value = payload
    return result


def chat(content="accepted", reason="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": reason}]}


def test_local_transport(transport, monkeypatch):
    monkeypatch.setattr(core, "verify_local_model", Mock())
    monkeypatch.setenv("HTTP_PROXY", "http://external.invalid")
    transport.side_effect = [requests.Timeout(), response({}, 503), response(chat())]
    client = core.LocalClient()
    assert client.enhance_markdown("test", "test")["content"] == "accepted"
    assert transport.call_count == 3
    for call in transport.call_args_list:
        assert call.args[1] == "http://127.0.0.1:11434/v1/chat/completions"
        assert call.kwargs["timeout"] and not call.kwargs["allow_redirects"]
    transport.side_effect = [response({}, 307)]
    with pytest.raises(core.ProviderError, match="307"):
        client.process_with_vision("png", "test")


@pytest.mark.parametrize("provider", ["openrouter", "openai", "anthropic", "google", "datalab"])
def test_revoked_gate(transport, monkeypatch, provider):
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    client = core.ClientFactory.get_client(provider, "test")
    monkeypatch.delenv("DOC2MD_ALLOW_CLOUD")
    with pytest.raises(PermissionError):
        if provider == "datalab":
            client.process_document("test.pdf")
        else:
            client.enhance_markdown("text", "model")
    transport.assert_not_called()


@pytest.mark.parametrize("provider, payload", [
    ("anthropic", {"stop_reason": "end_turn", "content": [{"type": "text", "text": x} for x in "ab"]}),
    ("google", {"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"text": "a"}, {"text": "hidden", "thought": True}, {"text": "b"}]}}]}),
    ("openai", chat([{"type": "text", "text": x} for x in "ab"])),
])
def test_png_and_text_blocks(transport, monkeypatch, provider, payload):
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    transport.return_value = response(payload)
    client = core.ClientFactory.get_client(provider, "test")
    assert client.process_with_vision("png", "model")["content"] == "ab"
    assert "image/png" in json.dumps(transport.call_args.kwargs["json"])


def test_datalab_poll(transport, tmp_path, monkeypatch):
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    path = tmp_path / "source.pdf"
    path.write_bytes(b"synthetic")
    client = core.DatalabClient("test")
    transport.side_effect = [response({"request_check_url": "https://external.invalid/job"})]
    with pytest.raises(core.ProviderError, match="destination"):
        client.process_document(path)
    transport.side_effect = [response({"request_check_url": "https://www.datalab.to/job"}),
                             response({}, 503), response({"status": "complete", "markdown": "ok"})]
    assert client.process_document(path)["content"] == "ok"
    assert [c.args[0] for c in transport.call_args_list] == ["POST", "POST", "GET", "GET"]


@pytest.mark.parametrize("bad", [chat("partial", "length"), chat(" "), chat(None),
                                  chat("[NO READABLE TEXT EXTRACTED]")])
def test_checkpoint_only_after_complete_chunk(tmp_path, transport, bad, monkeypatch):
    monkeypatch.setattr(core, "verify_local_model", Mock())
    # pytest's Windows temp directory inherits the runner ACL. Use a real
    # private checkpoint directory, just as a conversion job does.
    from doc2md.security import private_dir
    checkpoint_dir = private_dir(tmp_path / "chunks")
    converter = core.DocumentConverter()
    client = core.LocalClient()
    chunks = ["first", "x" * 20000 + "tail"]
    transport.side_effect = [response(chat("first")), response(chat("second")), response(bad)]
    with pytest.raises(core.ProviderError):
        converter._run_ai_chunks(chunks, client, "model", checkpoint_dir=checkpoint_dir)
    manifest = json.loads((checkpoint_dir / "checkpoint.json").read_text())
    assert manifest["chunk_index"] == 1 and manifest["parts"] == ["first"]
    assert "tail" in transport.call_args.kwargs["json"]["messages"][0]["content"]
    transport.side_effect = [response(chat("new")) for _ in range(3)]
    parts, _, _ = converter._run_ai_chunks(chunks, client, "changed", checkpoint_dir=checkpoint_dir)
    assert parts[0] == "new"
    split = converter._split_text(chunks[1])
    assert "".join(split) == chunks[1] and max(map(len, split)) <= 12000


def test_local_http_without_proxy_or_redirects(monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    seen = []

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/show":
                self.send_error(404)
                return
            seen.append((self.path, self.headers.get("Authorization"), body))
            if len(seen) == 2:
                self.send_response(307)
                self.send_header("Location", "https://external.invalid/")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(chat("local reply")).encode())

    monkeypatch.setenv("HTTP_PROXY", "http://external.invalid")
    monkeypatch.setenv("NO_PROXY", "")
    with HTTPServer(("127.0.0.1", 0), Stub) as stub:
        worker = Thread(target=stub.serve_forever, daemon=True)
        worker.start()
        try:
            client = core.LocalClient(f"http://127.0.0.1:{stub.server_port}/v1")
            assert client.enhance_markdown("synthetic", "example")["content"] == "local reply"
            with pytest.raises(core.ProviderError, match="307"):
                client.process_with_vision("png", "example")
        finally:
            stub.shutdown()
            worker.join()
    assert len(seen) == 2
    assert all(path == "/v1/chat/completions" and not auth for path, auth, _ in seen)
    assert seen[0][2]["model"] == "example"


def test_embedding_gate(monkeypatch):
    import rag_module
    sdk = Mock()
    monkeypatch.setattr(rag_module, "OpenAI", sdk)
    with pytest.raises(PermissionError):
        rag_module.EmbeddingClient("test")
    sdk.assert_not_called()
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    client = rag_module.EmbeddingClient("test")
    monkeypatch.delenv("DOC2MD_ALLOW_CLOUD")
    with pytest.raises(PermissionError):
        client.embed_batch(["synthetic"])
    with pytest.raises(PermissionError):
        client.embed_text("synthetic")
    sdk.return_value.embeddings.create.assert_not_called()


def test_datalab_timeout_does_not_duplicate_upload(tmp_path, monkeypatch, transport):
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    path = tmp_path / "source.pdf"
    path.write_bytes(b"synthetic")
    transport.side_effect = [requests.ConnectTimeout(), requests.ReadTimeout()]
    with pytest.raises(core.ProviderError, match="upload interrupted"):
        core.DatalabClient("test").process_document(path)
    assert transport.call_count == 2


@pytest.mark.parametrize("model", ["test-cloud", "test:CLOUD", "test-CLOUD:latest", "test:42-cloud "])
def test_cloud_tags_never_reach_local_transport(model, transport):
    transport.return_value = response(chat())
    with pytest.raises(core.ProviderError):
        core.LocalClient().enhance_markdown("synthetic", model)
    transport.assert_not_called()


@pytest.mark.parametrize("status", [404, 405, 307, 503, 200])
def test_ollama_lookup_fails_closed(transport, status):
    transport.return_value = response({}, status)
    with pytest.raises(core.ProviderError):
        core.LocalClient().enhance_markdown("synthetic", "example")
    assert transport.call_count == 1
    assert transport.call_args.args[1] == "http://127.0.0.1:11434/api/show"
    assert transport.call_args.kwargs["json"] == {"model": "example"}


@pytest.mark.parametrize("info", [
    {"details": {"parent_model": "gpt-oss:120b-cloud", "format": ""}},
    {"modelfile": "# built from\nFROM qwen3-coder:480b-cloud\nPARAMETER temperature 0\n"},
    {"details": {"family": "x"}, "model_info": {"general.from": "x"}, "modelfile": "from Minimax-M2:CLOUD"},
])
def test_models_derived_from_cloud_parents_are_rejected(info):
    assert core._remote_details(info)


def test_ordinary_local_model_info_is_not_remote():
    info = {"details": {"parent_model": "", "family": "llama"},
            "modelfile": "FROM /Users/me/.ollama/models/blobs/sha256-abc\n"}
    assert not core._remote_details(info)
