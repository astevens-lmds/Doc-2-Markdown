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
    replace = app.fs.replace

    def interrupted(src, dst, *args, **kw):
        if Path(src) == folder / "output.next.md":
            raise OSError("temporary replacement failure")
        return replace(src, dst, *args, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(app.fs, "replace", interrupted)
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
    real_replace = app.fs.replace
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
        mp.setattr(app.fs, "replace", fault)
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


def _install_legacy_fixture(fixture_name: str, job_id: str | None = None) -> Path:
    """Copy a real legacy fixture generated by 5f9a3b9 or 1123545 into app.TEMP_DIR.

    Ensures a synthetic ``.review-source.pdf`` is present on disk (matching what the
    older version saved alongside ``job.json`` and ``output.md``) so restore tests
    verify that unhashed review PDFs are never advertised.
    """
    import shutil

    src = Path(__file__).resolve().parent / "fixtures" / "legacy" / fixture_name
    assert src.is_dir(), f"Missing legacy fixture {src}"
    jid = job_id or hashlib.md5(fixture_name.encode()).hexdigest()
    dst = app.TEMP_DIR / jid
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    review_pdf = dst / app.REVIEW_SOURCE_NAME
    if not review_pdf.exists():
        review_pdf.write_bytes(_codex_make_pdf([["Legacy synthetic page 1."], ["Legacy synthetic page 2."]]))
    now = time.time()
    for f in dst.iterdir():
        os.utime(f, (now, now))
    return dst


def test_failure_notice_tracking_and_phase3c_extra_fields_tolerated(
    web, tmp_path, monkeypatch
):
    """Engine-generated failure notices are tracked by page number (failure_notice_pages)
    independently of text content; Phase 3c extra page_details fields are tolerated and
    covered by record_sha256."""
    folder = _codex_partial(web, tmp_path, monkeypatch)
    record = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    assert record["record_version"] == app.RECORD_VERSION
    assert record["failure_notice_pages"] == [2]
    assert record["record_sha256"] == app._compute_record_digest(record)

    # Editing page_details/failed_pages while leaving failure_notice_pages=[2] fails validation
    # even if record_sha256 were recomputed.
    tampered = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    tampered["status"] = "done"
    tampered["failed_pages"] = []
    tampered["download_name"] = Path(tampered["filename"]).stem + ".md"
    tampered["page_counts"] = {"ok": 2, "blank": 0, "failed": 0, "skipped": 0}
    tampered["cost_info"]["failed_pages"] = []
    tampered["page_details"][1]["status"] = "ok"
    tampered["page_details"][1]["low_text"] = False
    tampered["page_details"][1]["needs_review"] = False
    tampered["page_details"][1]["reasons"] = []
    tampered["page_details"][1].pop("fallback", None)
    tampered["needs_review_count"] = sum(1 for d in tampered["page_details"] if d["needs_review"])
    tampered["record_sha256"] = app._compute_record_digest(tampered)
    (folder / "job.json").write_text(json.dumps(tampered), encoding="utf-8")

    _codex_restart()
    assert app._get_job(folder.name)["status"] == "error"
    assert _codex_post(web, folder, 1).status_code == 409

    # Phase 3c extra fields on a clean job validate, restore as Done, and survive re-run.
    clean = _codex_start(web, _codex_make_pdf([["Page one body text."], ["Page two body text."]]))
    clean_rec = json.loads((clean / "job.json").read_text(encoding="utf-8"))
    clean_rec["page_details"][0]["lost_chars"] = 0
    clean_rec["page_details"][0]["lost_ratio"] = 0.0
    clean_rec["page_details"][0]["bates"] = ["ABC-000001"]
    clean_rec["page_details"][1]["lost_chars"] = 3
    clean_rec["page_details"][1]["lost_ratio"] = 0.02
    clean_rec["page_details"][1]["bates"] = ["ABC-000002"]
    clean_rec["record_sha256"] = app._compute_record_digest(clean_rec)
    (clean / "job.json").write_text(json.dumps(clean_rec), encoding="utf-8")

    _codex_restart()
    assert app._get_job(clean.name)["status"] == "done"
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(1, "Updated page one text. ABC-000001"))
    resp = _codex_post(web, clean, 1)
    assert resp.status_code == 200
    # Untouched page 2 keeps its Phase 3c fields.
    p2 = resp.json["job"]["page_details"][1]
    assert p2["lost_chars"] == 3 and p2["lost_ratio"] == 0.02 and p2["bates"] == ["ABC-000002"]


@pytest.mark.parametrize(
    "bad_name",
    [
        "/tmp/escape-target.pdf",
        "../../escape-target.pdf",
        "sub/dir.pdf",
        "sub\\dir.pdf",
        ".hidden.pdf",
        "..",
        "..leading.pdf",
        "nul\x00byte.pdf",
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
        "missing_model_pages": [],
    }
    rebuilt = app._rebuild_warnings(record["page_warnings"], 2)
    record["warnings"] = rebuilt
    record["cost_info"]["warnings"] = list(rebuilt)
    record["record_sha256"] = app._compute_record_digest(record)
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


def test_real_legacy_5f9a3b9_and_1123545_fixtures_restore_readonly(web):
    """Part C: real records generated by 5f9a3b9 (simple & middle blank) and 1123545 restore
    viewable and downloadable when output digest matches, disable re-run with the exact
    older-version reason, and never advertise unverifiable page images."""
    cases = [
        ("5f9a3b9_simple", "Legacy synthetic page two text"),
        ("5f9a3b9_middle_blank", "Legacy synthetic closing page"),
        ("1123545_mapped", "Legacy synthetic page two text"),
    ]
    installed = {}
    for name, needle in cases:
        installed[name] = (_install_legacy_fixture(name), needle)

    _codex_restart()
    fresh = fresh_server_jobs()
    jobs_by_id = {j["job_id"]: j for j in web.get("/api/jobs").json}

    for name, (folder, needle) in installed.items():
        jid = folder.name
        assert fresh[jid]["status"] == "done", (name, fresh[jid])
        assert jobs_by_id[jid]["status"] == "done", name
        assert jobs_by_id[jid]["has_source_preview"] is False, name

        # Download verifies digest and returns 200.
        dl = web.get(f"/api/download?job_id={jid}")
        assert dl.status_code == 200, name
        assert needle in dl.text, name

        # Review endpoint returns 200, advertises no page image, disables re-run with older-version reason.
        meta = web.get(f"/api/jobs/{jid}/pages")
        assert meta.status_code == 200, name
        assert meta.json["has_source_preview"] is False, name
        assert meta.json["rerun_available"] is False, name
        assert "made by an older version; convert again to enable re-run" in (
            meta.json["rerun_unavailable_reason"] or ""
        ).lower(), (name, meta.json)

        # Page preview works for both mapless 5f9a3b9 and mapped 1123545, with image refused (409).
        p1 = web.get(f"/api/jobs/{jid}/pages?page=1")
        assert p1.status_code == 200, name
        assert p1.json["has_source_preview"] is False, name
        assert p1.json["rerun_available"] is False, name
        assert web.get(f"/api/jobs/{jid}/page/1/image").status_code == 409, name

        # Re-run refuses with 409 and older-version reason.
        before = _codex_snapshot(folder)
        rr = _codex_post(web, folder, 1)
        assert rr.status_code == 409, name
        assert "made by an older version; convert again to enable re-run" in rr.json["error"].lower()
        assert _codex_snapshot(folder) == before

        # Delete is always allowed.
        assert web.delete(f"/api/jobs/{jid}").status_code == 200
        assert not folder.exists()


# ---- 10. PR #16 Round 2 regression tests (Parts A, B, C, D) ---------------------------


def test_shifted_map_into_title_and_deleted_map_blocked_by_record_sha256_and_separators(
    web, tmp_path, monkeypatch
):
    """Part A (Codex High #1): shifting span 1 onto a duplicated marker/body in the PDF title
    fails both record_sha256 and exact-separator verification; deleting page_map from a v2
    record fails record_sha256 and never falls back to marker parsing."""
    # 1. Duplicate page 1's marker and failure body in PDF metadata title.
    scan_ocr(monkeypatch, "title_dup.pdf", {1: None})
    pdf_path = record_pdf(tmp_path / "title_dup.pdf", 2, scans={1})
    with pymupdf.open(pdf_path) as doc:
        doc.set_metadata({
            "title": "Fake\n[[PAGE_START: 1]]\n\n[Page 1 extraction failed. Review the original.]\n\n"
        })
        raw_pdf = doc.tobytes()
    job_id = submit(web, "title_dup.pdf", raw_pdf).json["job_id"]
    assert settled(web, job_id)["status"] == "partial"
    stopped(job_id)
    folder = app.TEMP_DIR / job_id

    data = (folder / "output.md").read_bytes()
    marker1 = b"[[PAGE_START: 1]]"
    first_pos = data.index(marker1)
    second_pos = data.index(marker1, first_pos + 1)
    record = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    real_span_len = record["page_map"]["pages"][0]["end"] - record["page_map"]["pages"][0]["start"]
    assert second_pos > first_pos
    # Point span 1 at the title copy instead of the real page 1.
    shifted_start = first_pos + len(marker1)
    shifted_end = shifted_start + real_span_len
    record["page_map"]["pages"][0]["start"] = shifted_start
    record["page_map"]["pages"][0]["end"] = shifted_end
    record["page_map"]["pages"][0]["sha256"] = hashlib.sha256(data[shifted_start:shifted_end]).hexdigest()

    # Even without checksum, validate_page_map / verify_page_map_stream / splice_page_stream
    # must reject the shifted map because the exact "---\n\n" separator gap fails!
    assert validate_page_map(record["page_map"], expected_digest=record["artifacts"]["output.md"]) is None
    assert verify_page_map_stream(
        io.BytesIO(data), record["page_map"], expected_digest=record["artifacts"]["output.md"]
    ) is None
    assert splice_page_stream(
        io.BytesIO(data), io.BytesIO(), record["page_map"],
        expected_digest=record["artifacts"]["output.md"], page_num=1, new_body_text="Fixed",
    ) is None

    # Save shifted map (breaks record_sha256 too) and restart: never Done, rerun 409, page preview 409.
    (folder / "job.json").write_text(json.dumps(record), encoding="utf-8")
    _codex_restart()
    assert app._get_job(job_id)["status"] == "error"
    assert web.post(f"/api/jobs/{job_id}/page/1/rerun", json={}).status_code == 409
    assert web.get(f"/api/jobs/{job_id}/pages?page=1").status_code == 409
    whole = web.get(f"/api/jobs/{job_id}/pages")
    assert whole.status_code == 200
    assert whole.json["rerun_available"] is False
    assert whole.json["preview_warning"]

    # 2. Deleting only page_map from a v2 marker fixture breaks record_sha256 and never leaks page 1 tail.
    marker_folder = _codex_start(web, _codex_make_pdf(_CODEX_MARKERS))
    mrec = json.loads((marker_folder / "job.json").read_text(encoding="utf-8"))
    mrec.pop("page_map")
    (marker_folder / "job.json").write_text(json.dumps(mrec), encoding="utf-8")
    _codex_restart()
    assert app._get_job(marker_folder.name)["status"] == "error"
    assert web.get(f"/api/jobs/{marker_folder.name}/pages?page=2").status_code == 409
    assert _codex_post(web, marker_folder, 2).status_code == 409
    mwhole = web.get(f"/api/jobs/{marker_folder.name}/pages")
    assert mwhole.status_code == 200
    assert mwhole.json["page_map_damaged"] is True
    assert mwhole.json["preview_warning"]
    assert mwhole.json["rerun_available"] is False

    # 3. Direct unit check: exact separator bytes and trailing final boundary in assemble.py.
    buf = io.BytesIO()
    _, entries = write_assembled_markdown(buf, [(1, "Alpha"), (2, "Beta")])
    raw = buf.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    pm = build_page_map(digest, entries)
    # Replace "---\n\n" with "===\n\n" (same length, updated file digest) -> must fail!
    bad_sep = raw[: entries[0]["end"]] + b"===\n\n" + raw[entries[0]["end"] + 5 :]
    bad_sep_pm = build_page_map(hashlib.sha256(bad_sep).hexdigest(), entries)
    assert verify_page_map_stream(io.BytesIO(bad_sep), bad_sep_pm, expected_digest=bad_sep_pm["sha256"]) is None
    # Append trailing byte after final span (updated file digest) -> must fail!
    bad_tail = raw + b"X"
    bad_tail_pm = build_page_map(hashlib.sha256(bad_tail).hexdigest(), entries)
    assert verify_page_map_stream(io.BytesIO(bad_tail), bad_tail_pm, expected_digest=bad_tail_pm["sha256"]) is None


def test_record_sha256_written_on_publish_rerun_resume_rollback_recovery_and_cleared_on_failed_commit(
    web, tmp_path, monkeypatch
):
    """Part A: record_sha256 is written on every legitimate record write and never left stale
    after a failed initial commit."""
    # 1. Initial publish (PDF + text)
    folder = _codex_start(web, _codex_make_pdf([["Page one."], ["Page two."]]))
    rec = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    assert rec["record_version"] == app.RECORD_VERSION
    assert rec["record_sha256"] == app._compute_record_digest(rec)

    txt_id = submit(web, "plain.txt", b"Synthetic plain text.").json["job_id"]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and web.get(f"/api/convert/status/{txt_id}").json["status"] not in ("done", "error"):
        time.sleep(0.05)
    txt_rec = json.loads((app.TEMP_DIR / txt_id / "job.json").read_text(encoding="utf-8"))
    assert txt_rec["record_version"] == app.RECORD_VERSION
    assert txt_rec["record_sha256"] == app._compute_record_digest(txt_rec)

    # 2. Re-run writes a new valid record_sha256
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(1, "Re-run page one."))
    assert _codex_post(web, folder, 1).status_code == 200
    rec2 = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    assert rec2["record_sha256"] != rec["record_sha256"]
    assert rec2["record_sha256"] == app._compute_record_digest(rec2)

    # 3. Failed initial commit leaves no stale record_sha256 on error record; resume writes valid checksum.
    real_save = app._save_job
    fail_commit = {"active": True}

    def fail_on_done(st):
        if fail_commit["active"] and st.get("status") in ("done", "partial"):
            raise OSError("disk full on initial commit")
        return real_save(st)

    monkeypatch.setattr(doc2md, "convert", doc2md.convert)  # restore if needed
    # Use a fresh PDF with real convert
    import importlib
    import doc2md as _d2m
    monkeypatch.undo()
    monkeypatch.setenv("DOC2MD_PAGE_WORKERS", "1")
    monkeypatch.setattr(app, "_save_job", fail_on_done)
    j_fail = submit(web, "retry.pdf", _codex_make_pdf([["Retry p1."], ["Retry p2."]])).json["job_id"]
    st_err = settled(web, j_fail)
    stopped(j_fail)
    assert st_err["status"] == "error" and st_err["resumable"] is True
    err_rec = json.loads((app.TEMP_DIR / j_fail / "job.json").read_text(encoding="utf-8"))
    assert "record_sha256" not in err_rec

    fail_commit["active"] = False
    assert web.post(f"/api/jobs/{j_fail}/resume").status_code == 200
    assert settled(web, j_fail)["status"] == "done"
    stopped(j_fail)
    resumed_rec = json.loads((app.TEMP_DIR / j_fail / "job.json").read_text(encoding="utf-8"))
    assert resumed_rec["record_version"] == app.RECORD_VERSION
    assert resumed_rec["record_sha256"] == app._compute_record_digest(resumed_rec)


def test_malformed_job_json_does_not_block_startup_or_other_jobs(web):
    """Part B: malformed types (such as an array in a page status) never raise TypeError at
    import/restore and never block healthy jobs."""
    healthy = _codex_start(web, _codex_make_pdf([["Healthy page 1."], ["Healthy page 2."]]))

    # 1. Malformed page status (array where string expected), intact output.md
    bad_array = _codex_start(web, _codex_make_pdf([["Array status page 1."], ["Array status page 2."]]))
    rec = json.loads((bad_array / "job.json").read_text(encoding="utf-8"))
    rec["page_details"][0]["status"] = ["ok"]
    (bad_array / "job.json").write_text(json.dumps(rec), encoding="utf-8")

    # 2. Malformed top-level status (integer) and artifacts (list) -> no matching output digest
    bad_types = app.TEMP_DIR / ("e" * 32)
    bad_types.mkdir()
    (bad_types / "job.json").write_text(json.dumps({
        "status": 42, "filename": ["bad.md"], "artifacts": ["not-a-dict"], "page_details": "nope",
    }), encoding="utf-8")
    (bad_types / "output.md").write_text("untrusted body", encoding="utf-8")

    # Fresh interpreter import AND in-process restore must both succeed without crashing!
    fresh = fresh_server_jobs()
    assert fresh[healthy.name]["status"] == "done"
    assert fresh[bad_array.name]["status"] == "error"
    assert fresh[bad_types.name]["status"] == "error"

    _codex_restart()
    assert app._get_job(healthy.name)["status"] == "done"
    assert web.get(f"/api/download?job_id={healthy.name}").status_code == 200

    # bad_array: still listed, never Done, digest-verified whole doc viewable & downloadable (.partial.md),
    # re-run disabled (409), deletable.
    assert app._get_job(bad_array.name)["status"] == "error"
    assert web.get(f"/api/jobs/{bad_array.name}/pages?page=1").status_code == 409
    whole = web.get(f"/api/jobs/{bad_array.name}/pages")
    assert whole.status_code == 200
    assert whole.json["rerun_available"] is False and whole.json["preview_warning"]
    assert "Array status page 1." in whole.json["markdown"]
    dl = web.get(f"/api/download?job_id={bad_array.name}")
    assert dl.status_code == 200 and ".partial.md" in dl.headers["Content-Disposition"]
    assert _codex_post(web, bad_array, 1).status_code == 409
    assert web.delete(f"/api/jobs/{bad_array.name}").status_code == 200

    # bad_types: no valid output digest -> offers NOTHING for download, still deletable.
    assert web.get(f"/api/download?job_id={bad_types.name}").status_code == 404
    assert web.get(f"/api/download?review=1&job_id={bad_types.name}").status_code == 404
    assert web.get(f"/api/jobs/{bad_types.name}/pages").status_code == 409
    assert web.delete(f"/api/jobs/{bad_types.name}").status_code == 200


@pytest.mark.parametrize("bad_status", ["donE", "error"])
def test_status_typo_on_committed_job_preserves_matching_output_readonly(web, bad_status):
    """Part B: changing top-level status to 'donE' or 'error' on a committed job must NEVER
    delete output.md at startup; job becomes read-only with verified whole-doc review/download."""
    folder = _codex_start(web, _codex_make_pdf([["Preserved page one."], ["Preserved page two."]]))
    orig_md = (folder / "output.md").read_bytes()
    rec = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    rec["status"] = bad_status
    (folder / "job.json").write_text(json.dumps(rec), encoding="utf-8")

    _codex_restart()
    assert (folder / "output.md").is_file()
    assert (folder / "output.md").read_bytes() == orig_md
    state = app._get_job(folder.name)
    assert state["status"] == "error" and state.get("read_only") is True

    whole = web.get(f"/api/jobs/{folder.name}/pages")
    assert whole.status_code == 200
    assert whole.json["rerun_available"] is False and whole.json["preview_warning"]
    assert "Preserved page one." in whole.json["markdown"]

    dl = web.get(f"/api/download?job_id={folder.name}")
    assert dl.status_code == 200 and dl.data == orig_md
    assert dl.headers["Content-Disposition"].endswith(".partial.md")
    assert _codex_post(web, folder, 1).status_code == 409
    assert web.delete(f"/api/jobs/{folder.name}").status_code == 200


def test_blank_page_separator_not_counted_on_fresh_local_vision_job(web, tmp_path, monkeypatch):
    """Part C: middle blank-page separator '---' must not count as 3 chars, even on fresh
    local-vision / whole-document jobs without a page_map."""
    # Direct unit test of _count_page_chars
    md_file = tmp_path / "sep.md"
    md_file.write_text(
        "[[PAGE_START: 1]]\n\nAlpha\n\n---\n\nBeta\n\n---\n\n"
        "[[PAGE_START: 2]]\n\n---\n\n"
        "[[PAGE_START: 3]]\n\nGamma\n\n---",
        encoding="utf-8",
    )
    counts = app._count_page_chars(md_file)
    assert counts[1] == len("Alpha") + 3 + len("Beta")  # internal rule counted, inter-page sep excluded
    assert counts[2] == 0  # middle blank page has 0 chars!
    assert counts[3] == len("Gamma") + 3  # trailing rule at EOF counted

    # End-to-end local-vision job with middle blank page via _run_conversion
    pdf = tmp_path / "vision_blank.pdf"
    separator_pdf(pdf)
    web.post("/api/config", json={
        "active_provider": "local",
        "local_base_url": "http://127.0.0.1:11434/v1",
        "local_model": "vision-local",
        "local_vision": True,
        "local_acknowledged": True,
    })
    monkeypatch.setattr(app, "_models_for_provider", lambda _p, _c: {"vision-local": {"vision": True}})
    monkeypatch.setattr(app.ClientFactory, "get_client", lambda *_a, **_kw: SimpleNamespace(models={}))

    def fake_convert_file(input_path, output_path, **_kw):
        Path(output_path).write_text(
            "[[PAGE_START: 1]]\n\nVision page one text.\n\n---\n\n"
            "[[PAGE_START: 2]]\n\n---\n\n"
            "[[PAGE_START: 3]]\n\nVision page three text.",
            encoding="utf-8",
        )
        return ("", 0, {
            "page_count": 3, "failed_pages": [], "blank_pages": [2], "warnings": [],
            "cost": 0, "input_tokens": 0, "output_tokens": 40,
        })

    monkeypatch.setattr(app.converter, "convert_file", fake_convert_file)
    resp = submit(
        web, "vision_blank.pdf", pdf.read_bytes(),
        use_ai="true", use_ocr="true", provider="local",
        model="vision-local", vision_model="vision-local",
    )
    assert resp.status_code == 200, resp.text
    jid = resp.json["job_id"]
    st = settled(web, jid)
    assert st["status"] == "done", st
    assert st["page_details"][1]["status"] == "blank" and st["page_details"][1]["chars"] == 0

    _codex_restart()
    restored = app._get_job(jid)
    assert restored["status"] == "done"
    assert web.get(f"/api/download?job_id={jid}").status_code == 200
    assert web.get(f"/api/jobs/{jid}/pages").status_code == 200


def test_internal_double_dots_filename_upload_restore_and_rerun(web, monkeypatch):
    """Part D: Exhibit..A.pdf must upload, convert, restore, and re-run cleanly."""
    assert app._valid_input_basename("Exhibit..A.pdf") is True
    assert app._valid_input_basename("..leading.pdf") is False

    pdf_bytes = _codex_make_pdf([["Exhibit page one."], ["Exhibit page two."]])
    resp = submit(web, "Exhibit..A.pdf", pdf_bytes)
    assert resp.status_code == 200
    jid = resp.json["job_id"]
    st = settled(web, jid)
    stopped(jid)
    assert st["status"] == "done"
    assert st["input_name"] == "Exhibit..A.pdf"

    _codex_restart()
    assert app._get_job(jid)["status"] == "done"
    assert web.get(f"/api/download?job_id={jid}").status_code == 200

    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "Exhibit page two revised."))
    rr = web.post(f"/api/jobs/{jid}/page/2/rerun", json={})
    assert rr.status_code == 200
    assert b"Exhibit page two revised." in web.get(f"/api/download?job_id={jid}").data


def test_quoted_failure_notice_in_digital_page_publishes_reruns_and_restores(web, monkeypatch):
    """Part D: a digital page quoting '[Page 1 extraction failed. Review the original.]'
    followed by ordinary text must publish as Done, allow re-run, and restore as Done."""
    pdf_bytes = _codex_make_pdf([
        [
            "Witness quoted the earlier log line verbatim:",
            "[Page 1 extraction failed. Review the original.]",
            "Followed by ordinary digital text on page one.",
        ],
        ["Ordinary second page content."],
    ])
    folder = _codex_start(web, pdf_bytes)
    st = app._get_job(folder.name)
    assert st["status"] == "done"
    assert st["failed_pages"] == []
    assert st["failure_notice_pages"] == []

    # Re-run page 2 succeeds cleanly.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "Updated second page."))
    assert _codex_post(web, folder, 2).status_code == 200

    # Re-run page 1 with quoted notice text also succeeds cleanly (status is ok, not failed).
    monkeypatch.setattr(
        doc2md, "convert",
        lambda *_a, **_kw: _stub_result(
            1, "[Page 1 extraction failed. Review the original.]\nStill quoted ordinary text."
        ),
    )
    assert _codex_post(web, folder, 1).status_code == 200

    # Survives restart as Done.
    _codex_restart()
    assert app._get_job(folder.name)["status"] == "done"
    assert web.get(f"/api/download?job_id={folder.name}").status_code == 200


def test_missing_models_fallback_warning_rebuilds_from_remaining_pages(web, tmp_path, monkeypatch):
    """Part D: aggregate 'Docling models are not installed; page(s) N fell back...' warning
    tracks affected pages and rebuilds/clears in both warnings and cost_info['warnings'] after repair."""
    from doc2md import models
    from doc2md.engine.assemble import format_missing_models_warning

    # Force Docling models to appear missing during initial conversion of a 3-page PDF with scanned pages 2 & 3.
    monkeypatch.setenv("DOC2MD_MODELS_DIR", str(tmp_path / "no-models"))
    scan_ocr(monkeypatch, "fallback_multi.pdf", {2: "Tesseract fallback page two.", 3: "Tesseract fallback page three."})
    pdf = record_pdf(tmp_path / "fallback_multi.pdf", 3, scans={2, 3})
    job_id = submit(web, "fallback_multi.pdf", pdf.read_bytes()).json["job_id"]
    st = settled(web, job_id)
    stopped(job_id)
    assert st["status"] == "done"
    assert st["page_warnings"]["missing_model_pages"] == [2, 3]
    expected_23 = format_missing_models_warning([2, 3])
    assert expected_23 in st["warnings"]
    assert expected_23 in st["cost_info"]["warnings"]

    # Repair page 2 cleanly (no fallback): aggregate warning must rebuild to ONLY page 3!
    monkeypatch.setattr(
        doc2md, "convert",
        lambda *_a, **_kw: SimpleNamespace(
            pages=(PageReport(2, "ok", triage="scan_standard", engine="docling", fallback=False),),
            body=SimpleNamespace(iter_pages=lambda: iter([(2, "Docling repaired page two.")])),
            warnings=(),
            status="ok",
            release=lambda: None,
        ),
    )
    r2 = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={})
    assert r2.status_code == 200
    j2 = r2.json["job"]
    assert j2["page_warnings"]["missing_model_pages"] == [3]
    expected_3 = format_missing_models_warning([3])
    for wlist in (j2["warnings"], j2["cost_info"]["warnings"]):
        assert expected_3 in wlist, wlist
        assert not any("pages 2" in w or "page 2" in w for w in wlist), wlist

    # Repair page 3 cleanly (no fallback): aggregate warning must vanish completely!
    monkeypatch.setattr(
        doc2md, "convert",
        lambda *_a, **_kw: SimpleNamespace(
            pages=(PageReport(3, "ok", triage="scan_standard", engine="docling", fallback=False),),
            body=SimpleNamespace(iter_pages=lambda: iter([(3, "Docling repaired page three.")])),
            warnings=(),
            status="ok",
            release=lambda: None,
        ),
    )
    r3 = web.post(f"/api/jobs/{job_id}/page/3/rerun", json={})
    assert r3.status_code == 200
    j3 = r3.json["job"]
    assert j3["page_warnings"]["missing_model_pages"] == []
    for wlist in (j3["warnings"], j3["cost_info"]["warnings"]):
        assert not any("Docling models are not installed" in w for w in wlist), wlist


def test_interrupted_initial_publish_finishes_review_pdf_move(web, monkeypatch):
    """Part D: if startup finds a committed record whose input PDF was not yet renamed to
    .review-source.pdf, verify against source_sha256 and finish the move instead of deleting it."""
    folder = _codex_start(web, _codex_make_pdf([["Init publish p1."], ["Init publish p2."]]))
    jid = folder.name
    rec = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    review_pdf = folder / app.REVIEW_SOURCE_NAME
    input_pdf = folder / rec["input_name"]
    pdf_bytes = review_pdf.read_bytes()

    # Simulate crash after job.json committed and before _keep_review_source moved the file.
    os.replace(review_pdf, input_pdf)
    assert not review_pdf.exists() and input_pdf.is_file()

    _codex_restart()
    assert review_pdf.is_file() and review_pdf.read_bytes() == pdf_bytes
    assert not input_pdf.exists()
    assert app._get_job(jid)["status"] == "done"
    assert app._get_job(jid)["has_source_preview"] is True
    assert web.get(f"/api/jobs/{jid}/page/1/image").status_code == 200

    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(1, "Post-recovery rerun p1."))
    assert _codex_post(web, folder, 1).status_code == 200

    # If the leftover input does NOT match source_sha256, startup must delete it rather than adopt it.
    review_pdf.unlink()
    input_pdf.write_bytes(_codex_make_pdf([["Wrong PDF content."]]))
    _codex_restart()
    assert not review_pdf.exists()
    assert not input_pdf.exists()
    assert app._get_job(jid)["has_source_preview"] is False
    assert web.get(f"/api/jobs/{jid}/pages").json["has_source_preview"] is False


def test_save_job_tempdir_cleanup_failure_preserves_committed_repair(web, monkeypatch):
    """Round 3 High #2: temp-directory removal failure after job.json os.replace must treat
    the rename as committed, keep cleanup best-effort, and never discard recovery files
    unless live output.md matches the digest saved on disk."""
    folder = _codex_start(web, _codex_make_pdf([["Original page one."], ["Original page two."]]))
    jid = folder.name
    real_rmtree = app.shutil.rmtree
    cleanup_failures = []

    def fail_stage_rmtree(path, *args, **kwargs):
        p = Path(path)
        if p.parent == folder and p.name.startswith(".stage-"):
            cleanup_failures.append(p)
            raise OSError("temporary staging directory busy")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(2, "Committed repaired page two."))
    with monkeypatch.context() as mp:
        mp.setattr(app.shutil, "rmtree", fail_stage_rmtree)
        resp = _codex_post(web, folder, 2)
    assert resp.status_code == 200
    assert cleanup_failures, "expected staging rmtree fault to trigger"
    assert b"Committed repaired page two." in (folder / "output.md").read_bytes()
    dl = web.get(f"/api/download?job_id={jid}")
    assert dl.status_code == 200 and b"Committed repaired page two." in dl.data

    # Two clean restarts keep status done, clean leftover .stage-* dir, and serve repaired download.
    _codex_restart()
    _codex_restart()
    assert app._get_job(jid)["status"] == "done"
    dl2 = web.get(f"/api/download?job_id={jid}")
    assert dl2.status_code == 200 and b"Committed repaired page two." in dl2.data
    assert not list(folder.glob(".stage-*"))

    # Defense-in-depth: _cleanup_recovery_files_if_synced must never delete output.next.md or
    # output.prev.md when live output.md does not match the digest persisted in job.json.
    repaired_bytes = (folder / "output.md").read_bytes()
    stale_bytes = b"[[PAGE_START: 1]]\n\nStale old bytes\n"
    (folder / "output.md").write_bytes(stale_bytes)
    (folder / "output.next.md").write_bytes(repaired_bytes)
    (folder / "output.prev.md").write_bytes(stale_bytes)
    assert app._cleanup_recovery_files_if_synced(folder) is False
    assert (folder / "output.next.md").is_file()
    assert (folder / "output.prev.md").is_file()

    # Restart recovers from preserved output.next.md and restores download 200.
    _codex_restart()
    assert app._get_job(jid)["status"] == "done"
    assert (folder / "output.md").read_bytes() == repaired_bytes
    assert not (folder / "output.next.md").exists()
    assert not (folder / "output.prev.md").exists()


def test_mid_request_model_install_never_imports_docling_in_flask(web, tmp_path, monkeypatch):
    """Round 3 High #3: if Docling models become ready between planning and window execution,
    the frozen planning choice keeps fallback for that request so Docling is never imported
    or loaded in the Flask process without a Docling slot."""
    import sys
    from doc2md import models
    from doc2md.engine import docling_engine

    scan_ocr(monkeypatch, "review.pdf", {2: None})
    folder = _codex_start(web, record_pdf(tmp_path / "scan_mid.pdf", 2, scans={2}).read_bytes())
    assert app._get_job(folder.name)["failed_pages"] == [2]

    # Now re-run page 2 under 16 GB budget while faking models appearing mid-request.
    scan_ocr(monkeypatch, "review.pdf", {2: "Fallback OCR text for mid-request model race."})
    monkeypatch.setenv("DOC2MD_MEMORY_GB", "16")
    monkeypatch.delenv("DOC2MD_PAGE_WORKERS", raising=False)

    calls = {"ready": 0, "get_converter": 0}

    def models_appear_mid_request(*_a, **_kw):
        calls["ready"] += 1
        # Planning check sees False; later checks in window execution would see True.
        return calls["ready"] > 1

    def fail_in_process_converter(*_a, **_kw):
        calls["get_converter"] += 1
        raise AssertionError("Docling converter must never be constructed in-process without a Docling slot")

    monkeypatch.setattr(models, "models_ready", models_appear_mid_request)
    monkeypatch.setattr(docling_engine, "_docling_available", lambda: True)
    monkeypatch.setattr(docling_engine, "_get_converter", fail_in_process_converter)

    before_mods = set(sys.modules)
    resp = _codex_post(web, folder, 2)
    assert resp.status_code == 200
    assert calls["ready"] >= 1
    assert calls["get_converter"] == 0
    assert not docling_engine._CONVERTER_CACHE
    assert "docling.document_converter" not in (set(sys.modules) - before_mods)
    assert resp.json["page"]["engine"] == "pymupdf"
    assert resp.json["page"]["fallback"] is True
    assert any("Docling models are not installed" in w for w in resp.json["job"]["warnings"])


def test_post_publish_checkpoint_release_failure_keeps_job_done(web, monkeypatch):
    """Round 3 Medium #4: a checkpoint unlink failure during result.release() after publish
    must never rewrite a committed good job as error/read-only."""
    from doc2md.engine.assemble import PageSet

    release_errors = []

    def bad_release(self):
        release_errors.append(1)
        self.run.close()
        raise OSError("checkpoint unlink failed")

    with monkeypatch.context() as mp:
        mp.setattr(PageSet, "release", bad_release)
        jid = submit(web, "post_commit.pdf", _codex_make_pdf([["Committed p1."], ["Committed p2."]])).json["job_id"]
        st = settled(web, jid)
        stopped(jid)
    assert release_errors == [1]
    assert st["status"] == "done"
    assert st.get("record_sha256")
    assert (app.TEMP_DIR / jid / "pages").is_dir()

    # Restart cleans up leftover checkpoints and preserves full done + re-run capability.
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(1, "Post-restart rerun p1."))
    _codex_restart()
    assert app._get_job(jid)["status"] == "done"
    assert not (app.TEMP_DIR / jid / "pages").exists()
    assert web.get(f"/api/download?job_id={jid}").status_code == 200
    assert _codex_post(web, app.TEMP_DIR / jid, 1).status_code == 200


def test_recovery_rename_failure_keeps_private_pdf_for_next_restart(web, monkeypatch):
    """Round 3 Medium #5: a transient rename failure while finishing the review source PDF
    move must keep the matching private input PDF and retry on the next restart."""
    folder = _codex_start(web, _codex_make_pdf([["Keep PDF p1."], ["Keep PDF p2."]]))
    jid = folder.name
    rec = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    review_pdf = folder / app.REVIEW_SOURCE_NAME
    input_pdf = folder / rec["input_name"]
    pdf_bytes = review_pdf.read_bytes()

    os.replace(review_pdf, input_pdf)
    real_replace = app.fs.replace

    def fail_review_rename(src, dst, *args, **kwargs):
        if Path(src) == input_pdf and Path(dst) == review_pdf:
            raise OSError("transient rename error")
        return real_replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(app.fs, "replace", fail_review_rename)
        _codex_restart()

    # Private PDF must STILL exist (not deleted on rename failure!).
    assert input_pdf.is_file() and input_pdf.read_bytes() == pdf_bytes
    assert not review_pdf.exists()

    # Next clean restart retries the rename and restores preview & re-run.
    _codex_restart()
    assert review_pdf.is_file() and review_pdf.read_bytes() == pdf_bytes
    assert not input_pdf.exists()
    assert app._get_job(jid)["has_source_preview"] is True
    monkeypatch.setattr(doc2md, "convert", lambda *_a, **_kw: _stub_result(1, "Retried PDF rerun p1."))
    assert _codex_post(web, folder, 1).status_code == 200


def test_stage_sweep_error_and_nan_record_do_not_block_other_jobs(web, monkeypatch):
    """Round 3 Medium #6: a stubborn .stage-* file or non-finite NaN/Infinity in one record
    must never abort startup or make /api/jobs invalid JSON."""
    healthy = _codex_start(web, _codex_make_pdf([["Healthy p1."], ["Healthy p2."]]))
    stubborn = _codex_start(web, _codex_make_pdf([["Stubborn p1."], ["Stubborn p2."]]))
    nan_job = _codex_start(web, _codex_make_pdf([["NaN p1."], ["NaN p2."]]))

    # 1. Leftover .stage-* file whose unlink raises PermissionError.
    stuck_stage = stubborn / ".stage-locked"
    stuck_stage.write_text("leftover", encoding="utf-8")
    real_unlink = Path.unlink

    def deny_stuck_unlink(self, *args, **kwargs):
        if self == stuck_stage:
            raise PermissionError("cannot unlink stuck stage file")
        return real_unlink(self, *args, **kwargs)

    # 2. Inject literal NaN into nan_job's job.json elapsed_s.
    raw_json = (nan_job / "job.json").read_text(encoding="utf-8")
    rec_nan = json.loads(raw_json)
    rec_nan["elapsed_s"] = 1.25
    nan_text = json.dumps(rec_nan).replace("1.25", "NaN", 1)
    (nan_job / "job.json").write_text(nan_text, encoding="utf-8")

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", deny_stuck_unlink)
        _codex_restart()

    # Startup succeeded and healthy/stubborn jobs remain accessible!
    assert app._get_job(healthy.name)["status"] == "done"
    assert app._get_job(stubborn.name)["status"] == "done"
    assert app._get_job(nan_job.name)["status"] == "error"

    def strict_parse(raw_bytes):
        return json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"Invalid JSON constant {c}")),
        )

    jobs_resp = web.get("/api/jobs")
    assert jobs_resp.status_code == 200
    parsed_jobs = strict_parse(jobs_resp.data)
    ids = {j["job_id"] for j in parsed_jobs}
    assert {healthy.name, stubborn.name, nan_job.name} <= ids

    # Also verify in-memory non-finite floats are sanitized before /api/jobs and status endpoints.
    with app._JOBS_LOCK:
        app._JOBS[nan_job.name]["elapsed_s"] = float("nan")
        app._JOBS[nan_job.name]["updated_at"] = float("inf")
    jobs_resp2 = web.get("/api/jobs")
    assert jobs_resp2.status_code == 200
    parsed_jobs2 = strict_parse(jobs_resp2.data)
    nan_entry = next(j for j in parsed_jobs2 if j["job_id"] == nan_job.name)
    assert nan_entry["elapsed_s"] is None
    assert nan_entry["updated_at"] is None

    st_resp = web.get(f"/api/convert/status/{nan_job.name}")
    assert st_resp.status_code == 200
    parsed_st = strict_parse(st_resp.data)
    assert parsed_st["elapsed_s"] is None


def test_mapless_legacy_ambiguous_markers_fall_back_to_warned_whole_doc(web):
    """Round 3 Medium #7: mapless legacy job whose markers do not match the expected
    selected page sequence (e.g., page 1 quotes [[PAGE_START: 2]]) must refuse page-by-page
    preview (409) and fall back to warned whole-document review instead of mixing pages."""
    # 1. Ambiguous mapless legacy job: page 1 quotes [[PAGE_START: 2]] on its own line.
    ambig_id = "c" * 32
    ambig_dir = app.TEMP_DIR / ambig_id
    ambig_dir.mkdir(mode=0o700)
    ambig_md = (
        "[[PAGE_START: 1]]\n\nPage one intro.\n[[PAGE_START: 2]]\nPage one tail.\n\n---\n\n"
        "[[PAGE_START: 2]]\n\nReal page two body."
    ).encode("utf-8")
    (ambig_dir / "output.md").write_bytes(ambig_md)
    ambig_digest = hashlib.sha256(ambig_md).hexdigest()
    (ambig_dir / "job.json").write_text(json.dumps({
        "status": "done",
        "filename": "quoted_legacy.md",
        "input_name": "quoted_legacy.pdf",
        "download_name": "quoted_legacy.md",
        "updated_at": time.time(),
        "artifacts": {"output.md": ambig_digest},
        "failed_pages": [],
        "accounting": "2 pages: ok 2, blank 0, failed 0, skipped 0",
        "page_details": [
            {"number": 1, "status": "ok", "chars": 40, "low_text": False, "needs_review": False, "reasons": []},
            {"number": 2, "status": "ok", "chars": 20, "low_text": False, "needs_review": False, "reasons": []},
        ],
    }), encoding="utf-8")

    # 2. Unambiguous mapless legacy job (exact sequence [2, 3] for a 2-3 range).
    clean_id = "d" * 32
    clean_dir = app.TEMP_DIR / clean_id
    clean_dir.mkdir(mode=0o700)
    clean_md = "[[PAGE_START: 2]]\n\nLegacy page two.\n\n---\n\n[[PAGE_START: 3]]\n\nLegacy page three.".encode("utf-8")
    (clean_dir / "output.md").write_bytes(clean_md)
    clean_digest = hashlib.sha256(clean_md).hexdigest()
    (clean_dir / "job.json").write_text(json.dumps({
        "status": "done",
        "filename": "range_legacy.md",
        "input_name": "range_legacy.pdf",
        "download_name": "range_legacy.md",
        "updated_at": time.time(),
        "artifacts": {"output.md": clean_digest},
        "failed_pages": [],
        "page_range": [2, 3],
        "accounting": "3 pages: ok 2, blank 0, failed 0, skipped 1",
        "page_details": [
            {"number": 1, "status": "skipped", "chars": 0, "low_text": False, "needs_review": False, "reasons": []},
            {"number": 2, "status": "ok", "chars": 16, "low_text": False, "needs_review": False, "reasons": []},
            {"number": 3, "status": "ok", "chars": 18, "low_text": False, "needs_review": False, "reasons": []},
        ],
    }), encoding="utf-8")

    _codex_restart()

    # Ambiguous legacy job: status stays done, download is byte-identical, page=2 is refused (409),
    # and unpaginated review returns 200 with warning and full verified document.
    assert app._get_job(ambig_id)["status"] == "done"
    dl = web.get(f"/api/download?job_id={ambig_id}")
    assert dl.status_code == 200 and dl.data == ambig_md
    p2 = web.get(f"/api/jobs/{ambig_id}/pages?page=2")
    assert p2.status_code == 409
    whole = web.get(f"/api/jobs/{ambig_id}/pages")
    assert whole.status_code == 200
    assert whole.json["page_map_damaged"] is True
    assert whole.json["read_only"] is True
    assert whole.json["rerun_available"] is False
    assert "ambiguous" in whole.json["preview_warning"].lower()
    assert "Page one tail." in whole.json["markdown"] and "Real page two body." in whole.json["markdown"]

    # Clean mapless legacy job: page-by-page preview continues working normally.
    assert app._get_job(clean_id)["status"] == "done"
    cp2 = web.get(f"/api/jobs/{clean_id}/pages?page=2")
    assert cp2.status_code == 200 and "Legacy page two." in cp2.json["markdown"]
    assert "Legacy page three." not in cp2.json["markdown"]


# ---- Phase 3c + Phase 4b (S3): options, PageReport preservation, trust_summary, margins, Bates ----


def _build_two_page_pleading_pdf(path: Path) -> Path:
    """Synthetic 2-page pleading PDF with full 1-28 left-margin line numbers on both pages."""
    doc = pymupdf.open()
    for pno in (1, 2):
        page = doc.new_page(width=612, height=792)
        for line_num in range(1, 29):
            y = 70 + (line_num - 1) * 24
            page.insert_text((30, y), str(line_num), fontsize=10)
        page.insert_text((110, 94), f"SYNTHETIC PLEADING PAGE {pno}", fontsize=11)
        page.insert_text((110, 142), "Plaintiff took 28 tablets on 01/19/2026.", fontsize=11)
        page.insert_text((110, 190), f"Distinct body paragraph for page {pno}.", fontsize=11)
    doc.save(str(path))
    doc.close()
    return path


def _build_stamped_production_pdf(path: Path, labels: list[str], *, extra_header: str = "") -> Path:
    """Synthetic multi-page PDF with Bates stamps in the bottom margin."""
    doc = pymupdf.open()
    for idx, label in enumerate(labels, 1):
        page = doc.new_page(width=612, height=792)
        if extra_header:
            page.insert_text((72, 32), extra_header, fontsize=10)
        page.insert_text((72, 180), f"Synthetic medical record body for page {idx}.", fontsize=11)
        page.insert_text((72, 220), f"Assessment note {idx} with stable findings.", fontsize=11)
        if label:
            page.insert_text((420, 760), label, fontsize=10)
    doc.save(str(path))
    doc.close()
    return path


def test_s3_rerun_preserves_keep_pleading_numbers_and_bates_prefix(web, tmp_path, monkeypatch):
    """S3.1: Re-run passes stored keep_pleading_numbers, strip_repeated_headers_footers,
    and bates_prefix; a job converted with keep_pleading_numbers=True keeps margin
    line numbers on the re-run page."""
    pdf = _build_two_page_pleading_pdf(tmp_path / "pleading_two.pdf")
    resp = submit(
        web,
        pdf.name,
        pdf.read_bytes(),
        keep_pleading_numbers="true",
        bates_prefix="CUSTOM",
    )
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    state = settled(web, job_id)
    assert state["status"] == "done"
    assert state["pages"]["keep_pleading_numbers"] is True
    assert state["pages"]["bates_prefix"] == "CUSTOM"
    assert state["trust_summary"]["pleading_numbers_removed"] == 0

    raw_before = (app.TEMP_DIR / job_id / "output.md").read_bytes()
    spans_before = _extract_spans(job_id, raw_before)
    assert re.search(r"(?m)^1 *$", spans_before[1].decode("utf-8"))
    assert re.search(r"(?m)^28 *$", spans_before[1].decode("utf-8"))

    seen_options = []
    real_convert = doc2md.convert

    def spy_convert(path, options=None, **kwargs):
        seen_options.append(options)
        return real_convert(path, options, **kwargs)

    monkeypatch.setattr(doc2md, "convert", spy_convert)
    rerun = web.post(f"/api/jobs/{job_id}/page/1/rerun", json={"force_ocr": False})
    assert rerun.status_code == 200
    assert len(seen_options) == 1
    assert seen_options[0].keep_pleading_numbers is True
    assert seen_options[0].strip_repeated_headers_footers is False
    assert seen_options[0].bates_prefix == "CUSTOM"
    assert seen_options[0].page_range == (1, 1)

    p1_md = rerun.json["markdown"]
    assert re.search(r"(?m)^1 *$", p1_md)
    assert re.search(r"(?m)^28 *$", p1_md)
    assert rerun.json["page"]["pleading_numbers_removed"] == 0
    assert rerun.json["job"]["trust_summary"]["pleading_numbers_removed"] == 0

    raw_after = (app.TEMP_DIR / job_id / "output.md").read_bytes()
    spans_after = _extract_spans(job_id, raw_after)
    assert spans_after[2] == spans_before[2]


def test_s3_rerun_strip_repeated_headers_footers_keeps_margins_and_bates(web, tmp_path):
    """S3.4 (conservative): Re-run on a job with strip_repeated_headers_footers=True keeps
    all of the re-run page's text/margins (never stripping lines on a single-page re-run),
    preserves Bates and protected lines, shows a visible review note, reflects full text
    in lost-text counts, and leaves other pages untouched."""
    from doc2md.lab import synthetic

    pdf = tmp_path / "running_bates.pdf"
    synthetic.build_running_pdf(pdf)
    resp = submit(
        web,
        pdf.name,
        pdf.read_bytes(),
        strip_repeated_headers_footers="true",
    )
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    state = settled(web, job_id)
    assert state["status"] == "done"
    assert state["trust_summary"]["running_lines_removed"] == 3
    assert state["trust_summary"]["first_bates"] == "LMDS-000123"
    assert state["trust_summary"]["last_bates"] == "LMDS-000126"
    assert state["trust_summary"]["pages_with_bates"] == 4
    assert "Synthetic clinic record" in (state.get("repeated_margins") or {})
    assert state["repeated_margins"]["Synthetic clinic record"] == [2, 3, 4]

    raw_before = (app.TEMP_DIR / job_id / "output.md").read_bytes()
    spans_before = _extract_spans(job_id, raw_before)
    assert "Synthetic clinic record" not in spans_before[2].decode("utf-8")
    assert "LMDS-000124" in spans_before[2].decode("utf-8")

    # 1. Re-run page 2: keeps all text (including margins and Bates), adds visible note,
    #    reports 0 running_lines_removed on page 2, and leaves pages 1, 3, 4 byte-identical.
    rerun2 = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": False})
    assert rerun2.status_code == 200
    assert "Synthetic clinic record" in rerun2.json["markdown"]
    assert "Confidential copy" in rerun2.json["markdown"]
    assert "LMDS-000124" in rerun2.json["markdown"]
    assert rerun2.json["page"]["bates"] == ["LMDS-000124"]
    assert rerun2.json["page"]["running_lines_removed"] == 0
    assert rerun2.json["page"]["lost_chars"] == 0
    assert rerun2.json["page"]["needs_review"] is True
    assert "Re-run page kept its repeated header/footer lines." in rerun2.json["page"]["reasons"]
    ts2 = rerun2.json["job"]["trust_summary"]
    assert ts2["running_lines_removed"] == 2  # pages 3 and 4 still have 1 each
    assert ts2["first_bates"] == "LMDS-000123"
    assert ts2["last_bates"] == "LMDS-000126"
    assert ts2["pages_with_bates"] == 4

    raw_after2 = (app.TEMP_DIR / job_id / "output.md").read_bytes()
    spans_after2 = _extract_spans(job_id, raw_after2)
    assert spans_after2[1] == spans_before[1]
    assert spans_after2[3] == spans_before[3]
    assert spans_after2[4] == spans_before[4]

    # 2. Re-run page 1: also keeps all text and Bates stamp with the visible note.
    rerun1 = web.post(f"/api/jobs/{job_id}/page/1/rerun", json={"force_ocr": False})
    assert rerun1.status_code == 200
    assert "Synthetic clinic record" in rerun1.json["markdown"]
    assert "LMDS-000123" in rerun1.json["markdown"]
    assert rerun1.json["page"]["bates"] == ["LMDS-000123"]
    assert rerun1.json["page"]["running_lines_removed"] == 0
    assert "Re-run page kept its repeated header/footer lines." in rerun1.json["page"]["reasons"]


def test_s3_rerun_stamped_production_bates_rules(web, tmp_path, monkeypatch):
    """S3.5: Re-run on a stamped production keeps other pages' Bates/flags/ranges unchanged,
    keeps a matching label on the re-run page, drops & flags a changed or unreadable label
    (never relabelling), and re-validates a newly recovered candidate against the stored series."""
    labels = ["LMDS-000101", "LMDS-000102", "LMDS-000103", "LMDS-000104"]
    pdf = _build_stamped_production_pdf(tmp_path / "stamped.pdf", labels)
    resp = submit(web, pdf.name, pdf.read_bytes())
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    state = settled(web, job_id)
    assert state["status"] == "done"
    assert [d["bates"] for d in state["page_details"]] == [[lbl] for lbl in labels]
    orig_summary = dict(state["trust_summary"])
    assert orig_summary["first_bates"] == "LMDS-000101"
    assert orig_summary["last_bates"] == "LMDS-000104"
    assert orig_summary["pages_with_bates"] == 4
    assert orig_summary["bates_total_pages"] == 4
    assert orig_summary["bates_range_incomplete"] is False
    orig_other_details = {d["number"]: dict(d) for d in state["page_details"] if d["number"] != 2}

    # (a) Clean re-run of page 2: keeps matching label; other pages & trust_summary unchanged.
    ok_resp = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": False})
    assert ok_resp.status_code == 200
    assert ok_resp.json["page"]["bates"] == ["LMDS-000102"]
    assert ok_resp.json["page"]["needs_review"] is False
    assert ok_resp.json["job"]["trust_summary"] == orig_summary
    for n, expected in orig_other_details.items():
        actual = next(d for d in ok_resp.json["job"]["page_details"] if d["number"] == n)
        assert actual["bates"] == expected["bates"]
        assert actual["reasons"] == expected["reasons"]
        assert actual["needs_review"] == expected["needs_review"]

    # (b) Re-run of page 2 emits a CHANGED label (LMDS-000182): must be dropped and flagged, never relabelled.
    def _stub_changed(*_a, **_kw):
        class _Body:
            stamp_candidates = {2: [("LMDS-000182", "bottom", 0.7, False)]}

            def iter_pages(self):
                yield (2, "Synthetic medical record body for page 2.\n\nLMDS-000182")

        return SimpleNamespace(
            pages=(PageReport(2, "ok", triage="digital_clean", engine="pymupdf", bates=["LMDS-000182"]),),
            body=_Body(),
            warnings=(),
            status="ok",
            release=lambda: None,
        )

    with monkeypatch.context() as mp:
        mp.setattr(doc2md, "convert", _stub_changed)
        changed = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": False})
    assert changed.status_code == 200
    assert changed.json["page"]["bates"] == []
    assert changed.json["page"]["needs_review"] is True
    assert "unconfirmed_bates" in changed.json["page"]["reason_codes"]
    assert any("LMDS-000102" in r for r in changed.json["page"]["reasons"])
    # Other pages unchanged; coverage drops to 3 of 4.
    assert [d["bates"] for d in changed.json["job"]["page_details"]] == [
        ["LMDS-000101"], [], ["LMDS-000103"], ["LMDS-000104"],
    ]
    ts_changed = changed.json["job"]["trust_summary"]
    assert ts_changed["pages_with_bates"] == 3
    assert ts_changed["bates_total_pages"] == 4
    assert ts_changed["first_bates"] == "LMDS-000101"
    assert ts_changed["last_bates"] == "LMDS-000104"
    assert ts_changed["bates_range_incomplete"] is False
    assert ts_changed["bates_ranges"] == [
        {"prefix": "LMDS", "first_bates": "LMDS-000101", "last_bates": "LMDS-000104", "pages_with_bates": 3}
    ]
    assert changed.json["job"]["needs_review_count"] == 1

    # (c) Re-run of endpoint page 1 with unreadable/missing stamp: dropped, flagged, range marked incomplete.
    def _stub_unreadable(*_a, **_kw):
        class _Body:
            stamp_candidates = {}

            def iter_pages(self):
                yield (1, "Synthetic medical record body for page 1.\n\nLMDS-00010X")

        return SimpleNamespace(
            pages=(PageReport(
                1, "ok", triage="scan_standard", engine="docling",
                bates=[], needs_review=True,
                reasons=["Possible Bates stamp has unreadable digits. Check the original."],
                reason_codes=["unconfirmed_bates"],
            ),),
            body=_Body(),
            warnings=(),
            status="ok",
            release=lambda: None,
        )

    with monkeypatch.context() as mp:
        mp.setattr(doc2md, "convert", _stub_unreadable)
        missing = web.post(f"/api/jobs/{job_id}/page/1/rerun", json={"force_ocr": True})
    assert missing.status_code == 200
    assert missing.json["page"]["bates"] == []
    assert missing.json["page"]["needs_review"] is True
    assert "unconfirmed_bates" in missing.json["page"]["reason_codes"]
    ts_missing = missing.json["job"]["trust_summary"]
    assert ts_missing["pages_with_bates"] == 2
    assert ts_missing["first_bates"] == "LMDS-000103"
    assert ts_missing["last_bates"] == "LMDS-000104"
    assert ts_missing["bates_range_incomplete"] is True
    assert missing.json["job"]["needs_review_count"] == 2

    # (d) Re-run page 2 (currently unlabeled) with real PDF: LMDS-000102 re-validates against {3: 103, 4: 104}.
    recovered = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": False})
    assert recovered.status_code == 200
    assert recovered.json["page"]["bates"] == ["LMDS-000102"]
    assert recovered.json["page"]["needs_review"] is False
    assert "unconfirmed_bates" not in recovered.json["page"]["reason_codes"]
    ts_rec = recovered.json["job"]["trust_summary"]
    assert ts_rec["pages_with_bates"] == 3
    assert ts_rec["first_bates"] == "LMDS-000102"
    assert ts_rec["last_bates"] == "LMDS-000104"
    assert ts_rec["bates_range_incomplete"] is True
    assert recovered.json["job"]["needs_review_count"] == 1

    # (e) Unstamped multi-page document: a lone unvalidated candidate on re-run is dropped and flagged.
    unstamped = _build_stamped_production_pdf(tmp_path / "unstamped.pdf", ["", "", ""])
    uresp = submit(web, unstamped.name, unstamped.read_bytes())
    assert uresp.status_code == 200
    uid = uresp.json["job_id"]
    ustate = settled(web, uid)
    assert ustate["trust_summary"]["pages_with_bates"] == 0

    def _stub_lone_stamp(*_a, **_kw):
        class _Body:
            stamp_candidates = {2: [("XYZ-000555", "bottom", 0.7, False)]}

            def iter_pages(self):
                yield (2, "Synthetic medical record body for page 2.\n\nXYZ-000555")

        return SimpleNamespace(
            pages=(PageReport(2, "ok", triage="digital_clean", engine="pymupdf", bates=["XYZ-000555"]),),
            body=_Body(),
            warnings=(),
            status="ok",
            release=lambda: None,
        )

    with monkeypatch.context() as mp:
        mp.setattr(doc2md, "convert", _stub_lone_stamp)
        lone = web.post(f"/api/jobs/{uid}/page/2/rerun", json={"force_ocr": False})
    assert lone.status_code == 200
    assert lone.json["page"]["bates"] == []
    assert lone.json["page"]["needs_review"] is True
    assert "unconfirmed_bates" in lone.json["page"]["reason_codes"]
    assert lone.json["job"]["trust_summary"]["pages_with_bates"] == 0


def test_s3_rerun_legacy_job_without_pr17_fields_preserves_other_pages(web, tmp_path):
    """S3.2: A v2 job.json created before PR #17 (lacking trust_summary and PR #17
    PageReport fields) still loads, validates, and re-runs cleanly while keeping other
    pages' details intact."""
    pdf = _pdf_with_lines(
        tmp_path / "legacy_v2.pdf",
        [["Page one synthetic record text."], ["Page two synthetic record text."]],
    )
    resp = submit(web, pdf.name, pdf.read_bytes())
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    settled(web, job_id)

    job_dir = app.TEMP_DIR / job_id
    rec = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    rec.pop("trust_summary", None)
    pr17_detail_keys = {
        "source_chars", "lost_chars", "lost_ratio", "lost_digits",
        "pleading_numbers_removed", "running_lines_removed",
        "bates", "reason_codes",
    }
    for detail in rec["page_details"]:
        for key in pr17_detail_keys:
            detail.pop(key, None)
    # Mark page 2 with fallback + review reason as an older PR #16 record would.
    rec["page_details"][1]["fallback"] = True
    rec["page_details"][1]["needs_review"] = True
    rec["page_details"][1]["reasons"] = ["Used fallback OCR"]
    rec["needs_review_count"] = 1
    rec["record_sha256"] = app._compute_record_digest(rec)
    (job_dir / "job.json").write_text(json.dumps(rec), encoding="utf-8")

    _codex_restart()
    restored = app._get_job(job_id)
    assert restored["status"] == "done"
    assert "trust_summary" not in restored

    rerun = web.post(f"/api/jobs/{job_id}/page/1/rerun", json={"force_ocr": False})
    assert rerun.status_code == 200
    p2 = rerun.json["job"]["page_details"][1]
    assert p2["status"] == "ok"
    assert p2["fallback"] is True
    assert p2["needs_review"] is True
    assert p2["reasons"] == ["Used fallback OCR"]
    assert rerun.json["job"]["needs_review_count"] == 1
    assert isinstance(rerun.json["job"]["trust_summary"], dict)
    assert rerun.json["job"]["trust_summary"]["source_chars"] > 0


def test_s3_rerun_updates_trust_summary_and_needs_review_count_when_fixing_flagged_page(
    web, tmp_path
):
    """S3.2, S3.3, S3.6: Fixing a flagged page via re-run replaces its lost-text audit
    with the re-run's own audit, keeps other pages' lost-text details intact, and
    recomputes trust_summary and needs_review_count."""
    pdf = _pdf_with_lines(
        tmp_path / "three_flagged.pdf",
        [
            ["Page one synthetic medical summary with intact details."],
            ["Page two synthetic dosage Metoprolol 25 mg PO BID daily."],
            ["Page three synthetic discharge note with lab values."],
        ],
    )
    resp = submit(web, pdf.name, pdf.read_bytes())
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    settled(web, job_id)

    # Simulate a job where pages 2 and 3 both had lost-text flags from the initial run.
    job_dir = app.TEMP_DIR / job_id
    rec = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    rec["page_details"][1].update(
        source_chars=100,
        lost_chars=40,
        lost_ratio=0.40,
        lost_digits=2,
        needs_review=True,
        reasons=[
            "About 40% of this page's text did not make it into the Markdown",
            "Digits missing from the Markdown. Check numbers against the original.",
        ],
    )
    rec["page_details"][2].update(
        source_chars=200,
        lost_chars=20,
        lost_ratio=0.10,
        lost_digits=1,
        needs_review=True,
        reasons=["About 10% of this page's text did not make it into the Markdown"],
    )
    rec["needs_review_count"] = 2
    rec["trust_summary"].update(
        source_chars=rec["page_details"][0]["source_chars"] + 300,
        lost_chars=60,
        lost_digits=3,
        pages_with_loss=2,
    )
    rec["record_sha256"] = app._compute_record_digest(rec)
    (job_dir / "job.json").write_text(json.dumps(rec), encoding="utf-8")
    _codex_restart()
    assert app._get_job(job_id)["needs_review_count"] == 2

    # Re-run page 2 cleanly: page 2's audit comes from the re-run (0 lost chars/digits),
    # page 3 keeps its lost_chars=20 & review reason, and trust_summary / needs_review_count update.
    rerun = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": False})
    assert rerun.status_code == 200
    job = rerun.json["job"]
    p2, p3 = job["page_details"][1], job["page_details"][2]
    assert p2["lost_chars"] == 0
    assert p2["lost_digits"] == 0
    assert p2["needs_review"] is False
    assert p2["reasons"] == []
    assert p3["lost_chars"] == 20
    assert p3["lost_digits"] == 1
    assert p3["needs_review"] is True
    assert p3["reasons"] == ["About 10% of this page's text did not make it into the Markdown"]
    assert job["needs_review_count"] == 1
    assert job["trust_summary"]["lost_chars"] == 20
    assert job["trust_summary"]["lost_digits"] == 1
    assert job["trust_summary"]["pages_with_loss"] == 1


def test_s3_rerun_multi_prefix_bates_ranges_stay_consistent(web, tmp_path, monkeypatch):
    """S3.5: Per-prefix bates_ranges and coverage stay consistent after re-run on a
    combined multi-prefix production."""
    labels = ["PLF-000001", "PLF-000002", "DEF-000010", "DEF-000011"]
    pdf = _build_stamped_production_pdf(tmp_path / "combined_prod.pdf", labels)
    resp = submit(web, pdf.name, pdf.read_bytes())
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    state = settled(web, job_id)
    assert state["status"] == "done"
    assert state["trust_summary"]["bates_ranges"] == [
        {"prefix": "PLF", "first_bates": "PLF-000001", "last_bates": "PLF-000002", "pages_with_bates": 2},
        {"prefix": "DEF", "first_bates": "DEF-000010", "last_bates": "DEF-000011", "pages_with_bates": 2},
    ]

    # Clean re-run of page 3 (DEF-000010): both ranges stay identical.
    clean = web.post(f"/api/jobs/{job_id}/page/3/rerun", json={"force_ocr": False})
    assert clean.status_code == 200
    assert clean.json["job"]["trust_summary"]["bates_ranges"] == state["trust_summary"]["bates_ranges"]

    # Re-run of page 4 drops DEF-000011: PLF range untouched, DEF range narrows to 1 page, incomplete=True.
    def _stub_drop_last(*_a, **_kw):
        class _Body:
            stamp_candidates = {}

            def iter_pages(self):
                yield (4, "Synthetic medical record body for page 4 without stamp.")

        return SimpleNamespace(
            pages=(PageReport(4, "ok", triage="digital_clean", engine="pymupdf"),),
            body=_Body(),
            warnings=(),
            status="ok",
            release=lambda: None,
        )

    with monkeypatch.context() as mp:
        mp.setattr(doc2md, "convert", _stub_drop_last)
        dropped = web.post(f"/api/jobs/{job_id}/page/4/rerun", json={"force_ocr": False})
    assert dropped.status_code == 200
    ts = dropped.json["job"]["trust_summary"]
    assert ts["bates_ranges"] == [
        {"prefix": "PLF", "first_bates": "PLF-000001", "last_bates": "PLF-000002", "pages_with_bates": 2},
        {"prefix": "DEF", "first_bates": "DEF-000010", "last_bates": "DEF-000010", "pages_with_bates": 1},
    ]
    assert ts["pages_with_bates"] == 3
    assert ts["bates_total_pages"] == 4
    assert ts["bates_range_incomplete"] is True
    assert dropped.json["page"]["bates"] == []
    assert "unconfirmed_bates" in dropped.json["page"]["reason_codes"]


# ---- Codex review 5 regression tests (confirm-only Bates, persistent unresolved state, no re-run strip) ----


def test_codex_r5_finding1_constant_header_never_promoted_on_rerun(web, tmp_path):
    """Codex review 5 finding 1: a repeated document identifier (DEF-000999) in the header
    must never become a confirmed Bates label on an unreadable or unstamped last page,
    nor in a second PL production after four DEF pages."""
    # Case 1a: constant header DEF-000999 + unreadable DEF-00010X on page 4, with bates_prefix=DEF.
    pdf = tmp_path / "const_header_unreadable.pdf"
    doc = pymupdf.open()
    for idx, footer in enumerate(["DEF-000101", "DEF-000102", "DEF-000103", "DEF-00010X"], 1):
        page = doc.new_page(width=612, height=792)
        page.insert_text((60, 36), "DEF-000999", fontsize=10)
        page.insert_text((72, 220), f"Synthetic clinical progress note page {idx}.", fontsize=11)
        page.insert_text((430, 766), footer, fontsize=10)
    doc.save(str(pdf))
    doc.close()

    resp = submit(web, pdf.name, pdf.read_bytes(), bates_prefix="DEF")
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    state = settled(web, job_id)
    assert state["trust_summary"]["pages_with_bates"] == 3
    assert state["trust_summary"]["last_bates"] == "DEF-000103"
    assert state["page_details"][3]["bates"] == []
    assert "unconfirmed_bates" in state["page_details"][3]["reason_codes"]

    rerun = web.post(f"/api/jobs/{job_id}/page/4/rerun", json={"force_ocr": False})
    assert rerun.status_code == 200
    p4 = rerun.json["page"]
    assert p4["bates"] == []
    assert p4["needs_review"] is True
    assert "unconfirmed_bates" in p4["reason_codes"]
    ts = rerun.json["job"]["trust_summary"]
    assert ts["pages_with_bates"] == 3
    assert ts["first_bates"] == "DEF-000101"
    assert ts["last_bates"] == "DEF-000103"
    assert ts["bates_range_incomplete"] is True

    # Case 1b: unstamped last page without bates_prefix must also never accept DEF-000999.
    pdf_unstamped = tmp_path / "const_header_unstamped_last.pdf"
    doc = pymupdf.open()
    for idx, footer in enumerate(["DEF-000101", "DEF-000102", "DEF-000103", ""], 1):
        page = doc.new_page(width=612, height=792)
        page.insert_text((60, 36), "DEF-000999", fontsize=10)
        page.insert_text((72, 220), f"Synthetic encounter summary page {idx}.", fontsize=11)
        if footer:
            page.insert_text((430, 766), footer, fontsize=10)
    doc.save(str(pdf_unstamped))
    doc.close()

    resp2 = submit(web, pdf_unstamped.name, pdf_unstamped.read_bytes())
    assert resp2.status_code == 200
    job2 = resp2.json["job_id"]
    settled(web, job2)
    rerun2 = web.post(f"/api/jobs/{job2}/page/4/rerun", json={"force_ocr": False})
    assert rerun2.status_code == 200
    assert rerun2.json["page"]["bates"] == []
    assert "unconfirmed_bates" in rerun2.json["page"]["reason_codes"]
    assert rerun2.json["job"]["trust_summary"]["last_bates"] == "DEF-000103"
    assert rerun2.json["job"]["trust_summary"]["pages_with_bates"] == 3

    # Case 1c: second production PL-000999 constant header after four DEF pages.
    pdf_two_prod = tmp_path / "two_prod_pl999.pdf"
    doc = pymupdf.open()
    for idx in range(1, 5):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 220), f"Defense production page {idx}.", fontsize=11)
        page.insert_text((430, 766), f"DEF-00010{idx}", fontsize=10)
    for idx, footer in enumerate(["PL-000201", "PL-000202", "PL-000203", "PL-00020X"], 5):
        page = doc.new_page(width=612, height=792)
        page.insert_text((60, 36), "PL-000999", fontsize=10)
        page.insert_text((72, 220), f"Plaintiff production page {idx}.", fontsize=11)
        page.insert_text((430, 766), footer, fontsize=10)
    doc.save(str(pdf_two_prod))
    doc.close()

    resp3 = submit(web, pdf_two_prod.name, pdf_two_prod.read_bytes())
    assert resp3.status_code == 200
    job3 = resp3.json["job_id"]
    state3 = settled(web, job3)
    orig_ranges = state3["trust_summary"]["bates_ranges"]
    assert orig_ranges == [
        {"prefix": "DEF", "first_bates": "DEF-000101", "last_bates": "DEF-000104", "pages_with_bates": 4},
        {"prefix": "PL", "first_bates": "PL-000201", "last_bates": "PL-000203", "pages_with_bates": 3},
    ]
    rerun3 = web.post(f"/api/jobs/{job3}/page/8/rerun", json={"force_ocr": False})
    assert rerun3.status_code == 200
    assert rerun3.json["page"]["bates"] == []
    assert "unconfirmed_bates" in rerun3.json["page"]["reason_codes"]
    assert rerun3.json["job"]["trust_summary"]["bates_ranges"] == orig_ranges


def test_codex_r5_finding1_duplicate_and_unsupported_inset_stay_rejected(web, tmp_path):
    """Codex review 5 finding 1 variants: a duplicate final label (107, 108, 109, 109) and
    an unsupported top-left inset stamp must remain unlabeled and flagged on re-run."""
    # Duplicate 107, 108, 109, 109
    pdf_dup = _build_stamped_production_pdf(
        tmp_path / "dup_109.pdf",
        ["DEF-000107", "DEF-000108", "DEF-000109", "DEF-000109"],
    )
    r_dup = submit(web, pdf_dup.name, pdf_dup.read_bytes())
    assert r_dup.status_code == 200
    jid_dup = r_dup.json["job_id"]
    st_dup = settled(web, jid_dup)
    assert st_dup["page_details"][3]["bates"] == []
    assert "unconfirmed_bates" in st_dup["page_details"][3]["reason_codes"]

    rr_dup = web.post(f"/api/jobs/{jid_dup}/page/4/rerun", json={"force_ocr": False})
    assert rr_dup.status_code == 200
    assert rr_dup.json["page"]["bates"] == []
    assert rr_dup.json["page"]["needs_review"] is True
    assert "unconfirmed_bates" in rr_dup.json["page"]["reason_codes"]
    assert rr_dup.json["job"]["trust_summary"]["pages_with_bates"] == st_dup["trust_summary"]["pages_with_bates"]

    # Unsupported top-left inset stamp on page 3 at (65, 83) among bottom-right 101, 102, 104
    pdf_inset = tmp_path / "unsupported_inset.pdf"
    doc = pymupdf.open()
    for idx in range(1, 5):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 260), f"Synthetic medical record body page {idx}.", fontsize=11)
        if idx == 3:
            page.insert_text((65, 83), "DEF-000103", fontsize=10)
        else:
            page.insert_text((430, 766), f"DEF-00010{idx}", fontsize=10)
    doc.save(str(pdf_inset))
    doc.close()

    r_ins = submit(web, pdf_inset.name, pdf_inset.read_bytes())
    assert r_ins.status_code == 200
    jid_ins = r_ins.json["job_id"]
    st_ins = settled(web, jid_ins)
    assert st_ins["page_details"][2]["bates"] == []
    assert "unconfirmed_bates" in st_ins["page_details"][2]["reason_codes"]
    assert st_ins["trust_summary"]["pages_with_bates"] == 3

    rr_ins = web.post(f"/api/jobs/{jid_ins}/page/3/rerun", json={"force_ocr": False})
    assert rr_ins.status_code == 200
    assert rr_ins.json["page"]["bates"] == []
    assert rr_ins.json["page"]["needs_review"] is True
    assert "unconfirmed_bates" in rr_ins.json["page"]["reason_codes"]
    assert rr_ins.json["job"]["trust_summary"]["pages_with_bates"] == 3


def test_codex_r5_finding2_unresolved_bates_persists_across_retries_restarts_and_misreads(
    web, tmp_path, monkeypatch
):
    """Codex review 5 finding 2: a dropped Bates stamp persists its originally accepted label
    and unresolved state across repeated retries and restarts; repeated conflicting readings
    (DEF-000994) never become accepted; only confirming the original stamp clears the flag."""
    pdf = tmp_path / "faint_footer.pdf"
    doc = pymupdf.open()
    for idx in range(1, 5):
        page = doc.new_page(width=612, height=792)
        for line_i in range(6):
            page.insert_text(
                (54, 120 + line_i * 28),
                f"Synthetic outpatient note page {idx} line {line_i + 1}.",
                fontsize=13,
            )
        if idx == 2:
            page.insert_text((425, 765), "DEF-000102", fontsize=3, fontname="helv", color=(0.93, 0.93, 0.93))
        else:
            page.insert_text((425, 765), f"DEF-00010{idx}", fontsize=10)
    doc.save(str(pdf))
    doc.close()

    resp = submit(web, pdf.name, pdf.read_bytes())
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    state = settled(web, job_id)
    assert state["trust_summary"]["pages_with_bates"] == 4
    assert state["bates_state"]["2"] == {"accepted": "DEF-000102", "unresolved": False, "reason": None}

    def _stub_missed_footer(*_a, **_kw):
        class _Body:
            stamp_candidates = {}

            def iter_pages(self):
                yield (2, "\n".join(f"Synthetic outpatient note page 2 line {i}." for i in range(1, 7)))

        return SimpleNamespace(
            pages=(PageReport(2, "ok", triage="scan_standard", engine="docling"),),
            body=_Body(),
            warnings=(),
            status="ok",
            release=lambda: None,
        )

    # First missed-footer re-run drops DEF-000102 and sets unresolved=True.
    with monkeypatch.context() as mp:
        mp.setattr(doc2md, "convert", _stub_missed_footer)
        rr1 = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": True})
    assert rr1.status_code == 200
    assert rr1.json["page"]["bates"] == []
    assert rr1.json["page"]["needs_review"] is True
    assert "unconfirmed_bates" in rr1.json["page"]["reason_codes"]
    assert rr1.json["job"]["needs_review_count"] == 1
    assert rr1.json["job"]["bates_state"]["2"]["accepted"] == "DEF-000102"
    assert rr1.json["job"]["bates_state"]["2"]["unresolved"] is True

    # Restart server, then repeat the exact same missed-footer re-run: must stay flagged!
    _codex_restart()
    assert app._get_job(job_id)["status"] == "done"
    with monkeypatch.context() as mp:
        mp.setattr(doc2md, "convert", _stub_missed_footer)
        rr2 = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": True})
    assert rr2.status_code == 200
    assert rr2.json["page"]["bates"] == []
    assert rr2.json["page"]["needs_review"] is True
    assert "unconfirmed_bates" in rr2.json["page"]["reason_codes"]
    assert any("DEF-000102" in r for r in rr2.json["page"]["reasons"])
    assert rr2.json["job"]["needs_review_count"] == 1
    assert rr2.json["job"]["trust_summary"]["pages_with_bates"] == 3

    # Confirming the original label via text layer clears unresolved and restores 4/4 coverage.
    rr3 = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": False})
    assert rr3.status_code == 200
    assert rr3.json["page"]["bates"] == ["DEF-000102"]
    assert rr3.json["page"]["needs_review"] is False
    assert "unconfirmed_bates" not in rr3.json["page"]["reason_codes"]
    assert rr3.json["job"]["needs_review_count"] == 0
    assert rr3.json["job"]["trust_summary"]["pages_with_bates"] == 4
    assert rr3.json["job"]["bates_state"]["2"] == {"accepted": "DEF-000102", "unresolved": False, "reason": None}

    # Repeated conflicting OCR reading (DEF-000994 on page 4 twice with restart) never accepts 994.
    def _stub_misread_994(*_a, **_kw):
        class _Body:
            stamp_candidates = {4: [("DEF-000994", "bottom", 0.7, False)]}

            def iter_pages(self):
                yield (4, "Synthetic outpatient note page 4.\n\nDEF-000994")

        return SimpleNamespace(
            pages=(PageReport(4, "ok", triage="scan_standard", engine="pymupdf", bates=["DEF-000994"]),),
            body=_Body(),
            warnings=(),
            status="ok",
            release=lambda: None,
        )

    for attempt in range(2):
        with monkeypatch.context() as mp:
            mp.setattr(doc2md, "convert", _stub_misread_994)
            rr_bad = web.post(f"/api/jobs/{job_id}/page/4/rerun", json={"force_ocr": True})
        assert rr_bad.status_code == 200, f"attempt {attempt}"
        assert rr_bad.json["page"]["bates"] == []
        assert rr_bad.json["page"]["needs_review"] is True
        assert "unconfirmed_bates" in rr_bad.json["page"]["reason_codes"]
        assert any("DEF-000104" in r for r in rr_bad.json["page"]["reasons"])
        assert rr_bad.json["job"]["trust_summary"]["last_bates"] == "DEF-000103"
        assert rr_bad.json["job"]["trust_summary"]["pages_with_bates"] == 3
        assert rr_bad.json["job"]["bates_state"]["4"]["accepted"] == "DEF-000104"
        assert rr_bad.json["job"]["bates_state"]["4"]["unresolved"] is True
        _codex_restart()


def test_codex_r5_body_citation_never_masks_missing_footer(web, tmp_path, monkeypatch):
    """Codex review 5 related high finding: a body citation 'See DEF-000102 for further
    information.' must never confirm a missing footer Bates stamp on re-run."""
    pdf = tmp_path / "body_citation.pdf"
    doc = pymupdf.open()
    for idx in range(1, 5):
        page = doc.new_page(width=612, height=792)
        for line_i in range(6):
            page.insert_text((54, 120 + line_i * 28), f"Synthetic record page {idx} line {line_i + 1}.", fontsize=13)
        if idx == 2:
            page.insert_text((54, 520), "See DEF-000102 for further information.", fontsize=13)
            page.insert_text((425, 765), "DEF-000102", fontsize=3, fontname="helv", color=(0.93, 0.93, 0.93))
        else:
            page.insert_text((425, 765), f"DEF-00010{idx}", fontsize=10)
    doc.save(str(pdf))
    doc.close()

    resp = submit(web, pdf.name, pdf.read_bytes())
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    state = settled(web, job_id)
    assert state["trust_summary"]["pages_with_bates"] == 4

    # Re-run omits footer (no stamp-band candidate) while body still contains "See DEF-000102..."
    def _stub_body_only(*_a, **_kw):
        class _Body:
            stamp_candidates = {}

            def iter_pages(self):
                yield (
                    2,
                    "Synthetic record page 2 line 1.\n\nSee DEF-000102 for further information.",
                )

        return SimpleNamespace(
            pages=(PageReport(2, "ok", triage="scan_standard", engine="docling"),),
            body=_Body(),
            warnings=(),
            status="ok",
            release=lambda: None,
        )

    with monkeypatch.context() as mp:
        mp.setattr(doc2md, "convert", _stub_body_only)
        rr = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": True})
    assert rr.status_code == 200
    assert "See DEF-000102 for further information." in rr.json["markdown"]
    assert rr.json["page"]["bates"] == []
    assert rr.json["page"]["needs_review"] is True
    assert "unconfirmed_bates" in rr.json["page"]["reason_codes"]
    assert rr.json["job"]["trust_summary"]["pages_with_bates"] == 3


def test_codex_r5_finding3_strip_never_deletes_clinical_body_line_on_rerun(web, tmp_path, monkeypatch):
    """Codex review 5 finding 3: repairing a failed page when strip_repeated_headers_footers=True
    must never delete a body line ('No known allergies') that matches a margin line on pages 1-3,
    must not extend repeated_margins, must keep full lost-text counts, and must show the kept-margins note."""
    pdf = tmp_path / "clinical_body_nka.pdf"
    doc = pymupdf.open()
    for idx in range(1, 4):
        page = doc.new_page(width=612, height=792)
        page.insert_text((72, 28), "No known allergies", fontsize=10)
        page.insert_text((72, 240), f"Routine clinic summary for page {idx}.", fontsize=12)
    p4 = doc.new_page(width=612, height=792)
    p4.insert_text((72, 290), "Surgical history", fontsize=12)
    p4.insert_text((72, 326), "No known allergies", fontsize=12)
    p4.insert_text((72, 362), "Vaccinations current.", fontsize=12)
    p4.insert_text((72, 398), "Follow up in one month.", fontsize=12)
    doc.save(str(pdf))
    doc.close()

    resp = submit(web, pdf.name, pdf.read_bytes(), strip_repeated_headers_footers="true")
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    state = settled(web, job_id)
    assert state["repeated_margins"] == {"No known allergies": [2, 3]}

    # Simulate initial OCR failure on page 4 (partial job with page 4 failed), then repair page 4.
    job_dir = app.TEMP_DIR / job_id
    rec = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    rec["status"] = "partial"
    rec["failed_pages"] = [4]
    rec["failure_notice_pages"] = [4]
    rec["download_name"] = Path(rec["filename"]).stem + ".partial.md"
    rec["page_counts"] = {"ok": 3, "blank": 0, "failed": 1, "skipped": 0}
    rec["cost_info"]["failed_pages"] = [4]
    rec["page_details"][3]["status"] = "failed"
    rec["page_details"][3]["needs_review"] = True
    rec["page_details"][3]["reasons"] = ["OCR or extraction failed"]
    rec["needs_review_count"] = sum(1 for d in rec["page_details"] if d["needs_review"])
    rec["record_sha256"] = app._compute_record_digest(rec)
    (job_dir / "job.json").write_text(json.dumps(rec), encoding="utf-8")
    _codex_restart()
    assert app._get_job(job_id)["status"] == "partial"

    rr = web.post(f"/api/jobs/{job_id}/page/4/rerun", json={"force_ocr": False})
    assert rr.status_code == 200
    md4 = rr.json["markdown"]
    for clinical in ("Surgical history", "No known allergies", "Vaccinations current.", "Follow up in one month."):
        assert clinical in md4
    assert rr.json["page"]["running_lines_removed"] == 0
    assert rr.json["page"]["lost_chars"] == 0
    assert rr.json["page"]["source_chars"] >= 65
    assert "Re-run page kept its repeated header/footer lines." in rr.json["page"]["reasons"]
    # Stored repeated_margins must never be extended to page 4.
    assert rr.json["job"]["repeated_margins"] == {"No known allergies": [2, 3]}


def test_codex_r5_stored_header_tall_page_keeps_all_lines_with_note(web, tmp_path):
    """Codex review 5 related medium finding: tall 612x1800 pages with protected lines,
    custom bates_prefix=Xyz, unprotected 'Surgical records' header, repeated footer, and
    Bates stamps keep every line on re-run with a visible kept-margins note."""
    pdf = tmp_path / "tall_headers.pdf"
    doc = pymupdf.open()
    top_lines = [
        (62, 10, "Patient: Alex Doe", "helv"),
        (92, 42, "MRN: 121212", "hebo"),
        (62, 74, "DOB: 01/05/2001", "helv"),
        (92, 106, "Xyz-12", "hebo"),
        (62, 138, "Surgical records", "helv"),
    ]
    for idx in range(1, 5):
        page = doc.new_page(width=612, height=1800)
        for x, y, text, font in top_lines:
            page.insert_text((x, y), text, fontsize=6, fontname=font)
        for body_i in range(8):
            page.insert_text((72, 420 + body_i * 40), f"Tall page {idx} clinical paragraph {body_i + 1}.", fontsize=11)
        page.insert_text((72, 1740), "General Hospital Internal Copy", fontsize=9)
        page.insert_text((430, 1775), f"LMDS-00020{idx}", fontsize=10)
    doc.save(str(pdf))
    doc.close()

    resp = submit(
        web,
        pdf.name,
        pdf.read_bytes(),
        strip_repeated_headers_footers="true",
        bates_prefix="Xyz",
    )
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    state = settled(web, job_id)
    assert state["status"] == "done"
    assert state["trust_summary"]["pages_with_bates"] == 4
    assert state["page_details"][1]["running_lines_removed"] >= 1

    rr = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": False})
    assert rr.status_code == 200
    md2 = rr.json["markdown"]
    for expected in (
        "Patient: Alex Doe",
        "MRN: 121212",
        "DOB: 01/05/2001",
        "Xyz-12",
        "Surgical records",
        "General Hospital Internal Copy",
        "LMDS-000202",
    ):
        assert expected in md2
    assert rr.json["page"]["bates"] == ["LMDS-000202"]
    assert rr.json["page"]["running_lines_removed"] == 0
    assert rr.json["page"]["lost_chars"] == 0
    assert rr.json["page"]["needs_review"] is True
    assert "Re-run page kept its repeated header/footer lines." in rr.json["page"]["reasons"]


def _mark_page_failed(job_id, page_num):
    job_dir = app.TEMP_DIR / job_id
    rec = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    total = len(rec["page_details"])
    rec["status"] = "partial"
    rec["failed_pages"] = [page_num]
    rec["failure_notice_pages"] = [page_num]
    rec["download_name"] = Path(rec["filename"]).stem + ".partial.md"
    rec["page_counts"] = {"ok": total - 1, "blank": 0, "failed": 1, "skipped": 0}
    rec["cost_info"]["failed_pages"] = [page_num]
    detail = rec["page_details"][page_num - 1]
    detail["status"] = "failed"
    detail["bates"] = []
    detail["needs_review"] = True
    detail["reasons"] = ["OCR or extraction failed"]
    rec["needs_review_count"] = sum(1 for d in rec["page_details"] if d["needs_review"])
    rec["record_sha256"] = app._compute_record_digest(rec)
    (job_dir / "job.json").write_text(json.dumps(rec), encoding="utf-8")
    _codex_restart()
    assert app._get_job(job_id)["status"] == "partial"


def test_codex_r6_finding1_repaired_failed_page_without_stamp_stays_flagged(web, tmp_path):
    """Codex review 6 finding 1: a failed page repaired without a readable stamp, in a stamped job,
    keeps a visible, persistent Bates warning across repeated re-runs and restarts."""
    pdf = _build_stamped_production_pdf(
        tmp_path / "failed_unstamped_repair.pdf", ["DEF-000101", "", "DEF-000103", "DEF-000104"]
    )
    resp = submit(web, pdf.name, pdf.read_bytes())
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    settled(web, job_id)
    _mark_page_failed(job_id, 2)

    for attempt in range(2):
        rr = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": False})
        assert rr.status_code == 200, rr.json
        page = rr.json["page"]
        assert page["status"] == "ok"
        assert page["bates"] == []
        assert page["needs_review"] is True
        assert "unconfirmed_bates" in page["reason_codes"]
        assert any("Check the original" in r for r in page["reasons"])
        job = rr.json["job"]
        assert job["needs_review_count"] == 1
        assert job["trust_summary"]["pages_with_bates"] == 3
        assert job["bates_state"]["2"]["accepted"] is None
        assert job["bates_state"]["2"]["unresolved"] is True
        if attempt == 0:
            _codex_restart()


def test_codex_r6_finding1_unstamped_job_repair_not_flagged_for_bates(web, tmp_path):
    """Control: repairing a failed page in a document with no Bates stamps raises no Bates warning."""
    pdf = _build_stamped_production_pdf(tmp_path / "failed_no_stamps.pdf", ["", "", "", ""])
    resp = submit(web, pdf.name, pdf.read_bytes())
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    settled(web, job_id)
    _mark_page_failed(job_id, 2)

    rr = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": False})
    assert rr.status_code == 200, rr.json
    assert rr.json["page"]["bates"] == []
    assert "unconfirmed_bates" not in rr.json["page"]["reason_codes"]
    assert rr.json["page"]["needs_review"] is False
    assert rr.json["job"]["needs_review_count"] == 0


def test_codex_r6_finding2_text_only_candidate_never_confirms_label():
    """Codex review 6 finding 2: a candidate without stamp-band geometry (text-only OCR, body line)
    cannot confirm a previously accepted label; a measured band candidate can."""
    from doc2md.engine.trust import reconcile_rerun_bates

    base = PageReport(2, "ok", triage="scan_standard", engine="tesseract", bates=["DEF-000102"])

    text_only, state = reconcile_rerun_bates(
        base,
        accepted_bates="DEF-000102",
        stamp_candidates=[("DEF-000102", None, None, False)],
    )
    assert text_only.bates == []
    assert text_only.needs_review is True
    assert "unconfirmed_bates" in text_only.reason_codes
    assert state == {"accepted": "DEF-000102", "unresolved": True, "reason": state["reason"]}
    assert "DEF-000102" in state["reason"]

    band, band_state = reconcile_rerun_bates(
        base,
        accepted_bates="DEF-000102",
        stamp_candidates=[("DEF-000102", "bottom", 0.7, False)],
    )
    assert band.bates == ["DEF-000102"]
    assert "unconfirmed_bates" not in band.reason_codes
    assert band_state == {"accepted": "DEF-000102", "unresolved": False, "reason": None}

    # A later text-only reading after an unresolved drop keeps the page flagged.
    again, again_state = reconcile_rerun_bates(
        text_only,
        accepted_bates="DEF-000102",
        was_unresolved=True,
        prev_unresolved_reason=state["reason"],
        stamp_candidates=[("DEF-000102", None, None, False)],
    )
    assert again.bates == []
    assert again_state["unresolved"] is True


def test_codex_r7_two_page_repair_flags_when_other_stamp_is_unresolved(web, tmp_path):
    """Codex review 7: in a two-page record the only other stamp is unconfirmed (no second
    observation). Repairing the failed page without a stamp must still keep it in review."""
    pdf = _build_stamped_production_pdf(tmp_path / "two_page_repair.pdf", ["DEF-000101", ""])
    resp = submit(web, pdf.name, pdf.read_bytes())
    assert resp.status_code == 200
    job_id = resp.json["job_id"]
    state = settled(web, job_id)
    page1 = state["page_details"][0]
    assert page1["bates"] == [] and "unconfirmed_bates" in page1["reason_codes"]
    _mark_page_failed(job_id, 2)

    for attempt in range(2):
        rr = web.post(f"/api/jobs/{job_id}/page/2/rerun", json={"force_ocr": False})
        assert rr.status_code == 200, rr.json
        page = rr.json["page"]
        assert page["bates"] == []
        assert page["needs_review"] is True
        assert "unconfirmed_bates" in page["reason_codes"]
        assert any("convert the whole file again" in r for r in page["reasons"])
        assert rr.json["job"]["needs_review_count"] == 2
        assert rr.json["job"]["bates_state"]["2"]["unresolved"] is True
        if attempt == 0:
            _codex_restart()


def test_codex_r7_rerun_messages_explain_missing_position_and_no_new_labels():
    from doc2md.engine.trust import reconcile_rerun_bates

    base = PageReport(2, "ok", triage="scan_standard", engine="tesseract", bates=[])
    text_only, _ = reconcile_rerun_bates(
        base, accepted_bates="DEF-000102", stamp_candidates=[("DEF-000102", None, None, False)]
    )
    assert any("without its position on the page" in r for r in text_only.reasons)

    # A band candidate on a page that never had an accepted label is reported, never accepted.
    fresh, fresh_state = reconcile_rerun_bates(
        base, accepted_bates=None, repaired_failed_page=True, was_unresolved=True,
        prev_unresolved_reason="This page could not be read before and no Bates stamp was found after re-run.",
        stamp_candidates=[("DEF-000102", "bottom", 0.69, False)],
    )
    assert fresh.bates == []
    assert fresh_state == {"accepted": None, "unresolved": True, "reason": fresh_state["reason"]}
    assert "DEF-000102" in fresh_state["reason"]
    assert "convert the whole file again" in fresh_state["reason"]


def test_codex_r8_saved_reason_stays_true_after_a_later_miss():
    """Codex review 8 follow-up: a sighting saved on one re-run must not claim it came from a
    later re-run that read nothing; the page stays flagged and the reason is worded as past."""
    from doc2md.engine.trust import reconcile_rerun_bates

    base = PageReport(2, "ok", triage="scan_standard", engine="docling", bates=[])
    seen, seen_state = reconcile_rerun_bates(
        base, accepted_bates=None, stamp_candidates=[("DEF-000102", "bottom", 0.69, False)]
    )
    assert "was read on a re-run of this page" in seen_state["reason"]
    assert "this re-run" not in seen_state["reason"]

    missed, missed_state = reconcile_rerun_bates(
        base, accepted_bates=None, was_unresolved=True,
        prev_unresolved_reason=seen_state["reason"], stamp_candidates=[],
    )
    assert missed.bates == []
    assert missed_state["unresolved"] is True
    assert missed_state["reason"] == seen_state["reason"]
    assert len(seen_state["reason"]) < 200
