"""The regex filter modifiers' shared rules.

The filter dialog's two regex modifiers run in two places: SQLite's REGEXP
function (`store/db.py`) and the performer criteria in Python
(`store/performer_criteria.py`). Both accept a reader-typed pattern, so both
use this module for the length limit and for what an unusable pattern is.
Time is bounded a layer up: a request carrying a regex criterion runs in a
child process under a deadline (`entry/bounded.py`).
"""

MAX_PATTERN_CHARS = 512
MODIFIERS = ("MATCHES_REGEX", "NOT_MATCHES_REGEX")


def search(pattern, text, ignore_case=False):
    """`pattern` against `text` (a string): True or False, or None when unusable.

    A pattern that is not text, longer than `MAX_PATTERN_CHARS`, or rejected
    by `re` is unusable; the caller decides whether that matches nothing
    (scene criteria) or lets the row through (performer criteria).
    """
    if not isinstance(pattern, str) or len(pattern) > MAX_PATTERN_CHARS:
        return None
    # Imported here so loading this module to check payload criteria
    # (`wanted`) does not pay for the regex engine on every entry.
    import re

    flags = re.IGNORECASE if ignore_case else 0
    try:
        return re.search(pattern, text, flags) is not None
    except re.error:
        return None


def wanted(payload):
    """Whether the payload's criteria name a regex modifier."""
    if not isinstance(payload, dict):
        return False
    return _wanted(payload.get("criteria"))


def _wanted(value):
    if isinstance(value, dict):
        modifier = str(value.get("modifier") or "").upper()
        if modifier in MODIFIERS:
            return True
        return any(_wanted(item) for item in value.values())
    if isinstance(value, list):
        return any(_wanted(item) for item in value)
    return False
