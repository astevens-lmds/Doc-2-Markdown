"""Single-page re-run ships switched off (page boundaries are still in-band in the Markdown)."""
import app

from .test_api import finished, submit, web  # noqa: F401
from .test_blank_pages import separator_pdf


def test_rerun_is_off_by_default(web, tmp_path):
    assert app.RERUN_ENABLED is False
    assert web.get("/api/status").json["features"]["rerun_page"] is False

    path = tmp_path / "record.pdf"
    separator_pdf(path)
    job_id = submit(web, path.name, path.read_bytes()).json["job_id"]
    assert finished(web, job_id)["status"] == "done"
    before = web.get("/api/download?job_id=" + job_id).data

    response = web.post(f"/api/jobs/{job_id}/page/1/rerun", json={})
    assert response.status_code == 404
    assert web.get("/api/download?job_id=" + job_id).data == before
