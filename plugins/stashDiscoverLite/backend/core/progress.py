"""Stash's task progress markers, written to stderr.

Stash reads a line beginning with the marker and updates the job's progress
(`\x01p\x02<0..1>`) or its message (`\x01i\x02`). The format lives here so
the task modules share one copy; a failed write must never take a task down.
"""

import sys


def progress(fraction):
    try:
        sys.stderr.write(
            "\x01p\x02{}\n".format(round(max(0.0, min(1.0, fraction)), 3))
        )
        sys.stderr.flush()
    except Exception:
        pass


def message(text):
    try:
        sys.stderr.write("\x01i\x02{}\n".format(text))
        sys.stderr.flush()
    except Exception:
        pass
