# Golden gate

Every synthetic fixture in `synthetic.py` is generated at test time, converted,
and compared byte for byte with `cases/<fixture>/output.md`. No client document
is committed; the fixtures use invented text only.

Each `cases/<fixture>/expect.json` also asserts:

- `status`: `ok`, or `partial` when any page failed;
- `pages`: the status of every PDF page (`ok`, `blank` or `failed`);
- `warnings`: the exact warning list;
- `structure`: heading, list-item, table-row and page-marker counts;
- `min` / `max`: scorer thresholds (`recall`, `order`, `dup`, `replacement_chars`);
- `contains` / `absent`: literal strings;
- `error`: the exception class name, for fixtures that must fail.

`known_issues` records baseline defects the golden output deliberately keeps.
Phase 1 moves code without changing output; fixing these belongs to Phase 3.

OCR uses a deterministic fake engine (`FakeOcr`) so goldens do not depend on
the installed Tesseract version.

To accept an intended output change, run
`DOC2MD_UPDATE_GOLDEN=1 pytest tests/test_golden.py` and justify every changed
file in the pull request.
