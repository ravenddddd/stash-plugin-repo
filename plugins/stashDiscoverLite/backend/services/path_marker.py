"""Marker files for the cross-container path probes.

Writing a uniquely named file where Stash can see it and reading it back from
the other service proves the two names reach the same directory; matching path
strings alone do not.
"""

import os
import time
import uuid

PREFIX = "sdl-probe-"


def write(directory):
    """Write a new marker in `directory`; returns its path."""
    path = os.path.join(directory, PREFIX + uuid.uuid4().hex[:10] + ".txt")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("stashDiscoverLite path probe\n")
    return path


def remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def name(path):
    return str(path or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def probe(
    directory, list_names, attempts=1, pause_seconds=0.0, sleep=time.sleep
):
    """Whether `list_names()` sees a marker written in `directory`.

    Returns `(visible, marker, write_error)`. A write error comes back with
    its text; listing errors are retried and then propagate. The marker is
    removed on every path.
    """
    try:
        target = write(directory)
    except OSError as exc:
        return False, "", str(exc)[:200]
    marker = name(target)
    try:
        for attempt in range(attempts):
            try:
                return marker in list_names(), marker, ""
            except Exception:  # noqa: BLE001 - a slow mount may need a retry
                if attempt + 1 >= attempts:
                    raise
                if pause_seconds:
                    sleep(pause_seconds)
    finally:
        remove(target)
