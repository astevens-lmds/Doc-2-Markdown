"""``expect.json`` assertions for a converted document.

Keys (all optional):

``status``     "ok" or "partial"
``method``     extraction method, e.g. "pymupdf4llm"
``pages``      list of page statuses ("ok" / "blank" / "failed")
``warnings``   exact warning list
``has_warnings`` / ``never_warnings``  substrings that must / must not appear in a warning
``contains`` / ``absent``  literal strings in the Markdown
``structure``  exact counts from :func:`doc2md.lab.score.structure`
``min`` / ``max``  score thresholds (recall, order, dup, replacement_chars, ...)
``error``      exception class name (or doc2md error code) the conversion must raise

:func:`evaluate_detailed` returns failures as ``{"type", "index", "detail"}``.
``type`` and ``index`` (the assertion key and its position) are safe to print;
``detail`` can quote asserted text or file metadata and stays private.
"""
from __future__ import annotations

from . import score as scoring

# Every ``type`` a failure can have. ``doc2md lab score`` prints only these.
ASSERTION_TYPES = frozenset({
    "status", "method", "pages", "warnings", "has_warnings", "never_warnings", "contains", "absent",
    "structure", "min", "max", "error", "expect.json"})


def _fail(failures, kind, index, detail):
    failures.append({"type": kind, "index": index, "detail": detail})


def evaluate_detailed(expect: dict, *, markdown: str, statuses, warnings, status=None, method=None,
                      reference: str = "") -> list:
    """Failures of a converted document as ``{"type", "index", "detail"}`` dicts."""
    failures = []
    statuses, warnings = list(statuses), list(warnings)
    if "status" in expect:
        actual = status or ("partial" if "failed" in statuses else "ok")
        if actual != expect["status"]:
            _fail(failures, "status", 0, f"status {actual!r} != {expect['status']!r}")
    if "method" in expect and method is not None and method != expect["method"]:
        _fail(failures, "method", 0, f"method {method!r} != {expect['method']!r}")
    if "pages" in expect and statuses != expect["pages"]:
        _fail(failures, "pages", 0, f"pages {statuses} != {expect['pages']}")
    if "warnings" in expect and warnings != expect["warnings"]:
        _fail(failures, "warnings", 0, f"warnings {warnings} != {expect['warnings']}")
    for index, needle in enumerate(expect.get("has_warnings", [])):
        if not any(needle in w for w in warnings):
            _fail(failures, "has_warnings", index, f"no warning contains {needle!r}")
    for index, needle in enumerate(expect.get("never_warnings", [])):
        if any(needle in w for w in warnings):
            _fail(failures, "never_warnings", index, f"a warning contains {needle!r}")
    for index, needle in enumerate(expect.get("contains", [])):
        if needle not in markdown:
            _fail(failures, "contains", index, f"missing text {needle!r}")
    for index, needle in enumerate(expect.get("absent", [])):
        if needle in markdown:
            _fail(failures, "absent", index, f"unexpected text {needle!r}")
    scores = scoring.score(markdown, reference)
    for index, (key, value) in enumerate(expect.get("structure", {}).items()):
        if scores.get(key) != value:
            _fail(failures, "structure", index, f"structure {key} {scores.get(key)} != {value}")
    for index, (key, value) in enumerate(expect.get("min", {}).items()):
        if scores.get(key) is None or scores[key] < value:
            _fail(failures, "min", index, f"{key} {scores.get(key)} < {value}")
    for index, (key, value) in enumerate(expect.get("max", {}).items()):
        if scores.get(key) is None or scores[key] > value:
            _fail(failures, "max", index, f"{key} {scores.get(key)} > {value}")
    return failures


def evaluate(expect: dict, *, markdown: str, statuses, warnings, status=None, method=None,
             reference: str = "") -> list:
    """Return a list of human-readable failures; empty means the expectation holds."""
    return [f["detail"] for f in evaluate_detailed(
        expect, markdown=markdown, statuses=statuses, warnings=warnings, status=status,
        method=method, reference=reference)]


def evaluate_outcome(expect: dict, *, outcome: str, error=None, error_classes=(), markdown=None,
                     statuses=(), warnings=(), method=None, reference: str = "") -> list:
    """Evaluate ``expect`` against any outcome: ok, partial, error or crash.

    ``status`` and ``error`` are checked on every outcome. A failed conversion
    that the expectation did not predict is itself a failure, and so is a
    success where an error was expected.
    """
    if expect.get("_unreadable"):
        return [{"type": "expect.json", "index": 0, "detail": "expect.json unreadable or linked"}]
    failures = []
    expected_error = expect.get("error")
    if outcome in ("error", "crash"):
        if expected_error:
            if expected_error != error and expected_error not in error_classes:
                _fail(failures, "error", 0, f"error {error!r} != {expected_error!r}")
        else:
            _fail(failures, "error", 0, f"conversion failed ({error})")
        if "status" in expect and expect["status"] != outcome:
            _fail(failures, "status", 0, f"status {outcome!r} != {expect['status']!r}")
        return failures
    if expected_error:
        _fail(failures, "error", 0, f"expected error {expected_error!r}; conversion succeeded")
    return failures + evaluate_detailed(expect, markdown=markdown or "", statuses=statuses,
                                        warnings=warnings, status=outcome, method=method,
                                        reference=reference)
