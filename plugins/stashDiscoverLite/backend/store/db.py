"""The SQLite file and the connection settings it is opened with.

The database lives beside the plugin (`data/sdl.sqlite3`), so it is not part
of Stash's database and nothing here touches Stash's own tables.
"""

import os
import sqlite3
import time
from contextlib import contextmanager

from ..core import regex


def now_ms():
    return int(time.time() * 1000)


@contextmanager
def read_snapshot(conn):
    """Run a read block against one SQLite snapshot, without a write lock.

    In WAL mode a deferred read transaction pins the snapshot for every SELECT
    inside it while other writers still commit. A connection already in a
    transaction (a caller's write or an outer snapshot) is left untouched.
    """
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.rollback()


_POSIX = os.name == "posix"


def private(path, mode=0o600):
    """Best-effort owner-only permissions on POSIX; other systems no-op."""
    if not _POSIX:
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def db_path(plugin_dir):
    """The database file, creating data/ on first use."""
    data_dir = os.path.join(plugin_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    private(data_dir, 0o700)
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
    return 1 if regex.search(pattern, str(value), ignore_case=True) is True else 0


# The page-cache budget for a connection that reads the catalog. SQLite's 2 MB
# default thrashes on the random pages a page write touches (each scene's row,
# its link rows and their indexes); 64 MB keeps that working set in memory.
DEFAULT_CACHE_MB = 64
# The budget for a connection that only touches the small pacer, result or
# request-log tables, so several processes do not multiply the catalog budget.
SMALL_CACHE_MB = 2


def connect(path, page_cache_mb=DEFAULT_CACHE_MB):
    """Open a connection configured for the plugin's concurrent processes.

    `synchronous=NORMAL` is WAL's own setting: a commit survives this plugin's
    process dying, while the commits since the last checkpoint may be lost if
    the host itself dies. `FULL` fsyncs every commit, and the store writes
    several commits per source page; measured on the NAS, one such fsync costs
    more than the page's own statements. The reader accepted the host-crash
    window: a decision is the only row that cannot be re-read from the source.
    `OFF` stays unset, so a process crash cannot corrupt the file.

    `uri=True` is for the read-only ATTACH of Stash's own database (see
    `ops/owned.py`): `file:...?mode=ro` is only treated as a URI when the
    connection has URI processing enabled. Our own path has no `file:`
    prefix, so it is opened as a plain filename exactly as before.

    `page_cache_mb` is this connection's SQLite page-cache budget (lazily
    filled; an upper bound). The catalog working set needs the default;
    connections that only touch the tiny pacer, result or request-log tables
    take `SMALL_CACHE_MB`.
    """
    conn = sqlite3.connect(path, timeout=60.0, uri=True)
    private(path)
    # Rows read by column name: a projection's order stops being part of the
    # contract, and a caller can add a column without renumbering the rest.
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA cache_size=-{}".format(page_cache_mb * 1024))
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.create_function("regexp", 2, _regexp, deterministic=True)
    return conn
