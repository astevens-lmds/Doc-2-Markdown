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
def test_checkpoint_only_after_complete_chunk(tmp_path, transport, bad):
    converter = core.DocumentConverter()
    client = core.LocalClient()
    chunks = ["first", "x" * 20000 + "tail"]
    transport.side_effect = [response(chat("first")), response(chat("second")), response(bad)]
    with pytest.raises(core.ProviderError):
        converter._run_ai_chunks(chunks, client, "model", checkpoint_dir=tmp_path)
    manifest = json.loads((tmp_path / "checkpoint.json").read_text())
    assert manifest["chunk_index"] == 1 and manifest["parts"] == ["first"]
    assert "tail" in transport.call_args.kwargs["json"]["messages"][0]["content"]
    transport.side_effect = [response(chat("new")) for _ in range(3)]
    parts, _, _ = converter._run_ai_chunks(chunks, client, "changed", checkpoint_dir=tmp_path)
    assert parts[0] == "new"
    split = converter._split_text(chunks[1])
    assert "".join(split) == chunks[1] and max(map(len, split)) <= 12000
