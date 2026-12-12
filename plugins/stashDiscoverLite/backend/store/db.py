"""The SQLite file and the connection settings it is opened with.

The database lives beside the plugin (`data/sdl.sqlite3`), so it is not part
of Stash's database and nothing here touches Stash's own tables.
"""

import os
import re
import sqlite3
import time


def now_ms():
    return int(time.time() * 1000)


def db_path(plugin_dir):
    """The database file, creating data/ on first use."""
    data_dir = os.path.join(plugin_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, "sdl.sqlite3")


def _regexp(pattern, value):
    """SQLite's `REGEXP`, for the filter dialog's two regex modifiers.

    SQLite ships no regexp by default, so `col REGEXP ?` would be an error
    rather than a filter. An invalid pattern matches nothing instead of
    failing the whole read — the reader typed it, and an empty result is a
    better answer than a broken list.
    """
    if value is None or pattern is None:
        return 0
    try:
        return 1 if re.search(pattern, str(value), re.IGNORECASE) else 0
    except re.error:
        return 0


def connect(path):
    """Open a connection configured for the plugin's concurrent processes.

    `synchronous=FULL` is deliberate: losing the last ignore click to a power
    cut would defeat the point of moving it off the browser.

    `uri=True` is for the read-only ATTACH of Stash's own database (see
    `ops/owned.py`): `file:...?mode=ro` is only treated as a URI when the
    connection has URI processing enabled. Our own path has no `file:`
    prefix, so it is opened as a plain filename exactly as before.
    """
    conn = sqlite3.connect(path, timeout=60.0, uri=True)
    # Rows read by column name: a projection's order stops being part of the
    # contract, and a caller can add a column without renumbering the rest.
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=FULL")
    conn.create_function("regexp", 2, _regexp, deterministic=True)
    return conn
