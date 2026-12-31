import io
import time
from unittest.mock import Mock
import pytest

import app
import pdf_to_markdown as core
from .test_safety import make_pdf


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "CONFIG_FILE", tmp_path / "config.json")
    monkeypatch.setattr(app, "TEMP_DIR", tmp_path / "jobs")
    app.TEMP_DIR.mkdir()
    monkeypatch.setattr(app, "_JOBS", {})
    client = app.app.test_client()
    client.environ_base["HTTP_X_SESSION_TOKEN"] = app.SESSION_TOKEN
    return client


def test_access_control():
    client = app.app.test_client()
    assert client.get("/api/status").json["status"] == "online"
    assert client.get("/", headers={"Host": "external.invalid"}).status_code == 403
    assert client.get("/", headers={"Origin": "https://external.invalid"}).status_code == 403
    for host in ["127.0.0.1:5005", "localhost", "[::1]:5005"]:
        page = client.get("/", headers={"Host": host})
        assert app.SESSION_TOKEN in page.text and "openrouter" not in page.text
        assert "Access-Control-Allow-Origin" not in page.headers
    for path in ("config", "models", "jobs", "logs", "download", "convert/status/1"):
        assert client.get("/api/" + path).status_code == 403
    for path in ("config", "convert", "estimate"):
        assert client.post("/api/" + path).status_code == 403
    assert client.delete("/api/jobs/1").status_code == 403
    assert client.get("/app.js").status_code == 200


def test_private_settings(web, monkeypatch):
    config = core.load_config()
    config["api_keys"]["datalab"] = "secret-marker"
    config.update(active_provider="datalab", default_model="datalab/marker-ocr",
                  openrouter_api_key="secret-marker", custom_prompt="secret-marker")
    core.save_config(config)
    assert web.get("/api/models?all_providers=true").json["providers"] == ["local"]
    assert web.get("/api/models?provider=openrouter").status_code == 400
    response = web.get("/api/config")
    assert response.json["api_keys"]["datalab"] is True
    assert "secret-marker" not in response.text
    assert web.post("/api/config", json={"local_base_url": "http://external.invalid"}).status_code == 400
    assert web.post("/api/config", json={"DOC2MD_ALLOW_CLOUD": "1"}).status_code == 400
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    response = web.post("/api/config", json={"api_keys": {"google": "secret-marker"}})
    assert response.status_code == 200 and "secret-marker" not in response.text
    assert response.json["config"]["api_keys"]["google"] is True
    assert response.json["config"]["api_keys"]["datalab"] is True


def submit(web, filename="note.txt", content=b"sample", **options):
    return web.post("/api/convert", data={"file": (io.BytesIO(content), filename), **options})


def finished(web, job_id):
    for _ in range(300):
        response = web.get("/api/convert/status/" + job_id)
        if response.json["status"] in ("done", "partial", "error"):
            return response.json
        time.sleep(.02)
    pytest.fail("worker did not finish")


def test_isolated_downloads(web, tmp_path):
    ids = [submit(web).json["job_id"] for _ in range(2)]
    assert ids[0] != ids[1]
    state = finished(web, ids[0])
    assert finished(web, ids[1])["status"] == state["status"] == "done"
    assert "path" not in state and str(tmp_path) not in str(state)
    assert "log_file" not in web.get("/api/status").json
    assert web.get("/api/download?path=/etc/hosts").status_code == 404
    url = "/api/download?job_id=" + ids[0]
    assert web.get(url).data == b"sample"
    output = app.TEMP_DIR / ids[0] / "output.md"
    output.unlink()
    output.symlink_to(app.TEMP_DIR / ids[1] / "output.md")
    assert web.get(url).status_code == 404


def test_no_client_for_local_modes(web, tmp_path, monkeypatch):
    make_pdf(tmp_path / "sample.pdf", ["text"])
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    config = core.load_config()
    config["api_keys"]["datalab"] = "test"
    config.update(active_provider="datalab", default_model="datalab/marker-ocr")
    core.save_config(config)
    factory = Mock(side_effect=AssertionError("AI disabled"))
    monkeypatch.setattr(core.ClientFactory, "get_client", factory)
    for ocr in ("true", "false"):
        result = submit(web, "sample.pdf", (tmp_path / "sample.pdf").read_bytes(),
                        provider="datalab", model="datalab/marker-ocr", use_ocr=ocr)
        state = finished(web, result.json["job_id"])
        assert state["status"] == "done" and state["provider"] == "local" and state["model"] is None
    factory.assert_not_called()


def test_validate_before_queuing(web, monkeypatch):
    assert web.post("/api/config", json={"local_model": "sample"}).status_code == 200
    for options in (dict(provider="openai", model="gpt-4o-mini"), dict(provider="missing"),
                    dict(provider="local", model="other"),
                    dict(provider="local", model="sample", use_ocr="true"),
                    dict(provider="local", model="sample", vision_model="other")):
        assert submit(web, "test.pdf", use_ai="true", **options).status_code == 400
    monkeypatch.setenv("DOC2MD_ALLOW_CLOUD", "1")
    assert submit(web, "test.pdf", use_ai="true", provider="openai", model="gpt-4o-mini").status_code == 400
    assert web.post("/api/config", json={"api_keys": {"openai": "test"}}).status_code == 200
    assert submit(web, "test.pdf", use_ai="true", provider="openai", model="invalid").status_code == 400
    assert not app._JOBS


def test_partial_status(web, tmp_path, monkeypatch):
    make_pdf(tmp_path / "sample.pdf", ["text", "scan"])
    monkeypatch.setattr(app.converter, "ocr_page", lambda page: "")
    monkeypatch.setattr(core, "verify_local_model", Mock())
    assert web.post("/api/config", json={"local_model": "sample", "local_vision": True,
                                         "local_acknowledged": True}).status_code == 200
    monkeypatch.setattr(core.LocalClient, "process_with_vision", Mock(side_effect=TimeoutError))
    result = submit(web, "sample.pdf", (tmp_path / "sample.pdf").read_bytes(),
                    provider="local", model="sample", use_ai="true", use_ocr="true")
    state = finished(web, result.json["job_id"])
    assert state["status"] == "partial" and state["failed_pages"] == [2]
    assert state["provider"] == "local" and state["model"] == "sample"
    assert "digital record" in web.get("/api/download?job_id=" + state["job_id"]).text


def test_blank_separator_web_rerun(web, tmp_path):
    from .test_blank_pages import separator_pdf
    path = tmp_path / "record.pdf"
    separator_pdf(path)
    ids = [submit(web, path.name, path.read_bytes()).json["job_id"] for _ in range(2)]
    for job_id in ids:
        state = finished(web, job_id)
        assert state["status"] == "done" and state["cost_info"]["blank_pages"] == [2]
        assert "extraction failed" not in web.get("/api/download?job_id=" + job_id).text


def test_local_acknowledgement_and_cloud_tags(web, monkeypatch):
    for model in ("test-cloud", "test:Cloud", "test-cloud:latest"):
        assert web.post("/api/config", json={"local_model": model}).status_code == 400
    assert web.post("/api/config", json={"local_model": "sample"}).status_code == 200
    assert web.get("/api/models").json["models"] == {}
    assert submit(web, "test.pdf", provider="local", model="sample", use_ai="true").status_code == 400
    assert web.post("/api/config", json={"local_acknowledged": True}).status_code == 200
    assert web.get("/api/config").json["local_acknowledged"] is True
    change = web.post("/api/config", json={"local_base_url": "http://127.0.0.1:1234/v1"})
    assert change.json["config"]["local_acknowledged"] is False


def test_ollama_show_before_picker_and_inference(web):
    import json
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    seen = []
    metadata = {"details": {"family": "sample"}}

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, body))
            self.send_response(200)
            self.end_headers()
            result = metadata if self.path == "/api/show" else {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
            self.wfile.write(json.dumps(result).encode())

    with HTTPServer(("127.0.0.1", 0), Stub) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1"
            assert web.post("/api/config", json={"local_base_url": url, "local_model": "sample",
                                                  "local_acknowledged": True}).status_code == 200
            assert "sample" in web.get("/api/models").json["models"]
            client = core.LocalClient(url)
            assert client.enhance_markdown("synthetic", "sample")["content"] == "ok"
            for details in ({"remote_host": "external.invalid"}, {"remote_model": "other"},
                            {"details": {"cloud": True}}, {"details": {"remote_host": "external.invalid"}}):
                metadata.update(details)
                seen.clear()
                assert not web.get("/api/models").json["models"]
                assert submit(web, "test.pdf", provider="local", model="sample", use_ai="true").status_code == 400
                with pytest.raises(core.ProviderError):
                    client.process_with_vision("synthetic-image", "sample")
                assert seen and all(call == ("/api/show", {"model": "sample"}) for call in seen)
                metadata.clear()
        finally:
            server.shutdown()
            worker.join()
