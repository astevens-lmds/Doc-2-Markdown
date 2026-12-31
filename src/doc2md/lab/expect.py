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
``error``      exception class name the conversion must raise (checked by callers)
"""
from __future__ import annotations

from . import score as scoring


def evaluate(expect: dict, *, markdown: str, statuses, warnings, status=None, method=None,
             reference: str = "") -> list:
    """Return a list of human-readable failures; empty means the expectation holds."""
    failures = []
    statuses, warnings = list(statuses), list(warnings)
    if "status" in expect:
        actual = status or ("partial" if "failed" in statuses else "ok")
        if actual != expect["status"]:
            failures.append(f"status {actual!r} != {expect['status']!r}")
    if "method" in expect and method is not None and method != expect["method"]:
        failures.append(f"method {method!r} != {expect['method']!r}")
    if "pages" in expect and statuses != expect["pages"]:
        failures.append(f"pages {statuses} != {expect['pages']}")
    if "warnings" in expect and warnings != expect["warnings"]:
        failures.append(f"warnings {warnings} != {expect['warnings']}")
    for needle in expect.get("has_warnings", []):
        if not any(needle in w for w in warnings):
            failures.append(f"no warning contains {needle!r}")
    for needle in expect.get("never_warnings", []):
        if any(needle in w for w in warnings):
            failures.append(f"a warning contains {needle!r}")
    for needle in expect.get("contains", []):
        if needle not in markdown:
            failures.append(f"missing text {needle!r}")
    for needle in expect.get("absent", []):
        if needle in markdown:
            failures.append(f"unexpected text {needle!r}")
    scores = scoring.score(markdown, reference)
    for key, value in expect.get("structure", {}).items():
        if scores.get(key) != value:
            failures.append(f"structure {key} {scores.get(key)} != {value}")
    for key, value in expect.get("min", {}).items():
        if scores.get(key) is None or scores[key] < value:
            failures.append(f"{key} {scores.get(key)} < {value}")
    for key, value in expect.get("max", {}).items():
        if scores.get(key) is None or scores[key] > value:
            failures.append(f"{key} {scores.get(key)} > {value}")
    return failures
