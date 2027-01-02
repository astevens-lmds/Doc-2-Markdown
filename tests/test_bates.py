"""Synthetic productions and citations, checked through the public conversion API."""
import pymupdf
import pytest
from PIL import Image

import doc2md
from doc2md.engine import trust
from doc2md.engine.pdf_engines import consistent_bates, find_bates
from .test_phase3b import _require_docling_models


def _document(path, pages, draw, kind="digital"):
    with pymupdf.open() as pdf:
        for n in range(1, pages + 1):
            page = pdf.new_page(width=612, height=792)
            page.insert_text((72, 120), "Progress note body.", fontsize=12)
            page.insert_text((72, 150), f"Vitals on page {n}: BP 120/80, pulse 70.", fontsize=12)
            page.insert_text((72, 180), "Plan: continue Lisinopril 10 mg daily.", fontsize=12)
            draw(page, n)
        if kind == "digital":
            pdf.save(path)
        elif kind == "scan":
            with pymupdf.open() as scan:
                for page in pdf:
                    pix = page.get_pixmap(dpi=200, colorspace=pymupdf.csGRAY)
                    scan.new_page(width=612, height=792).insert_image(page.rect, stream=pix.tobytes("png"))
                scan.save(path)
        else:
            frames = []
            for page in pdf:
                pix = page.get_pixmap(dpi=200, colorspace=pymupdf.csGRAY)
                frames.append(Image.frombytes("L", (pix.width, pix.height), pix.samples))
            frames[0].save(path, save_all=True, append_images=frames[1:], compression="tiff_lzw", dpi=(200, 200))
    return path


def _check(path, expected, *, docling=False, tesseract_header=False):
    result = doc2md.convert(path, execution=doc2md.Execution(workers=1, window_pages=2))
    try:
        assert result.status == "ok"
        if docling:
            assert all(p.engine == "docling" for p in result.pages)
        if tesseract_header and not result.pages[0].bates:
            # Tesseract sometimes misses ABC0000041 in this raster header.
            # Accept only omission with an incomplete range, never a guessed digit.
            assert result.trust_summary()["bates_range_incomplete"] is True
            expected = [None, *expected[1:]]
        assert [p.bates for p in result.pages] == [[s] if s else [] for s in expected]
        labels = {n: label for n, label in enumerate(expected, 1) if label}
        assert result.body.bates == labels
        summary = result.trust_summary()
        assert summary["first_bates"] == next(iter(labels.values()), None)
        assert summary["last_bates"] == next(reversed(labels.values()), None)
    finally:
        result.release()


def test_merged_footer(tmp_path):
    def draw(page, n):
        for i, text in enumerate(("Synthetic Health System - Electronic Health Record",
                                  "Patient: Jane Synthetic   DOB: 02/29/1960", "Date of Service: July 4, 2025")):
            page.insert_text((72, 28 + 13 * i), text, fontsize=9)
        for i, text in enumerate(("CONFIDENTIAL - SUBJECT TO PROTECTIVE ORDER",
                                  "Printed by workstation EHR-WS-NORTH", "www.synthetic-health.example",
                                  f"LMDS-{n:06d}")):
            page.insert_text((72, 740 + 13 * i), text, fontsize=9)

    _check(_document(tmp_path / "strip_mixed.pdf", 6, draw), [f"LMDS-{n:06d}" for n in range(1, 7)])


@pytest.mark.parametrize("kind", ["digital", "scan", "tiff"])
def test_shared_footers(tmp_path, monkeypatch, kind):
    if kind != "digital":
        _require_docling_models(monkeypatch)
    companions = ["Printed 07/04/2025", "Mercy_Hospital_Records_2025.pdf",
                  "Produced by Defendant Mercy Hospital in Doe v. Roe, No. 24-123", "", ""]

    def draw(page, n):
        if n == 4:
            page.insert_text((55, 738), "Electronically signed by Jane Doe, RN", fontsize=10)
        text = (companions[n - 1] + f"   LMDS-{100 + n:06d}").strip() + ("." if n == 5 else "")
        page.insert_text((555 - pymupdf.get_text_length(text, fontsize=10), 752), text, fontsize=10)

    path = tmp_path / ("shared.tif" if kind == "tiff" else "shared.pdf")
    _check(_document(path, 5, draw, kind), [f"LMDS-{n:06d}" for n in range(101, 106)], docling=kind != "digital")


@pytest.mark.parametrize("prefix", ["ABC{:07d}", "SMITH-MED {:06d}", "DEF_{:08d}", "PLTF {:06d}",
                                     "MERCY-HOSP-{:06d}", "X{:06d}"])
@pytest.mark.parametrize("kind", ["digital", "scan", "tiff"])
def test_prefix_in_header_and_footer(tmp_path, monkeypatch, prefix, kind):
    if kind != "digital":
        _require_docling_models(monkeypatch)

    def draw(page, n):
        # Vision corrupts the final header digits of DEF_00000041 at 14 pt.
        size = 12 if prefix.startswith("DEF_") else 14
        page.insert_text((380, 36 if n <= 2 else 755), prefix.format(40 + n), fontsize=size)
        page.insert_text((72, 510), f"See LMDS-{424 + 17 * n:06d}")

    path = tmp_path / ("production.tif" if kind == "tiff" else "production.pdf")
    from doc2md.engine.docling_engine import choose_ocr_backend
    tesseract_header = kind != "digital" and prefix == "ABC{:07d}" and choose_ocr_backend() == "tesseract"
    _check(_document(path, 4, draw, kind), [prefix.format(i).replace(" ", "") for i in range(41, 45)],
           docling=kind != "digital", tesseract_header=tesseract_header)


@pytest.mark.parametrize("cite", ["See", "Source:", "See record at", ""])
def test_body_reference_cannot_displace_header(tmp_path, cite):
    def draw(page, n):
        page.insert_text((452, 38), f"DEF-{50 + n:06d}")
        page.insert_text((65, 595), f"{cite} LMDS-{424 + 17 * n:06d}")

    _check(_document(tmp_path / "production.pdf", 3, draw), ["DEF-000051", "DEF-000052", "DEF-000053"])


@pytest.mark.parametrize("footer", [True, False])
def test_unstamped_brief(tmp_path, footer):
    def draw(page, n):
        for i in range(18):
            page.insert_text((72, 215 + 26 * i), f"Counsel cites the record (Ex. C, LMDS-{400 + n * 20 + i:06d}).")
        if footer:
            page.insert_text((300, 760), str(n))

    _check(_document(tmp_path / "brief.pdf", 12, draw), [None] * 12)


@pytest.mark.parametrize("text", ["See LMDS-000441", "Please see the record at LMDS-000441.", "LMDS-000441"])
def test_short_letter(tmp_path, text):
    _check(_document(tmp_path / "letter.pdf", 1, lambda p, n: p.insert_text((65, 510), text)), [None])


@pytest.mark.parametrize("prefix", ["Specimen No.", "ACCN No.", "Sample No.", "Accession No.",
                                     "Specimen Number", "Accn Number", "Sample Number", "Accession Number",
                                     "See", "Source:", "See record at"])
def test_not_stamps_even_in_margin(tmp_path, prefix):
    def draw(page, n):
        page.insert_text((65, 38), f"{prefix} S2025000{100 + n}")

    _check(_document(tmp_path / "report.pdf", 3, draw), [None] * 3)
    assert find_bates(f"{prefix} S2025000101") is None


def test_ambiguous_placement_across_windows(tmp_path):
    def draw(page, n):
        page.insert_text((410, 754), f"DEF-{n:06d}.")
        page.insert_text((60 * n, 738), f"XYZ-{500 + n:06d}")

    _check(_document(tmp_path / "mixed.pdf", 4, draw), [f"DEF-{n:06d}" for n in range(1, 5)])


def test_period_requires_another_page_in_the_same_band_and_column(tmp_path):
    def draw(page, n):
        page.insert_text(((410, 754), (60, 754), (410, 36))[n - 1], f"DEF-{n:06d}.")

    _check(_document(tmp_path / "period.pdf", 3, draw), [None] * 3)
    _check(_document(tmp_path / "single.pdf", 1, draw), [None])


def test_only_matched_span_controls_band():
    for y, expected in [(.079, True), (.081, False), (.919, False), (.921, True)]:
        parts = (trust.Line("Page 1 ", .1, .2, .5), trust.Line("DEF-000051", .7, .8, y))
        line = trust.Line("Page 1 DEF-000051", .1, .8, .5, spans=parts)
        assert bool(trust._stamps("DEF-000051", [line])) is expected


@pytest.mark.parametrize("prefix", ["See", "Source:", "Specimen No.", "ACCN Number"])
def test_ocr_cells_retain_citation_and_record_context(prefix):
    cells = [trust.Line(prefix, .1, .22, .04), trust.Line("S2025000123", .23, .33, .041)]
    assert not trust._stamps("S2025000123", cells)


def test_ocr_label_split_across_cells():
    cells = [trust.Line("SMITH-MED", .6, .7, .94), trust.Line("000123", .71, .8, .94)]
    assert trust._stamps("SMITH-MED 000123", cells) == [("SMITH-MED000123", "bottom", .6, False)]


def test_corrupted_ocr_suffix_is_never_guessed_or_truncated():
    cell = trust.Line("DEF_0000004łł", .62, .8, .042)
    assert not trust._stamps("DEF_00000041", [cell])


@pytest.mark.parametrize("text", ["See LMDS-000441", "Source: LMDS-000441", "See record at LMDS-000441",
                                  "Produced by Defendant, see LMDS-000441", "LMDS-000441.",
                                  "LMDS-000441 through LMDS-000458", "LMDS-000441\nABC0000041"])
def test_strict_text_fallback(text):
    assert not trust._stamps(text, [])
    assert trust._stamps("Page 1 of 2   LMDS-000441", []) == [("LMDS-000441", None, None, False)]


def test_competing_labels_in_one_cell_use_individual_positions():
    audits = {}
    for n, spaces in enumerate([2, 12, 32], 1):
        text = f"DEF-{n:06d}" + " " * spaces + f"XYZ-{n:06d}"
        cell = trust.Line(text, .1, .1 + len(text) * .01, .96)
        audits[n] = {"_stamps": trust._stamps(text, [cell])}
    assert trust.validated_bates(audits, 3) == {n: f"DEF-{n:06d}" for n in range(1, 4)}


def test_display_stamps_on_rotated_cropped_text_layers(tmp_path):
    def draw(page, n):
        page.set_cropbox(pymupdf.Rect(21, 17, 589, 761))
        rotation = (90, 0, 180, 270)[n - 1]
        page.set_rotation(rotation)
        origin = (page.rect.br - pymupdf.Point(128, 24)) * page.derotation_matrix
        page.insert_text(origin, f"PROD-{n:06d}", rotate=rotation, fontsize=11)

    _check(_document(tmp_path / "mixed.pdf", 4, draw), [f"PROD-{n:06d}" for n in range(1, 5)])


@pytest.mark.parametrize("kind", ["digital", "scan"])
@pytest.mark.parametrize("stamped", [True, False])
def test_separate_record_fields(tmp_path, monkeypatch, kind, stamped):
    if kind == "scan":
        _require_docling_models(monkeypatch)

    def draw(page, n):
        # Labels and values are independent text objects, as in a form or lab grid.
        page.insert_text((45, 27), "MRN:", fontsize=10)
        page.insert_text((130, 27), "E00123456", fontsize=10)
        page.insert_text((45, 50), "Order", fontsize=10)
        page.insert_text((130, 50), f"ORD{8000 + n:07d}", fontsize=10)
        page.insert_text((263, 30), "Accession #:", fontsize=10)
        page.insert_text((359, 30), f"S2025{n:06d}", fontsize=10)
        page.insert_text((480, 25), "Accession", fontsize=9)
        page.insert_text((480, 42), f"SP{2025000 + n}", fontsize=10)
        if stamped:
            page.insert_text((445, 765), f"LMDS-{n:06d}", fontsize=12)

    expected = [f"LMDS-{n:06d}" if stamped else None for n in range(1, 5)]
    _check(_document(tmp_path / "fields.pdf", 4, draw, kind), expected, docling=kind == "scan")


@pytest.mark.parametrize("qualifier", ["MRN:", "Accession #:", "Order", "Lab Ref", "Report ID:",
                                       "Specimen:", "Encounter", "See", "Source:"])
@pytest.mark.parametrize("below", [False, True])
def test_qualifier_excludes_even_a_unique_rising_series(tmp_path, qualifier, below):
    def draw(page, n):
        page.insert_text((430 if below else 320, 26), qualifier, fontsize=10)
        page.insert_text((430, 43 if below else 26), f"S2025{n:06d}", fontsize=10)

    _check(_document(tmp_path / "unstamped.pdf", 3, draw), [None] * 3)


def test_run_final_stamps(tmp_path):
    titles = ["Print Date: 02/03/2026", "Printed on 2/3/26 14:50", "North Hospital Medical Records",
              "Parker v. Smith, No. 26-012"]

    def draw(page, n):
        page.insert_text((118, 766), f"{titles[n - 1]}  MED-{700 + n:06d}", fontsize=10)

    _check(_document(tmp_path / "titles.pdf", 4, draw), [f"MED-{701 + i:06d}" for i in range(4)])
    assert find_bates("See  LMDS-000441") is None


def test_wider_band_requires_isolation_and_cross_page_support(tmp_path):
    def draw(page, n):
        page.insert_text((418, 792 * (.88 + .015 * (n - 1))), f"ABC{n:07d}", fontsize=10)
        page.insert_text((60, 773), "Printed by County Clinic", fontsize=10)

    _check(_document(tmp_path / "inset.pdf", 3, draw), [None] * 3)

    def outermost(page, n):
        page.insert_text((418, 792 * (.88 + .015 * (n - 1))), f"ABC{n:07d}", fontsize=10)

    _check(_document(tmp_path / "outer.pdf", 3, outermost), [f"ABC{n:07d}" for n in range(1, 4)])
    _check(_document(tmp_path / "outer-single.pdf", 1, outermost), [None])
    _check(_document(tmp_path / "inset-single.pdf", 1, draw), [None])


@pytest.mark.parametrize("text", ["See Exhibit B at", "Enclosures:", "Records show the event. See record at"])
def test_wrapped_margin_citations_even_if_consecutive(tmp_path, text):
    def draw(page, n):
        page.insert_text((44, 734), text, fontsize=9)
        page.insert_text((44, 747), f"LMDS-{500 + n:06d}", fontsize=9)

    _check(_document(tmp_path / "citations.pdf", 4, draw), [None] * 4)


def test_repeated_ids_and_nonunit_steps_cannot_displace_stamps(tmp_path):
    def draw(page, n):
        page.insert_text((386, 28), "E00123456")
        page.insert_text((386, 49), f"REFX{10000 + 17 * n}")
        page.insert_text((386, 761), f"LMDS-{n:06d}")

    _check(_document(tmp_path / "ids.pdf", 4, draw), [f"LMDS-{n:06d}" for n in range(1, 5)])
    _check(_document(tmp_path / "duplicates.pdf", 4,
                     lambda p, n: p.insert_text((386, 28), f"LMDS-{[1, 2, 2, 4][n - 1]:06d}")),
           ["LMDS-000001", None, None, "LMDS-000004"])


def test_increasing_digit_errors_drop_and_flag_both_ends_of_selection(tmp_path):
    def draw(page, n):
        number = {2: 12, 6: 806}.get(n, 100 + n)
        page.insert_text((380, 760), f"LMDS-{number:06d}")

    path = _document(tmp_path / "misread.pdf", 7, draw)
    result = doc2md.convert(path, doc2md.ConvertOptions(page_range=(2, 6)))
    try:
        assert result.body.bates == {n: f"LMDS-{100 + n:06d}" for n in (3, 4, 5)}
        for page in (result.pages[1], result.pages[5]):
            assert page.needs_review and "unconfirmed_bates" in page.reason_codes
            assert not page.bates
        summary = result.trust_summary()
        assert (summary["pages_with_bates"], summary["bates_total_pages"]) == (3, 5)
        assert summary["bates_range_incomplete"] is True
        assert (summary["first_bates"], summary["last_bates"]) == ("LMDS-000103", "LMDS-000105")
        index = result.body.index_markdown(result.body.volumes(5), ["records.md"], 5)
        assert "LMDS-000103–LMDS-000105 (incomplete)" in index
        assert "detected on 3 of 5 pages" in index
    finally:
        result.release()
    result = doc2md.convert(path, doc2md.ConvertOptions(page_range=(3, 5)))
    try:
        assert result.trust_summary()["bates_total_pages"] == 3
        assert not result.trust_summary()["bates_range_incomplete"]
    finally:
        result.release()


def test_identifiers_stacked_above_true_footer(tmp_path):
    def draw(page, n):
        page.insert_text((405, 746), "MRN: E00123456", fontsize=10)
        page.insert_text((405, 761), f"LMDS-{n:06d}", fontsize=10)

    _check(_document(tmp_path / "stacked.pdf", 3, draw), [f"LMDS-{n:06d}" for n in range(1, 4)])


def test_equal_length_forward_sections(tmp_path):
    def draw(page, n):
        page.insert_text((405, 761), f"LMDS-{n if n <= 2 else 7000 + n:06d}")

    _check(_document(tmp_path / "excerpts.pdf", 4, draw),
           ["LMDS-000001", "LMDS-000002", "LMDS-007003", "LMDS-007004"])


@pytest.mark.parametrize("kind", ["digital", "scan"])
def test_medical_titles_and_demographics_beside_stamps(tmp_path, monkeypatch, kind):
    if kind == "scan":
        _require_docling_models(monkeypatch)
    footers = ["Operative Report", "Radiology Report", "FINAL REPORT", "Standing Order",
               "Produced Pursuant to Court Order", "Subject to Confidentiality Order", "Encounter", "Exhibit"]
    stacked = ["Pathology Report", "EXHIBIT",
               "Patient: A. Sample     MRN: E00123456     Acct: A00998877     Printed 07/04/2025",
               "Nursing note completed after the physician entered a telephone order"]

    def draw(page, n):
        def right(text, y, size):
            page.insert_text((570 - pymupdf.get_text_length(text, fontsize=size), y), text, fontsize=size)

        if n <= len(footers):
            page.insert_text((40, 766), footers[n - 1], fontsize=10)
        elif n <= len(footers) + len(stacked):
            right(stacked[n - len(footers) - 1], 746, 10)
        elif n % 2:
            right("FINAL REPORT", 26, 11)
        else:
            page.insert_text((40, 46), "EMERGENCY DEPARTMENT ENCOUNTER", fontsize=10)
        right(f"LMDS-{n:06d}", 766 if n <= len(footers) + len(stacked) else 46, 12)

    count = len(footers) + len(stacked) + 4
    path = _document(tmp_path / "titles.pdf", count, draw, kind)
    _check(path, [f"LMDS-{n:06d}" for n in range(1, count + 1)], docling=kind == "scan")


@pytest.mark.parametrize("label", ["MRN:", "Order #", "Order No.", "Encounter #", "Acct", "Accession #",
                                   "Tracking", "Receipt No."])
def test_rejected_field_is_visible_even_with_a_stamp(label):
    for stamped in (False, True):
        audits = {}
        for n in range(1, 4):
            cells = [trust.Line(label, .5, .62, .1), trust.Line(f"R{90000 + n}", .7, .8, .1)]
            if stamped:
                cells.append(trust.Line(f"ABC{n:06d}", .6, .75, .95))
            audit = audits[n] = {}
            audit["_stamps"] = trust._stamps("", cells, audit)
        assert trust.validated_bates(audits, 3) == ({n: f"ABC{n:06d}" for n in audits} if stamped else {})
        for audit in audits.values():
            assert audit["needs_review"] and audit["reason_codes"] == ["unconfirmed_bates"]
            assert "record field" in audit["reasons"][0]


@pytest.mark.parametrize("y, outer", [(.1, .04), (.88, .97)])
def test_inset_reference_inside_another_line_is_flagged(y, outer):
    audit = {}
    lines = [trust.Line("ABC000123", .5, .6, y), trust.Line("1", .1, .12, outer)]
    assert not trust._stamps("", lines, audit)
    assert audit["needs_review"] and "outermost" in audit["reasons"][0]


def test_chronology_column_does_not_flag_each_page(tmp_path):
    def draw(page, n):
        page.insert_text((420, 28), "Source", fontsize=9)
        for i, y in enumerate((47, 70, 245, 440, 720, 744)):
            page.insert_text((45, y), "Follow-up examination, plan unchanged", fontsize=9)
            page.insert_text((420, y), f"LMDS-{100 * n + i:06d}", fontsize=9)
        if n >= 3:
            page.insert_text((420, 775), f"LMDS-{n:06d}", fontsize=10)

    result = doc2md.convert(_document(tmp_path / "timeline.pdf", 4, draw))
    try:
        assert result.body.bates == {3: "LMDS-000003", 4: "LMDS-000004"}
        assert all("unconfirmed_bates" not in page.reason_codes for page in result.pages)
        assert sum("table columns" in warning for warning in result.warnings) == 1
    finally:
        result.release()


@pytest.mark.parametrize("numbers, retained", [
    ([45, 46, 47, 112, 113, 114, 115, 300, 301, 302], 10),
    ([1, 2, 3, 4, 5, 101, 102, 103, 104, 105], 10),
    ([101, 102, 103, 104, 320], 5),
    ([101, 102, 103, 104, 108], 4),
    ([101, 102, 103, 104, 105, 106, 107, 108, 179, 180], 8),
    ([201, 202, 203, 110, 111], 3),
    ([1, 102, 3, 104, 5, 106], 0),
    ([1, 2, 3, 1, 2, 3], 0),
])
def test_ordered_excerpts_and_outliers(numbers, retained):
    labels = {n: f"PROD-{value:06d}" for n, value in enumerate(numbers, 1)}
    assert consistent_bates(labels, len(numbers)) == {n: labels[n] for n in range(1, retained + 1)}


def test_separate_productions_report_ranges_and_coverage_across_windows(tmp_path):
    labels = [f"DEF_{i:06d}" for i in range(101, 106)] + [f"PLTF{i:06d}" for i in range(1, 6)]

    def draw(page, n):
        page.insert_text((434, 762), labels[n - 1], fontsize=11)

    result = doc2md.convert(_document(tmp_path / "combined.pdf", 10, draw),
                             execution=doc2md.Execution(window_pages=3, workers=1))
    try:
        assert [p.bates for p in result.pages] == [[s] for s in labels]
        summary = result.trust_summary()
        assert summary["pages_with_bates"] == summary["bates_total_pages"] == 10
        assert summary["bates_ranges"] == [
            dict(prefix="DEF", first_bates="DEF_000101", last_bates="DEF_000105", pages_with_bates=5),
            dict(prefix="PLTF", first_bates="PLTF000001", last_bates="PLTF000005", pages_with_bates=5)]
        index = result.body.index_markdown(result.body.volumes(8), ["a.md", "b.md"], 8)
        assert "DEF_000101–DEF_000105 (5 pages), PLTF000001–PLTF000003 (3 pages)" in index
        assert "PLTF000004–PLTF000005 | detected on 2 of 2 pages" in index
    finally:
        result.release()


@pytest.mark.parametrize("text", ["DEF_0000004ł", "LMDS-00000ęąîŚ", "00000-SW7"])
def test_damaged_margin_cells_are_flagged_without_repair(text):
    audit = {}
    assert not trust._stamps("", [trust.Line(text, .77, .9, .96)], audit)
    assert audit["needs_review"] and "unconfirmed_bates" in audit["reason_codes"]
    assert "unreadable" in audit["reasons"][0]


def test_only_a_field_label_or_weak_signal_needs_corroboration():
    stamp = trust.Line("DOC000471", .75, .9, .96)
    for title in ("FINAL REPORT", "Pathology Report", "Standing Order"):
        assert trust._stamps("", [trust.Line(title, .65, .9, .94), stamp]) == [
            ("DOC000471", "bottom", .75, False)]
    audits = {}
    for n in range(1, 4):
        lines = [trust.Line("EXHIBIT", .78, .9, .94), trust.Line(f"DOC{n:06d}", .75, .9, .96)]
        audits[n] = {"_stamps": trust._stamps("", lines)}
    assert trust.validated_bates(audits, 3) == {n: f"DOC{n:06d}" for n in audits}


def test_demographics_are_not_standalone_field_candidates():
    audit = {}
    lines = [trust.Line("Lab | Patient: A. Sample | MRN: SYN-77001", .1, .9, .04),
             trust.Line("Patient: Sample  MRN: E00123456  Acct: A00998877", .1, .9, .94),
             trust.Line("DOC000471", .75, .9, .96)]
    assert trust._stamps("", lines, audit) == [("DOC000471", "bottom", .75, False)]
    assert not audit.get("reason_codes")
    assert not trust._stamps("", [trust.Line("MRN: SYN-77001", .55, .8, .04)], audit)
    assert audit["reason_codes"] == ["unconfirmed_bates"]


@pytest.mark.parametrize("gap", [14, 32])
def test_aligned_index_footer_is_retained_or_flagged(tmp_path, gap):
    def draw(page, n):
        for i in range(4):
            y = 698 + 14 * i
            page.insert_text((72, y), f"Record set {n}-{i}", fontsize=9)
            page.insert_text((450, y), f"DEF_{1000 + 50 * n + i:06d}", fontsize=9)
        page.insert_text((72, 740 + gap), "CONFIDENTIAL", fontsize=9)
        page.insert_text((450, 740 + gap), f"DEF_{n:06d}", fontsize=9)

    result = doc2md.convert(_document(tmp_path / "index.pdf", 4, draw))
    try:
        assert sum("table columns" in w for w in result.warnings) == 1
        for page in result.pages:
            if gap == 32:
                assert page.bates == [f"DEF_{page.number:06d}"]
                assert "unconfirmed_bates" not in page.reason_codes
            else:
                assert not page.bates and page.needs_review
                assert "unconfirmed_bates" in page.reason_codes
                assert any("outermost" in reason and "table" in reason for reason in page.reasons)
    finally:
        result.release()


@pytest.mark.parametrize("kind", ["digital", "scan"])
def test_two_matching_digit_misreads_do_not_displace_longer_run(tmp_path, monkeypatch, kind):
    if kind == "scan":
        _require_docling_models(monkeypatch)

    def draw(page, n):
        value = 170 + n if n in (5, 6) else 100 + n
        page.insert_text((450, 760), f"LMDS-{value:06d}", fontsize=12)

    path = _document(tmp_path / "misread.pdf", 10, draw, kind)
    result = doc2md.convert(path, execution=doc2md.Execution(workers=1, window_pages=5))
    try:
        if kind == "scan":
            assert all(p.engine == "docling" for p in result.pages)
        assert result.body.bates == {n: f"LMDS-{100 + n:06d}" for n in range(1, 11) if n not in (5, 6)}
        assert [p.number for p in result.pages if "unconfirmed_bates" in p.reason_codes] == [5, 6]
        assert all(p.needs_review and not p.bates for p in result.pages[4:6])
    finally:
        result.release()


@pytest.mark.parametrize("numbers, dropped", [
    ([900, 901, 101, 102, 103, 104, 105, 106], {1, 2}),
    ([101, 102, 103, 104, 175, 176, 177, 108, 109, 110], {5, 6, 7}),
    ([101, 102, 300, 301, 302, 103, 104, 105, 106], {3, 4, 5}),
])
def test_heaviest_increasing_sections(numbers, dropped):
    labels = {n: f"DEF_{v:06d}" for n, v in enumerate(numbers, 1)}
    assert consistent_bates(labels, len(numbers)) == {n: s for n, s in labels.items() if n not in dropped}


@pytest.mark.parametrize("layout", ["inline", "separate", "bare", "inset"])
def test_review_only_unique_values_on_unlabeled_pages_across_windows(tmp_path, layout):
    def draw(page, n):
        value = "E00123456" if n in (1, 4) else f"E001234{60 + 5 * n}"
        if layout == "inline":
            page.insert_text((380, 36), f"MRN: {value}")
        else:
            if layout == "separate":
                page.insert_text((390, 36), "MRN:")
            if layout == "inset":
                page.insert_text((72, 30), "Progress notes")
            page.insert_text((450, 82 if layout == "inset" else 36), value)
        if n in (2, 3):
            page.insert_text((450, 760), f"LMDS-{n:06d}")

    result = doc2md.convert(_document(tmp_path / "mrn.pdf", 5, draw),
                            execution=doc2md.Execution(workers=1, window_pages=2))
    try:
        assert result.body.bates == {2: "LMDS-000002", 3: "LMDS-000003"}
        assert [p.number for p in result.pages if "unconfirmed_bates" in p.reason_codes] == [5]
        assert result.pages[4].needs_review and result.pages[4].reasons
    finally:
        result.release()


def test_outermost_legend_breaks_continuing_table_even_if_numbers_align():
    lines = []
    for i, y in enumerate((.04, .06, .91, .93, .95)):
        description = "CONFIDENTIAL" if i == 4 else f"Office visit {i}"
        lines.extend([trust.Line(description, .1, .25, y), trust.Line(f"DEF_{100 + i:06d}", .7, .8, y)])
    audit = {}
    assert not trust._stamps("", lines, audit)
    assert audit["needs_review"] and "table reference" in audit["reasons"][0]
