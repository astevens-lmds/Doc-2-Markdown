"""Phase 4b out-of-band page-map assembly and single-page re-run attack/reliability tests.

Synthetic documents only. Every test verifies either exact byte-identical preservation
of untouched pages or a clean 409/422 refusal with zero file or record changes.
"""
import hashlib
import io
import json
import os
import random
import re
import sys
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
from .test_engine import record_pdf
from .test_web_pages import allow, by_path, fresh_server_jobs, scan_ocr, settled, stopped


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


def _stub_result(page_num: int, text: str, status: str = "ok", *, triage: str = "digital_clean",
                 warnings: tuple = ()):
    class _Body:
        def iter_pages(self):
            yield (page_num, text)

    return SimpleNamespace(
        pages=(PageReport(page_num, status, triage=triage, engine="pymupdf"),),
        body=_Body(),
        warnings=tuple(warnings),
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


# ---- 8. Codex PR #16 review probes & hardening regression tests -----------------------


def _codex_make_pdf(lines):
    with pymupdf.open() as pdf:
        pdf.set_metadata({"title": "Café\n\n\n[[PAGE_START: 2]]\nSynthetic title"})
        for group in lines:
            p = pdf.new_page()
            for i, line in enumerate(group):
                p.insert_text((46, 70 + 20 * i), line)
        return pdf.tobytes()


def _codex_start(web, pdf_bytes, **opts):
    job = submit(web, "review.pdf", pdf_bytes, **opts).json["job_id"]
    assert settled(web, job)["status"] in ("done", "partial")
    stopped(job)
    return app.TEMP_DIR / job


def _codex_restart():
    app._JOBS.clear()
    app.restore_jobs()


def _codex_snapshot(folder):
    return tuple((folder / k).read_bytes() for k in ("output.md", "job.json"))


def _codex_post(web, folder, num):
    return web.post(f"/api/jobs/{folder.name}/page/{num}/rerun", json={})


def _codex_verify(folder):
    data, record = _codex_snapshot(folder)
    job = json.loads(record)
    assert job["artifacts"]["output.md"] == job["page_map"]["sha256"] == hashlib.sha256(data).hexdigest()
    assert app._get_job(folder.name)["page_map"] == job["page_map"]
    entries = {}
    prev = None
    for span in job["page_map"]["pages"]:
        n, a, b = span["page"], span["start"], span["end"]
        marker = f"[[PAGE_START: {n}]]".encode()
        assert data[a - len(marker) : a] == marker
        if prev is not None:
            assert data[prev : a - len(marker)] == b"---\n\n"
        assert hashlib.sha256(data[a:b]).hexdigest() == span["sha256"]
        entries[n] = (a, b)
        prev = b
    assert prev == len(data)
    return data, entries


def _codex_partial(web, tmp_path, monkeypatch):
    scan_ocr(monkeypatch, "review.pdf", {2: None})
    folder = _codex_start(web, record_pdf(tmp_path / "mixed.pdf", 2, scans={2}).read_bytes())
    assert app._get_job(folder.name)["failed_pages"] == [2]
    assert b"extraction failed" in _codex_snapshot(folder)[0]
    return folder


_CODEX_MARKERS = [
    ["A real first page", "---", "[[PAGE_START: 2]]", "First page tail stays here"],
    ["[[PAGE_START: 0002]]", "Second page body", "[[PAGE_START:"],
    ["3]]", "Third page body", "[[PAGE_START: 4]]", "[[PAGE_START: 2]]"],
    [],
    ["Last page", "[[PAGE_START: 99999999999]]", "---", "[[PAGE_START: 1]]"],
]


def test_splices_with_metadata_split_marker_and_blank(web, monkeypatch):
    folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS))
    data, spans = _codex_verify(folder)
    assert b"[[PAGE_START: 2]]" in data[: spans[1][0]]
    for n, needle in enumerate([b"First page tail", b"0002", b"Third page", b"", b"999999"], 1):
        a, b = spans[n]
        assert needle in data[a:b]
    assert data[slice(*spans[4])] == b"\n\n"
    for n, raw in [
        (2, "é" * 524300 + "\n---\n\n[[PAGE_START: 4]]\nreal body"),
        (5, "尾"),
        (1, "\n\n\nα\n\n\nβ"),
        (2, "short"),
        (3, "end\n[[PAGE_START:"),
    ]:
        a, b = spans[n]
        monkeypatch.setattr(doc2md, "convert", lambda *args, _n=n, _raw=raw, **kw: _stub_result(_n, _raw))
        assert _codex_post(web, folder, n).status_code == 200
        _codex_restart()
        after, spans = _codex_verify(folder)
        body = re.sub(r"\n{3,}", "\n\n", "\n\n" + raw + ("\n\n" if n != 5 else "")).encode()
        assert after == data[:a] + body + data[b:]
        data = after


def test_range_and_damaged_non_target_hash(web, monkeypatch):
    folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS), page_start="2", page_end="4")
    data, spans = _codex_verify(folder)
    assert list(spans) == [2, 3, 4]
    monkeypatch.setattr(doc2md, "convert", lambda *a, **kw: pytest.fail("must refuse before conversion"))
    for n in (1, 5):
        before = _codex_snapshot(folder)
        assert _codex_post(web, folder, n).status_code == 409
        assert _codex_snapshot(folder) == before
    record = json.loads(_codex_snapshot(folder)[1])
    record["page_map"]["pages"][-1]["sha256"] = "0" * 64
    (folder / "job.json").write_text(json.dumps(record))
    _codex_restart()
    before = _codex_snapshot(folder)
    assert _codex_post(web, folder, 2).status_code == 409
    assert _codex_snapshot(folder) == before


@pytest.mark.parametrize("damage", ["failed-status", "failed-row", "empty-ok"])
def test_inconsistent_status_restart(web, tmp_path, monkeypatch, damage):
    """Finding 1: damaged page records never restore as Done and refuse re-run with 409."""
    folder = (
        _codex_start(web, _codex_make_pdf([["Synthetic successful first page"], []]))
        if damage == "empty-ok"
        else _codex_partial(web, tmp_path, monkeypatch)
    )
    record = json.loads(_codex_snapshot(folder)[1])
    rows = record["page_details"]
    if damage == "failed-row":
        rows[1] = dict(rows[0], number=2)
    else:
        rows[1]["status"] = "ok"
    (folder / "job.json").write_text(json.dumps(record))
    _codex_restart()
    before = _codex_snapshot(folder)
    assert app._get_job(folder.name)["status"] != "done"
    response = _codex_post(web, folder, 1)
    _codex_restart()
    job = app._get_job(folder.name)
    fresh = fresh_server_jobs()[folder.name]
    assert (fresh["status"], fresh["failed_pages"]) == (job["status"], job["failed_pages"])
    assert job["status"] == "error" and fresh["status"] == "error"
    if damage != "empty-ok":
        assert b"extraction failed" in _codex_snapshot(folder)[0]
    assert response.status_code == 409 and _codex_snapshot(folder) == before


def test_repaired_page_loses_failure_warning(web, tmp_path, monkeypatch):
    """Finding 6: repairing a failed page clears its old OCR failure warnings from both summaries."""
    folder = _codex_partial(web, tmp_path, monkeypatch)
    scan_ocr(monkeypatch, "review.pdf", {2: "Recovered scanned page two text here."})
    response = _codex_post(web, folder, 2)
    assert response.status_code == 200
    job = response.json["job"]
    assert job["failed_pages"] == [] and job["status"] == "done"
    assert b"extraction failed" not in _codex_snapshot(folder)[0]
    for warnings in [job["warnings"], job["cost_info"]["warnings"]]:
        assert not any("Page 2: local OCR failed" in w for w in warnings), warnings


def test_source_mismatch(web):
    """Finding 2: replacing the retained review PDF is refused with 409 on re-run and preview."""
    folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS))
    before = _codex_snapshot(folder)
    (folder / app.REVIEW_SOURCE_NAME).write_bytes(_codex_make_pdf([["Foreign synthetic case text"]] * 5))
    response = _codex_post(web, folder, 2)
    assert response.status_code == 409 and _codex_snapshot(folder) == before
    img_resp = web.get(f"/api/jobs/{folder.name}/page/2/image")
    assert img_resp.status_code == 409
    meta = web.get(f"/api/jobs/{folder.name}/pages").json
    assert meta["has_source_preview"] is False
    assert meta["rerun_available"] is False


def test_preview_bad_map_never_borrows_another_page(web):
    """Finding 5: damaged page map refuses page-by-page preview (409) and never borrows another page."""
    folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS))
    record = json.loads(_codex_snapshot(folder)[1])
    record["page_map"]["pages"][-1]["end"] -= 1
    (folder / "job.json").write_text(json.dumps(record))
    _codex_restart()
    before = _codex_snapshot(folder)
    response = web.get(f"/api/jobs/{folder.name}/pages?page=2")
    assert _codex_post(web, folder, 2).status_code == 409 and _codex_snapshot(folder) == before
    assert response.status_code == 409
    # Whole-document unpaginated view stays available with a warning and rerun disabled.
    whole = web.get(f"/api/jobs/{folder.name}/pages")
    assert whole.status_code == 200
    assert whole.json["page_map_damaged"] is True
    assert whole.json["preview_warning"]
    assert whole.json["rerun_available"] is False
    assert isinstance(whole.json["markdown"], str) and "Second page body" in whole.json["markdown"]


def test_restart_retries_interrupted_swap(web, monkeypatch):
    """Finding 4: temporary failure promoting output.next.md keeps recovery file for next restart."""
    folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS))
    original, _ = _codex_snapshot(folder)
    monkeypatch.setattr(doc2md, "convert", lambda *a, **kw: _stub_result(2, "Revised text for page two."))
    assert _codex_post(web, folder, 2).status_code == 200
    new = _codex_snapshot(folder)
    (folder / "output.md").write_bytes(original)
    (folder / "output.next.md").write_bytes(new[0])
    (folder / "output.prev.md").write_bytes(original)
    replace = app.os.replace

    def interrupted(src, dst, *args, **kw):
        if Path(src) == folder / "output.next.md":
            raise OSError("temporary replacement failure")
        return replace(src, dst, *args, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(app.os, "replace", interrupted)
        _codex_restart()
        assert (folder / "output.next.md").is_file()
        assert app._get_job(folder.name)["status"] == "error"
        assert app._get_job(folder.name).get("recovery_pending") is True
    _codex_restart()
    assert _codex_snapshot(folder) == new and app._get_job(folder.name)["status"] == "done"
    assert not (folder / "output.next.md").exists()
    assert not (folder / "output.prev.md").exists()


def test_bulk_delete_cancel_at_commit(web, monkeypatch):
    folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS))
    before = _codex_snapshot(folder)
    backup = app._backup_output_file

    def cancel(job_dir):
        backup(job_dir)
        assert folder.name not in web.delete("/api/jobs").json["deleted"]
        assert web.post(f"/api/jobs/{folder.name}/cancel").status_code == 200

    monkeypatch.setattr(app, "_backup_output_file", cancel)
    monkeypatch.setattr(doc2md, "convert", lambda *a, **kw: _stub_result(2, "Revised page."))
    assert _codex_post(web, folder, 2).status_code == 409
    assert _codex_snapshot(folder) == before
    assert not list(folder.glob("output.*.md"))
    assert folder.name in web.delete("/api/jobs").json["deleted"]


def test_real_docling_worker(web, tmp_path, monkeypatch):
    from doc2md import models
    from doc2md.engine import docling_engine, run

    host = models.platform_models_dir()
    if not models.models_ready(host):
        pytest.skip("No installed local models")
    folder = _codex_partial(web, tmp_path, monkeypatch)
    monkeypatch.setenv("DOC2MD_MODELS_DIR", str(host))
    monkeypatch.setenv("DOC2MD_MEMORY_GB", "16")
    monkeypatch.delenv("DOC2MD_PAGE_WORKERS", raising=False)
    observed = []
    original = run._Runner._run_pool

    def trace(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        observed.append((list(self.pool._processes), list(self.held), self.execution.slots.docling_count))
        return result

    monkeypatch.setattr(run._Runner, "_run_pool", trace)
    before = set(sys.modules)
    data, spans = _codex_verify(folder)
    response = _codex_post(web, folder, 2)
    assert response.status_code == 200 and response.json["page"]["engine"] == "docling"
    assert len(observed) == 1
    pids, slots, cap = observed[0]
    assert len(pids) == 1 and os.getpid() not in pids
    assert len(slots) == 1 and len(slots[0]) == 2 and cap <= 2
    assert not docling_engine._CONVERTER_CACHE
    assert "docling.document_converter" not in set(sys.modules) - before
    after, new_spans = _codex_verify(folder)
    assert data[: spans[2][0]] == after[: new_spans[2][0]]
    assert after != data and b"extraction failed" not in after


def test_live_accounting_edit_refuses_before_conversion(web, monkeypatch):
    """Finding 1: live edit to failed_pages in job.json refuses with 409 before conversion."""
    folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS))
    record = json.loads(_codex_snapshot(folder)[1])
    record["failed_pages"] = [2]
    (folder / "job.json").write_text(json.dumps(record))
    before = _codex_snapshot(folder)
    calls = []

    def convert(*a, **kw):
        calls.append(1)
        return _stub_result(1, "Revised first page text.")

    monkeypatch.setattr(doc2md, "convert", convert)
    response = _codex_post(web, folder, 1)
    assert (response.status_code, len(calls), before == _codex_snapshot(folder)) == (409, 0, True)


@pytest.mark.parametrize("rollback_ok", [True, False])
def test_swap_and_record_rollback(web, monkeypatch, rollback_ok):
    """Finding 4: failed output swap + failed record rollback keeps output.next.md and recovers on restart."""
    folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS))
    before = _codex_snapshot(folder)
    real_replace = app.os.replace
    swapping = False

    def fault(src, dst, *args, **kwargs):
        nonlocal swapping
        if Path(src) == folder / "output.next.md":
            swapping = True
            raise OSError("output replacement failed")
        if swapping and not rollback_ok and Path(dst) == folder / "job.json":
            raise OSError("record rollback failed")
        return real_replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(doc2md, "convert", lambda *a, **kw: _stub_result(2, "Updated synthetic second page."))
        mp.setattr(app.os, "replace", fault)
        assert _codex_post(web, folder, 2).status_code == 500
    assert swapping and _codex_snapshot(folder)[0] == before[0]
    if rollback_ok:
        assert _codex_snapshot(folder) == before
    else:
        assert (folder / "output.next.md").is_file()
        assert app._get_job(folder.name)["status"] == "error"
        assert app._get_job(folder.name).get("recovery_pending") is True
    _codex_restart()
    assert app._get_job(folder.name)["status"] == "done"
    assert not app._get_job(folder.name).get("recovery_pending")
    _codex_verify(folder)


def test_expired_job_at_startup(web):
    folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS))
    for f in folder.iterdir():
        os.utime(f, (1, 1))
    _codex_restart()
    assert not folder.exists() and _codex_post(web, folder, 2).status_code == 404


def test_empty_replacement_over_real_content(web, monkeypatch):
    folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS))
    before = _codex_snapshot(folder)
    for status in ("failed", "ok", "blank"):
        monkeypatch.setattr(doc2md, "convert", lambda *_a, _s=status, **_kw: _stub_result(2, " \n ", _s, triage="blank"))
        assert _codex_post(web, folder, 2).status_code == 422
        assert _codex_snapshot(folder) == before


def test_review_membership_changes_after_repair(web, tmp_path, monkeypatch):
    scan_ocr(monkeypatch, "review.pdf", {1: None})
    source = record_pdf(tmp_path / "scan.pdf", 1, scans={1})
    with pymupdf.open(source) as pdf:
        for length in (20, 45, 300):
            page = pdf.new_page()
            for i in range(0, length, 50):
                page.insert_text((46, 70 + i), "a" * min(50, length - i))
        folder = _codex_start(web, pdf.tobytes())

    def flagged():
        return [e["number"] for e in app._get_job(folder.name)["page_details"] if e["needs_review"]]

    assert flagged() == [1]
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(1, "Repaired page. " * 40))
    assert _codex_post(web, folder, 1).status_code == 200
    assert flagged() == [2]


# ---- 9. Dedicated tests for Findings 1-6 edge cases and Phase 3c tolerance ------------


def test_failure_notice_detected_even_if_checksum_recomputed_and_phase3c_extra_fields_tolerated(
    web, tmp_path, monkeypatch
):
    """Finding 1: failure notice is rejected even when length > 15 and checksum is recomputed;
    extra Phase 3c page_details fields (lost_chars, lost_ratio, bates) are tolerated."""
    folder = _codex_partial(web, tmp_path, monkeypatch)
    record = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    # Even if every metadata field AND page_record_sha256 were rewritten to claim page 2 succeeded,
    # the [Page 2 extraction failed. Review the original.] text inside page 2's span must still fail validation.
    record["status"] = "done"
    record["failed_pages"] = []
    record["download_name"] = Path(record["filename"]).stem + ".md"
    record["page_counts"] = {"ok": 2, "blank": 0, "failed": 0, "skipped": 0}
    record["cost_info"]["failed_pages"] = []
    record["page_details"][1]["status"] = "ok"
    record["page_details"][1]["low_text"] = False
    record["page_details"][1]["needs_review"] = False
    record["page_details"][1]["reasons"] = []
    record["page_details"][1].pop("fallback", None)
    record["needs_review_count"] = sum(1 for d in record["page_details"] if d["needs_review"])
    record["page_record_sha256"] = app._compute_page_record_digest(record)
    (folder / "job.json").write_text(json.dumps(record), encoding="utf-8")

    _codex_restart()
    assert app._get_job(folder.name)["status"] == "error"
    assert _codex_post(web, folder, 1).status_code == 409

    # Phase 3c extra fields on a clean job must validate, restore as Done, and survive re-run.
    clean = _codex_start(web, _codex_make_pdf([["Page one body text."], ["Page two body text."]]))
    clean_rec = json.loads((clean / "job.json").read_text(encoding="utf-8"))
    clean_rec["page_details"][0]["lost_chars"] = 0
    clean_rec["page_details"][0]["lost_ratio"] = 0.0
    clean_rec["page_details"][0]["bates"] = "ABC-0001"
    clean_rec["page_details"][1]["lost_chars"] = 3
    clean_rec["page_details"][1]["lost_ratio"] = 0.02
    clean_rec["page_details"][1]["bates"] = "ABC-0002"
    clean_rec["page_record_sha256"] = app._compute_page_record_digest(clean_rec)
    (clean / "job.json").write_text(json.dumps(clean_rec), encoding="utf-8")

    _codex_restart()
    assert app._get_job(clean.name)["status"] == "done"
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(1, "Updated page one text."))
    resp = _codex_post(web, clean, 1)
    assert resp.status_code == 200
    # Untouched page 2 keeps its Phase 3c fields.
    p2 = resp.json["job"]["page_details"][1]
    assert p2["lost_chars"] == 3 and p2["lost_ratio"] == 0.02 and p2["bates"] == "ABC-0002"


@pytest.mark.parametrize(
    "bad_name",
    [
        "/tmp/escape-target.pdf",
        "../../escape-target.pdf",
        "sub/dir.pdf",
        "sub\\dir.pdf",
        ".hidden.pdf",
        "..",
        "a..b.pdf",
    ],
)
def test_damaged_input_name_rejected_at_restore_and_never_writes_outside_job(web, tmp_path, bad_name):
    """Finding 3: invalid input_name is rejected at restore and on re-run without writing outside job."""
    folder = _codex_start(web, _codex_make_pdf([["Page one."], ["Page two."]]))
    outside_target = tmp_path / "escape-target.pdf"
    if bad_name.startswith("/"):
        bad_name = str(outside_target)
    record = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    record["input_name"] = bad_name
    (folder / "job.json").write_text(json.dumps(record), encoding="utf-8")

    _codex_restart()
    state = app._get_job(folder.name)
    assert state["status"] == "error"
    assert state["input_name"] is None
    assert _codex_post(web, folder, 1).status_code == 409
    assert not outside_target.exists()


def test_source_sha256_verified_on_exact_copied_bytes(web, monkeypatch):
    """Finding 2: even if .review-source.pdf changes after eligibility check, the copied bytes are rejected."""
    folder = _codex_start(web, _codex_make_pdf([["Page one."], ["Page two."]]))
    before = _codex_snapshot(folder)
    real_check = app._check_rerun_eligibility

    def swap_after_check(*args, **kwargs):
        res = real_check(*args, **kwargs)
        if kwargs.get("verify_disk") and res[0]:
            (folder / app.REVIEW_SOURCE_NAME).write_bytes(_codex_make_pdf([["Swapped PDF"], ["Page 2"]]))
        return res

    monkeypatch.setattr(app, "_check_rerun_eligibility", swap_after_check)
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: pytest.fail("must not convert mismatched bytes"))
    resp = _codex_post(web, folder, 1)
    assert resp.status_code == 409
    assert _codex_snapshot(folder) == before


def test_rerun_replaces_only_repaired_page_warnings_and_preserves_unrelated(web, tmp_path, monkeypatch):
    """Finding 6: re-running a page replaces only that page's warnings and rebuilds both summaries."""
    folder = _codex_partial(web, tmp_path, monkeypatch)
    # Seed a general document warning and an unrelated page-1 warning alongside page 2's OCR failure.
    record = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    record["page_warnings"] = {
        "general": ["Mixed page orientation detected on page(s) 1."],
        "pages": {
            "1": ["Page 1: low contrast detected."],
            "2": ["Page 2: local OCR failed (Timeout)."],
        },
    }
    rebuilt = app._rebuild_warnings(record["page_warnings"], 2)
    record["warnings"] = rebuilt
    record["cost_info"]["warnings"] = list(rebuilt)
    (folder / "job.json").write_text(json.dumps(record), encoding="utf-8")
    _codex_restart()

    # Re-run page 2 with a new warning: replaces old page 2 warning, preserves general + page 1 warnings.
    monkeypatch.setattr(
        doc2md,
        "convert",
        lambda *_a, **_kw: _stub_result(
            2,
            "Recovered page two with fallback.",
            warnings=("Page 2: Docling OCR returned no text; fell back to local Tesseract.",),
        ),
    )
    r1 = _codex_post(web, folder, 2)
    assert r1.status_code == 200
    j1 = r1.json["job"]
    expected1 = [
        "Mixed page orientation detected on page(s) 1.",
        "Page 1: low contrast detected.",
        "Page 2: Docling OCR returned no text; fell back to local Tesseract.",
    ]
    assert j1["warnings"] == expected1
    assert j1["cost_info"]["warnings"] == expected1

    # Re-run page 2 cleanly (no warnings): clears page 2 warning while keeping general + page 1 warnings.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "Clean page two body text."))
    r2 = _codex_post(web, folder, 2)
    assert r2.status_code == 200
    j2 = r2.json["job"]
    expected2 = [
        "Mixed page orientation detected on page(s) 1.",
        "Page 1: low contrast detected.",
    ]
    assert j2["warnings"] == expected2
    assert j2["cost_info"]["warnings"] == expected2


def test_legacy_job_without_page_map_still_uses_marker_preview(web):
    """Finding 5: legacy jobs that genuinely have no page_map still allow marker-based preview."""
    folder = _codex_start(web, _codex_make_pdf([["Legacy page one."], ["Legacy page two."]]))
    record = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    record.pop("page_map", None)
    (folder / "job.json").write_text(json.dumps(record), encoding="utf-8")
    _codex_restart()
    p2 = web.get(f"/api/jobs/{folder.name}/pages?page=2")
    assert p2.status_code == 200
    assert "Legacy page two." in p2.json["markdown"]
    assert p2.json["rerun_available"] is False
