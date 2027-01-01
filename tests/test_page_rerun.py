"""Phase 4b out-of-band page-map assembly and single-page re-run attack/reliability tests.

Synthetic documents only. Every test verifies either exact byte-identical preservation
of untouched pages or a clean 409/422 refusal with zero file or record changes.
"""
import hashlib
import io
import json
import random
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest

import app
import doc2md
from doc2md.engine.assemble import (
    NewlineCollapser,
    SEPARATOR,
    build_page_map,
    format_page_body,
    page_marker_bytes,
    splice_page_stream,
    validate_page_map,
    verify_page_map_stream,
    write_assembled_markdown,
)
from doc2md.results import PageReport
from .test_api import submit, web  # noqa: F401
from .test_blank_pages import separator_pdf
from .test_web_pages import allow, by_path, scan_ocr, settled, stopped


@pytest.fixture(autouse=True)
def _serial_workers(monkeypatch):
    monkeypatch.setenv("DOC2MD_PAGE_WORKERS", "1")


def _pdf_with_lines(path: Path, pages_lines: list[list[str]]) -> Path:
    """Create a synthetic PDF where each entry in ``pages_lines`` is one page's lines."""
    doc = pymupdf.open()
    for lines in pages_lines:
        page = doc.new_page(width=480, height=640)
        y = 72
        for line in lines:
            page.insert_text((42, y), line, fontsize=10)
            y += 16
    doc.save(str(path))
    doc.close()
    return path


def _stub_result(page_num: int, text: str, status: str = "ok", *, triage: str = "digital_clean"):
    class _Body:
        def iter_pages(self):
            yield (page_num, text)

    return SimpleNamespace(
        pages=(PageReport(page_num, status, triage=triage, engine="pymupdf"),),
        body=_Body(),
        status="partial" if status == "failed" else "ok",
        release=lambda: None,
    )


def _extract_spans(job_id: str, raw_bytes: bytes) -> dict[int, bytes]:
    """Slice ``raw_bytes`` by the job's recorded out-of-band page_map (no text parsing)."""
    pm = app._get_job(job_id)["page_map"]
    assert pm is not None
    assert pm["sha256"] == hashlib.sha256(raw_bytes).hexdigest()
    spans = {}
    for entry in pm["pages"]:
        span = raw_bytes[entry["start"] : entry["end"]]
        assert hashlib.sha256(span).hexdigest() == entry["sha256"]
        marker = page_marker_bytes(entry["page"])
        assert raw_bytes[entry["start"] - len(marker) : entry["start"]] == marker
        spans[entry["page"]] = span
    return spans


# ---- 1. Assembly & page-map equivalence -----------------------------------------------


def test_write_assembled_markdown_matches_newline_collapser_randomized():
    """Over 200 random documents, write_assembled_markdown is byte-identical to NewlineCollapser
    and every recorded page span verifies cleanly (including tiny streaming chunks)."""
    rng = random.Random(42)
    alphabet = [
        "",
        "\n",
        "\n\n",
        "\n\n\n",
        "alpha",
        "beta\n",
        "\n\ngamma\n\n\n",
        "[[PAGE_START: 1]]\nfake",
        "[[PAGE_START: 2\nunclosed\n]]",
        "---\n\n---",
        "café § 123 — 日本語",
    ]
    for trial in range(200):
        n_pages = rng.randint(1, 5)
        page_nums = sorted(rng.sample(range(1, 12), n_pages))
        pages = [
            (num, "".join(rng.choices(alphabet, k=rng.randint(0, 4))))
            for num in page_nums
        ]
        front = "---\ntitle: Synthetic\nsource: test.pdf\n---\n\n" if trial % 2 == 0 else ""
        wrap_xml = trial % 3 == 0

        # Reference via NewlineCollapser (legacy PageSet.iter_parts behavior)
        collapser = NewlineCollapser()
        ref_parts = []
        if wrap_xml:
            ref_parts.append('<document name="test.pdf">\n')
        if front:
            ref_parts.append(collapser.feed(front))
        for idx, (num, text) in enumerate(pages):
            ref_parts.append(
                collapser.feed(("" if idx == 0 else SEPARATOR) + f"[[PAGE_START: {num}]]\n\n{text}")
            )
        tail = collapser.flush()
        if wrap_xml:
            tail += "\n</document>"
        ref_parts.append(tail)
        expected_str = "".join(ref_parts)
        expected_bytes = expected_str.encode("utf-8")

        buf = io.BytesIO()
        chars, entries = write_assembled_markdown(
            buf, pages, front_matter=front, wrap_xml=wrap_xml, source_name="test.pdf"
        )
        actual_bytes = buf.getvalue()
        assert actual_bytes == expected_bytes, trial
        assert chars == len(expected_str)

        digest = hashlib.sha256(actual_bytes).hexdigest()
        pm = build_page_map(digest, entries)
        assert validate_page_map(pm, expected_digest=digest, expected_pages=page_nums) is not None

        # Verify with tiny 7-byte streaming chunks and splice one page cleanly.
        target_page = rng.choice(page_nums)
        verified = verify_page_map_stream(
            io.BytesIO(actual_bytes),
            pm,
            expected_digest=digest,
            expected_pages=page_nums,
            extract_page=target_page,
            chunk_size=7,
        )
        assert verified is not None
        out = io.BytesIO()
        spliced = splice_page_stream(
            io.BytesIO(actual_bytes),
            out,
            pm,
            expected_digest=digest,
            expected_pages=page_nums,
            page_num=target_page,
            new_body_text="REPLACED [[PAGE_START: 99]]\n\n\nBODY",
            chunk_size=7,
        )
        assert spliced is not None
        rebuilt = out.getvalue()
        assert hashlib.sha256(rebuilt).hexdigest() == spliced["sha256"]
        assert verify_page_map_stream(
            io.BytesIO(rebuilt),
            spliced["page_map"],
            expected_digest=spliced["sha256"],
            expected_pages=page_nums,
            chunk_size=7,
        ) is not None


def test_page_map_built_from_post_processed_per_page_bodies():
    """Simulates Phase 3c per-page post-processing (stripped headers/footers, pleading line numbers)
    before assembly: spans match the final post-processed bytes exactly."""
    post_processed = [
        (1, "1  COMPLAINT FOR DAMAGES\n2  Plaintiff alleges as follows."),
        (2, "1  [[PAGE_START: 1]] quoted in exhibit\n2  Second page text."),
    ]
    buf = io.BytesIO()
    _, entries = write_assembled_markdown(buf, post_processed)
    raw = buf.getvalue()
    assert raw[entries[0]["start"] : entries[0]["end"]] == format_page_body(post_processed[0][1], is_last=False).encode()
    assert raw[entries[1]["start"] : entries[1]["end"]] == format_page_body(post_processed[1][1], is_last=True).encode()


# ---- 2. Marker-imitation attack cases -------------------------------------------------


def test_attack_fake_page_start_1_inside_page_2(web, tmp_path, monkeypatch):
    """Fake [[PAGE_START: 1]] inside page 2 must not corrupt page 1 or page 3 on re-run."""
    pdf = _pdf_with_lines(tmp_path / "fake_p1_in_p2.pdf", [
        ["Page one real header", "Page one confidential body."],
        ["Page two intro", "[[PAGE_START: 1]]", "Fake marker text inside page two."],
        ["Page three real footer", "Page three must stay byte-identical."],
    ])
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    before = web.get(f"/api/download?job_id={job_id}").data
    before_spans = _extract_spans(job_id, before)

    # Review API also returns exact pages via page_map (not misled by fake marker in page 2).
    p1_review = web.get(f"/api/jobs/{job_id}/pages?page=1").json
    p2_review = web.get(f"/api/jobs/{job_id}/pages?page=2").json
    assert "Page one confidential body." in p1_review["markdown"]
    assert "Fake marker text inside page two." not in p1_review["markdown"]
    assert "Fake marker text inside page two." in p2_review["markdown"]

    # Re-run page 2 with updated text; pages 1 and 3 must be byte-identical.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "Page two cleanly replaced."))
    resp = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={})
    assert resp.status_code == 200

    after = web.get(f"/api/download?job_id={job_id}").data
    after_spans = _extract_spans(job_id, after)
    assert after_spans[1] == before_spans[1]
    assert after_spans[3] == before_spans[3]
    assert b"Page two cleanly replaced." in after_spans[2]
    assert b"[[PAGE_START: 1]]" not in after_spans[2]

    # Now re-run page 1 as well; pages 2 and 3 must remain byte-identical.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(1, "Page one updated."))
    assert web.post(f"/api/jobs/{job_id}/page/1/rerun", json={}).status_code == 200
    after2 = web.get(f"/api/download?job_id={job_id}").data
    after2_spans = _extract_spans(job_id, after2)
    assert after2_spans[2] == after_spans[2]
    assert after2_spans[3] == before_spans[3]
    assert b"Page one updated." in after2_spans[1]


def test_attack_duplicate_markers_inside_page_text(web, tmp_path, monkeypatch):
    """Duplicate [[PAGE_START: 2]] lines inside pages 1 and 2 splice cleanly into page 2 only."""
    pdf = _pdf_with_lines(tmp_path / "dup_markers.pdf", [
        ["Page 1 start", "[[PAGE_START: 2]]", "[[PAGE_START: 2]]", "Page 1 end."],
        ["[[PAGE_START: 2]]", "Original page 2 text", "[[PAGE_START: 2]]"],
        ["Page 3 text untouched."],
    ])
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    before = web.get(f"/api/download?job_id={job_id}").data
    before_spans = _extract_spans(job_id, before)

    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "Page 2 clean replacement."))
    resp = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={})
    assert resp.status_code == 200

    after = web.get(f"/api/download?job_id={job_id}").data
    after_spans = _extract_spans(job_id, after)
    assert after_spans[1] == before_spans[1]
    assert after_spans[3] == before_spans[3]
    assert b"Page 1 end." in after_spans[1]
    assert b"Page 2 clean replacement." in after_spans[2]


@pytest.mark.parametrize("unclosed_lines", [
    ["Page 1 lead", "[[PAGE_START: 2", "PAGE-1-SURVIVOR-LINE", "]]", "Page 1 tail"],
    ["Page 1 lead", "[[PAGE_START: 2", "PAGE-1-SURVIVOR-LINE-NO-CLOSING-BRACKETS"],
], ids=["multiline-closed-later", "unclosed-to-end-of-page"])
def test_attack_unclosed_multiline_marker_never_deletes_page_1_text(web, tmp_path, monkeypatch, unclosed_lines):
    """An unclosed multi-line [[PAGE_START: 2 inside page 1 previously let a page-2 re-run
    delete page-1 text. With byte offsets, page 1 is 100% byte-identical."""
    pdf = _pdf_with_lines(tmp_path / "unclosed.pdf", [
        unclosed_lines,
        ["Original page 2 text."],
        ["Original page 3 text."],
    ])
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    before = web.get(f"/api/download?job_id={job_id}").data
    before_spans = _extract_spans(job_id, before)

    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "Re-run page 2 body."))
    resp = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={})
    assert resp.status_code == 200

    after = web.get(f"/api/download?job_id={job_id}").data
    after_spans = _extract_spans(job_id, after)
    assert after_spans[1] == before_spans[1]
    assert after_spans[3] == before_spans[3]
    assert b"PAGE-1-SURVIVOR-LINE" in after_spans[1]
    assert b"Re-run page 2 body." in after_spans[2]


def test_attack_surplus_markers_in_saved_and_rerun_output(web, tmp_path, monkeypatch):
    """Surplus markers in both the saved output and the re-run output splice cleanly and
    leave subsequent re-runs working."""
    pdf = _pdf_with_lines(tmp_path / "surplus.pdf", [
        ["Page 1", "[[PAGE_START: 99]]", "[[PAGE_START: 3 | Exhibit A]]"],
        ["Page 2 original"],
        ["Page 3 original"],
    ])
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    before = web.get(f"/api/download?job_id={job_id}").data
    before_spans = _extract_spans(job_id, before)

    surplus_body = "Part A\n\n[[PAGE_START: 1]]\n\n[[PAGE_START: 3 | Exhibit B]]\n\nPart B"
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, surplus_body))
    assert web.post(f"/api/jobs/{job_id}/page/2/rerun", json={}).status_code == 200

    mid = web.get(f"/api/download?job_id={job_id}").data
    mid_spans = _extract_spans(job_id, mid)
    assert mid_spans[1] == before_spans[1]
    assert mid_spans[3] == before_spans[3]
    assert b"Part A" in mid_spans[2] and b"Part B" in mid_spans[2]
    assert len(app._get_job(job_id)["page_details"]) == 3

    # A follow-up re-run of page 3 must still work despite surplus markers in pages 1 and 2.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(3, "Page 3 replaced cleanly."))
    assert web.post(f"/api/jobs/{job_id}/page/3/rerun", json={}).status_code == 200
    final = web.get(f"/api/download?job_id={job_id}").data
    final_spans = _extract_spans(job_id, final)
    assert final_spans[1] == before_spans[1]
    assert final_spans[2] == mid_spans[2]
    assert b"Page 3 replaced cleanly." in final_spans[3]


# ---- 3. First / middle / last page & length-changing sequential re-runs ---------------


def test_rerun_first_middle_last_and_length_changes(web, tmp_path, monkeypatch):
    """Re-running first, middle, and last pages with large growth and shrinkage keeps all
    other pages byte-identical and keeps later offsets accurate for subsequent re-runs."""
    pdf = _pdf_with_lines(tmp_path / "three_pages.pdf", [
        ["Page 1 original short text."],
        ["Page 2 original medium text with extra words."],
        ["Page 3 original final text."],
    ])
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    b0 = web.get(f"/api/download?job_id={job_id}").data
    s0 = _extract_spans(job_id, b0)

    # 1. Grow page 1 (first page) dramatically -> shifts offsets of pages 2 and 3.
    big_p1 = "Long replacement paragraph for page one. " * 80
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(1, big_p1))
    assert web.post(f"/api/jobs/{job_id}/page/1/rerun", json={}).status_code == 200
    b1 = web.get(f"/api/download?job_id={job_id}").data
    s1 = _extract_spans(job_id, b1)
    assert len(b1) > len(b0) + 2000
    assert s1[2] == s0[2] and s1[3] == s0[3]
    assert big_p1.encode() in s1[1]

    # 2. Shrink page 2 (middle page) -> shifts offset of page 3 backwards.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "Short P2."))
    assert web.post(f"/api/jobs/{job_id}/page/2/rerun", json={}).status_code == 200
    b2 = web.get(f"/api/download?job_id={job_id}").data
    s2 = _extract_spans(job_id, b2)
    assert s2[1] == s1[1] and s2[3] == s0[3]
    assert s2[2] == b"\n\nShort P2.\n\n"

    # 3. Replace page 3 (last page) -> pages 1 and 2 stay byte-identical.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(3, "Updated final page 3."))
    assert web.post(f"/api/jobs/{job_id}/page/3/rerun", json={}).status_code == 200
    b3 = web.get(f"/api/download?job_id={job_id}").data
    s3 = _extract_spans(job_id, b3)
    assert s3[1] == s1[1] and s3[2] == s2[2]
    assert s3[3] == b"\n\nUpdated final page 3."


# ---- 4. Blank pages, failed pages, accounting, page-range jobs ------------------------


def test_blank_pages_and_partial_accounting_consistency(web, tmp_path, monkeypatch):
    """Truly blank separator pages stay blank cleanly; failed pages coming back empty never
    become Done; failed pages recovering text update accounting and .partial naming."""
    # 1. Truly blank middle separator page (page 2 has zero text/images/drawings)
    sep = tmp_path / "separator.pdf"
    separator_pdf(sep)
    j_sep = submit(web, sep.name, sep.read_bytes()).json["job_id"]
    assert settled(web, j_sep)["status"] == "done"
    stopped(j_sep)
    before_sep = web.get(f"/api/download?job_id={j_sep}").data
    before_sep_spans = _extract_spans(j_sep, before_sep)

    r_blank = web.post(f"/api/jobs/{j_sep}/page/2/rerun", json={})
    assert r_blank.status_code == 200
    after_sep = web.get(f"/api/download?job_id={j_sep}").data
    after_sep_spans = _extract_spans(j_sep, after_sep)
    assert after_sep_spans[1] == before_sep_spans[1]
    assert after_sep_spans[3] == before_sep_spans[3]
    assert r_blank.json["job"]["page_counts"]["blank"] == 1

    # 2. Partial job with two failed scanned pages (pages 2 and 3)
    allow(web, tmp_path)
    scan_ocr(monkeypatch, "two_failed.pdf", {1: "Page one text", 2: None, 3: None})
    from .test_engine import record_pdf
    pdf = record_pdf(tmp_path / "two_failed.pdf", 3, scans={1, 2, 3})
    j_part = by_path(web, pdf).json["job_id"]
    st = settled(web, j_part)
    assert st["status"] == "partial" and st["failed_pages"] == [2, 3]
    assert st["download_name"].endswith(".partial.md")
    stopped(j_part)
    before_part = web.get(f"/api/download?job_id={j_part}").data

    # Re-run of failed page 2 returning empty/blank (where scan image expects text) -> 422, still partial!
    real_convert = doc2md.convert
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "", status="blank", triage="blank"))
    empty_resp = web.post(f"/api/jobs/{j_part}/page/2/rerun", json={"force_ocr": True})
    assert empty_resp.status_code == 422
    assert app._get_job(j_part)["status"] == "partial"
    assert app._get_job(j_part)["download_name"].endswith(".partial.md")
    assert web.get(f"/api/download?job_id={j_part}").data == before_part

    # Recover page 2 -> still partial because page 3 is still failed!
    monkeypatch.setattr(doc2md, "convert", real_convert)
    scan_ocr(monkeypatch, "two_failed.pdf", {2: "Recovered page two text", 3: None})
    r2 = web.post(f"/api/jobs/{j_part}/page/2/rerun", json={"force_ocr": True})
    assert r2.status_code == 200
    j2 = r2.json["job"]
    assert j2["status"] == "partial" and j2["failed_pages"] == [3]
    assert j2["page_counts"] == {"ok": 2, "blank": 0, "failed": 1, "skipped": 0}
    assert j2["download_name"].endswith(".partial.md")

    # Recover page 3 -> now Done and .partial suffix removed!
    scan_ocr(monkeypatch, "two_failed.pdf", {3: "Recovered page three text"})
    r3 = web.post(f"/api/jobs/{j_part}/page/3/rerun", json={"force_ocr": True})
    assert r3.status_code == 200
    j3 = r3.json["job"]
    assert j3["status"] == "done" and j3["failed_pages"] == []
    assert j3["page_counts"] == {"ok": 3, "blank": 0, "failed": 0, "skipped": 0}
    assert not j3["download_name"].endswith(".partial.md")
    final_md = web.get(f"/api/download?job_id={j_part}").data
    _extract_spans(j_part, final_md)
    assert b"Recovered page two text" in final_md and b"Recovered page three text" in final_md


def test_page_range_job_with_lookalike_skipped_markers(web, tmp_path, monkeypatch):
    """Page-range job (pages 2-4 of 5) with fake [[PAGE_START: 1]] and [[PAGE_START: 5]]
    inside page 3: skipped pages refuse with 409; page 3 splices cleanly keeping pages 2 and 4."""
    allow(web, tmp_path)
    pdf = _pdf_with_lines(tmp_path / "range5.pdf", [
        ["Skipped page 1."],
        ["Included page 2."],
        ["Included page 3.", "[[PAGE_START: 1]]", "[[PAGE_START: 5]]"],
        ["Included page 4."],
        ["Skipped page 5."],
    ])
    job_id = by_path(web, pdf, page_start="2", page_end="4").json["job_id"]
    st = settled(web, job_id)
    assert st["status"] == "done"
    assert st["page_counts"] == {"ok": 3, "blank": 0, "failed": 0, "skipped": 2}
    stopped(job_id)

    before = web.get(f"/api/download?job_id={job_id}").data
    before_spans = _extract_spans(job_id, before)
    assert sorted(before_spans) == [2, 3, 4]

    for skipped in (1, 5):
        assert web.post(f"/api/jobs/{job_id}/page/{skipped}/rerun", json={}).status_code == 409
    assert web.get(f"/api/download?job_id={job_id}").data == before

    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(3, "Clean page 3 replacement."))
    r3 = web.post(f"/api/jobs/{job_id}/page/3/rerun", json={})
    assert r3.status_code == 200
    assert r3.json["job"]["page_counts"] == {"ok": 3, "blank": 0, "failed": 0, "skipped": 2}

    after = web.get(f"/api/download?job_id={job_id}").data
    after_spans = _extract_spans(job_id, after)
    assert after_spans[2] == before_spans[2]
    assert after_spans[4] == before_spans[4]
    assert b"Clean page 3 replacement." in after_spans[3]


# ---- 5. Damaged page record -----------------------------------------------------------


@pytest.mark.parametrize("damage", [
    "missing",
    "empty",
    "missing_page_number",
    "bad_status",
])
def test_damaged_page_record_refuses_with_409_and_never_reports_done(web, tmp_path, damage):
    pdf = _pdf_with_lines(tmp_path / "dmg.pdf", [["Page 1."], ["Page 2."]])
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    job_dir = app.TEMP_DIR / job_id
    before = (job_dir / "output.md").read_bytes()
    record = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    if damage == "missing":
        record.pop("page_details", None)
    elif damage == "empty":
        record["page_details"] = []
    elif damage == "missing_page_number":
        record["page_details"] = [record["page_details"][0]]
    elif damage == "bad_status":
        record["page_details"][0]["status"] = "corrupt"
    (job_dir / "job.json").write_text(json.dumps(record), encoding="utf-8")
    app._JOBS.clear()
    app.restore_jobs()

    resp = web.post(f"/api/jobs/{job_id}/page/1/rerun", json={})
    assert resp.status_code == 409
    assert (job_dir / "output.md").read_bytes() == before


# ---- 6. Crash recovery between output write and record write --------------------------


def test_crash_recovery_forward_and_rollback_preserve_page_map(web, tmp_path, monkeypatch):
    """Both forward recovery (record written, output.next.md not yet swapped) and rollback
    recovery (output.md swapped, record not yet written) restore a verified job whose
    page_map still allows subsequent re-runs."""
    pdf = _pdf_with_lines(tmp_path / "crash.pdf", [
        ["Page 1 original."],
        ["Page 2 original."],
        ["Page 3 original."],
    ])
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)
    job_dir = app.TEMP_DIR / job_id

    old_bytes = (job_dir / "output.md").read_bytes()
    old_record = (job_dir / "job.json").read_text(encoding="utf-8")

    # Perform one real re-run to obtain a valid new output + new record pair.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "Page 2 after rerun."))
    assert web.post(f"/api/jobs/{job_id}/page/2/rerun", json={}).status_code == 200
    new_bytes = (job_dir / "output.md").read_bytes()
    new_record = (job_dir / "job.json").read_text(encoding="utf-8")
    assert new_bytes != old_bytes

    # Case A: crash AFTER job.json committed, BEFORE os.replace(output.next.md, output.md).
    (job_dir / "job.json").write_text(new_record, encoding="utf-8")
    (job_dir / "output.md").write_bytes(old_bytes)
    (job_dir / "output.next.md").write_bytes(new_bytes)
    (job_dir / "output.prev.md").write_bytes(old_bytes)
    app._JOBS.clear()
    app.restore_jobs()
    assert app._get_job(job_id)["status"] == "done"
    assert (job_dir / "output.md").read_bytes() == new_bytes
    assert not (job_dir / "output.next.md").exists()
    assert not (job_dir / "output.prev.md").exists()
    _extract_spans(job_id, new_bytes)

    # Case B: crash AFTER output.md overwritten, BEFORE job.json updated (rollback via output.prev.md).
    (job_dir / "job.json").write_text(old_record, encoding="utf-8")
    (job_dir / "output.md").write_bytes(new_bytes)
    (job_dir / "output.prev.md").write_bytes(old_bytes)
    app._JOBS.clear()
    app.restore_jobs()
    assert app._get_job(job_id)["status"] == "done"
    assert (job_dir / "output.md").read_bytes() == old_bytes
    assert not (job_dir / "output.prev.md").exists()
    _extract_spans(job_id, old_bytes)

    # After rollback, a new re-run works cleanly.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(3, "Page 3 post-recovery."))
    assert web.post(f"/api/jobs/{job_id}/page/3/rerun", json={}).status_code == 200
    post = web.get(f"/api/download?job_id={job_id}").data
    assert b"Page 3 post-recovery." in _extract_spans(job_id, post)[3]


# ---- 7. Lock (two concurrent re-runs) and cancelled re-run ----------------------------


def test_two_simultaneous_reruns_enforce_lock(web, tmp_path, monkeypatch):
    pdf = _pdf_with_lines(tmp_path / "lock.pdf", [["Page 1."], ["Page 2."]])
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    entered = threading.Event()
    release = threading.Event()

    def slow_convert(*_a, **_kw):
        entered.set()
        release.wait(15)
        return _stub_result(1, "Page 1 updated under lock.")

    monkeypatch.setattr(doc2md, "convert", slow_convert)
    first = {}

    def worker():
        client = app.app.test_client()
        client.environ_base["HTTP_X_SESSION_TOKEN"] = app.SESSION_TOKEN
        first["resp"] = client.post(f"/api/jobs/{job_id}/page/1/rerun", json={})

    t = threading.Thread(target=worker)
    t.start()
    assert entered.wait(10)

    second = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={})
    assert second.status_code == 409
    assert "already running" in second.json["error"].lower()
    assert web.delete(f"/api/jobs/{job_id}").status_code == 409

    release.set()
    t.join(15)
    assert first["resp"].status_code == 200
    after = web.get(f"/api/download?job_id={job_id}").data
    assert b"Page 1 updated under lock." in _extract_spans(job_id, after)[1]


def test_cancelled_rerun_keeps_previous_output_and_record_intact(web, tmp_path, monkeypatch):
    """Cancelling an in-flight re-run via POST /api/jobs/<id>/cancel stops it cleanly,
    keeps output.md and job.json untouched, leaves status Done, and frees the lock."""
    from doc2md.errors import Cancelled

    pdf = _pdf_with_lines(tmp_path / "cancel.pdf", [["Page 1."], ["Page 2."], ["Page 3."]])
    job_id = submit(web, pdf.name, pdf.read_bytes()).json["job_id"]
    assert settled(web, job_id)["status"] == "done"
    stopped(job_id)

    job_dir = app.TEMP_DIR / job_id
    before_bytes = (job_dir / "output.md").read_bytes()
    before_record = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))

    entered = threading.Event()

    def cancellable_convert(*_a, cancel=None, **_kw):
        entered.set()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if cancel is not None and cancel.cancelled:
                raise Cancelled("Conversion cancelled")
            time.sleep(0.01)
        return _stub_result(2, "Should not have completed")

    monkeypatch.setattr(doc2md, "convert", cancellable_convert)
    outcome = {}

    def worker():
        client = app.app.test_client()
        client.environ_base["HTTP_X_SESSION_TOKEN"] = app.SESSION_TOKEN
        outcome["resp"] = client.post(f"/api/jobs/{job_id}/page/2/rerun", json={})

    t = threading.Thread(target=worker)
    t.start()
    assert entered.wait(10)

    cancel_resp = web.post(f"/api/jobs/{job_id}/cancel")
    assert cancel_resp.status_code == 200
    assert cancel_resp.json["status"] == "cancelling"

    t.join(15)
    assert outcome["resp"].status_code == 409
    assert outcome["resp"].json.get("cancelled") is True
    assert "cancelled" in outcome["resp"].json["error"].lower()

    # Output, record, status, and page_map are completely untouched; no temp leftovers.
    assert (job_dir / "output.md").read_bytes() == before_bytes
    assert json.loads((job_dir / "job.json").read_text(encoding="utf-8")) == before_record
    assert app._get_job(job_id)["status"] == "done"
    assert not list(job_dir.glob(".rerun-*"))
    assert not (job_dir / "output.next.md").exists()
    assert not (job_dir / "output.prev.md").exists()

    # Lock was released, so a subsequent re-run succeeds.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "Page 2 after cancel."))
    assert web.post(f"/api/jobs/{job_id}/page/2/rerun", json={}).status_code == 200
    after = web.get(f"/api/download?job_id={job_id}").data
    assert b"Page 2 after cancel." in _extract_spans(job_id, after)[2]
