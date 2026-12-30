"""Database maintenance for the settings page.

Two questions and one operation. The questions are what the file holds
(size, pages, whether SQLite still considers it sound) and whether the
volume has room to reclaim the free pages. The
operation is `VACUUM` (reclaim the space deleted rows left) — the only one
that needs a button: analyze now runs after the sync's bulk write, and WAL
checkpoints are SQLite's own job.

`db.clear` is the destructive half: the image cache, one source's catalog, or
everything. The request log has no time-based retention and no clear target
(`store/requests.py`): it is kept for as long as the database. Deleting rows
does not shrink the file, so the page offers VACUUM beside them; and a reader
record (`decisions`) is never part of a catalog clear — those keys survive a
re-sync and losing them is losing the reader's work.
"""

import json
import os
import shutil
import sqlite3

from ..core import db_lock
from ..store import db, schema, sync_state
from ..store.cache import images, shot_cache, trailers
from . import busy, daemons

# A catalog clear takes the rows a source's lists are built from, and the
# stored answer to its searches: a window left behind would point at scene
# rows that no longer exist and keep serving its old total. Profiles
# (`box_performers` and friends) are kept: they cost a source request to fetch
# and are not part of the catalog's row count.
CATALOG_TABLES = (
    "scenes",
    "scene_performers",
    "scene_tags",
    "trend",
    "stream_state",
    "search_windows",
    "search_window_rows",
)
DB_CHECK_KEY = "db:quick_check"
# `quick_check` reads the whole file, so a result stays fresh this long. The
# page's refresh control asks for a forced check.
CHECK_TTL_MS = 24 * 60 * 60 * 1000


def _bytes(path):
    try:
        return int(os.path.getsize(path))
    except OSError:
        return 0


def _run_quick_check(conn):
    return [
        str(row[0])
        for row in conn.execute("PRAGMA quick_check").fetchall()
    ]


def _cached_check(conn, now):
    try:
        fresh = sync_state.fresh_value(conn, DB_CHECK_KEY, CHECK_TTL_MS, now)
    except sqlite3.Error:
        return None
    if fresh is None:
        return None
    try:
        check = json.loads(fresh[1])
    except ValueError:
        return None
    return [str(item) for item in check] if isinstance(check, list) else None


def _quick_check(conn, force, now):
    cached = _cached_check(conn, now)
    if not force and cached is not None:
        return cached
    check = _run_quick_check(conn)
    try:
        if not conn.in_transaction and cached != check:
            sync_state.set_value(
                conn, DB_CHECK_KEY, json.dumps(check), now
            )
    except sqlite3.Error:
        pass
    return check


def stats(conn, payload, _plugin_dir=None):
    """`db.stats` — the file, its pages and its health."""
    payload = payload if isinstance(payload, dict) else {}
    path = db.db_path(_plugin_dir)
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
    free_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
    journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0] or "")
    check = _quick_check(conn, payload.get("force") is True, db.now_ms())
    # The file's own migration mark, not the code's constant: a database whose
    # `user_version` lags means an upgrade did not finish, and `quick_check`
    # would still call it sound.
    version = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
    disk_free = 0
    try:
        disk_free = int(shutil.disk_usage(_plugin_dir).free)
    except OSError:
        pass
    return {
        "file_bytes": _bytes(path),
        "wal_bytes": _bytes(path + "-wal"),
        "page_count": page_count,
        # Deleted rows free pages inside the file; only VACUUM returns them to
        # the filesystem. Both numbers are shown so the gain is predictable.
        "free_bytes": free_pages * page_size,
        "journal_mode": journal,
        "quick_check": check,
        "healthy": check == ["ok"],
        "schema_version": version,
        "schema_expected": schema.SCHEMA_VERSION,
        "schema_ok": version == schema.SCHEMA_VERSION and schema.complete(conn),
        "disk_free_bytes": disk_free,
    }


def maintenance(conn, payload, plugin_dir=None, stash=None):
    """`db.maintenance` — compact the database file."""
    payload = payload if isinstance(payload, dict) else {}
    action = str(payload.get("action") or "").strip().lower()
    path = db.db_path(plugin_dir)
    before = _bytes(path)

    # The page offers one action: compaction. Planner statistics follow the
    # writes themselves (Sync/Scan ANALYZE at the end, store writes optimize
    # on close) and WAL checkpoints are SQLite's own job, so neither needs a
    # button.
    if action != "vacuum":
        raise ValueError("unknown maintenance action: {}".format(action))
    with db_lock.held(plugin_dir):
        with daemons.stopped(conn, plugin_dir, stash=stash):
            busy.require_idle(stash)
            # VACUUM refuses to run inside a transaction; the connection may
            # hold one from an earlier write on this op. The rebuild travels
            # through the write-ahead log; folding it back before measuring
            # makes the returned sizes the ones on disk rather than numbers
            # waiting for a checkpoint.
            conn.commit()
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
    return {
        "action": action,
        "before_bytes": before,
        "after_bytes": _bytes(path),
        "wal_bytes": _bytes(path + "-wal"),
    }


def _remove_cache_files(plugin_dir):
    """Delete the cached image files under `assets/cache/`; returns a count."""
    if not plugin_dir:
        return 0
    root = os.path.join(plugin_dir, "assets", "cache")
    removed = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            try:
                os.remove(os.path.join(dirpath, name))
                removed += 1
            except OSError:
                pass
    return removed


def _clear_rows(conn, what, payload, plugin_dir):
    if what == "images":
        return images.clear(conn, plugin_dir)
    if what == "shots":
        return shot_cache.clear(conn, plugin_dir)
    if what == "trailers":
        return trailers.clear(conn, plugin_dir)
    if what == "catalog":
        removed = 0
        endpoint = str(payload.get("endpoint") or "").strip().lower()
        for table in CATALOG_TABLES:
            if endpoint:
                cursor = conn.execute(
                    "DELETE FROM {} WHERE endpoint = ?".format(table),
                    (endpoint,),
                )
            else:
                cursor = conn.execute("DELETE FROM {}".format(table))
            removed += max(0, cursor.rowcount)
        # The source's recent clocks would otherwise say the feed is fresh
        # right after its catalog was emptied; the next Sync would skip it.
        # The global `last` and the heartbeats stay.
        clock = "recent:{}:%".format(endpoint) if endpoint else "recent:%"
        conn.execute("DELETE FROM sync_state WHERE key LIKE ?", (clock,))
        conn.commit()
        return removed
    if what == "all":
        schema.reset(conn)
        _remove_cache_files(plugin_dir)
        return -1
    return 0


def clear(conn, payload, plugin_dir=None, stash=None):
    """`db.clear` — the destructive operations, each with its own scope.

    `all` needs the confirmation word, because it drops the reader's decisions
    too — the one thing here that cannot be fetched again. Catalog and full
    clears stop the resident workers and refuse a running crawl; the cache
    clears only take the marker and read the queue.
    """
    payload = payload if isinstance(payload, dict) else {}
    what = str(payload.get("what") or "").strip().lower()
    if what not in ("images", "shots", "trailers", "catalog", "all"):
        raise ValueError("unknown clear target: {}".format(what))
    if what == "all" and str(payload.get("confirm") or "").strip() != "RESET":
        raise ValueError("a full reset needs the confirmation word")

    with db_lock.held(plugin_dir):
        if what == "all":
            # A full reset drops every table; the workers must be down.
            with daemons.stopped(conn, plugin_dir, stash=stash):
                busy.require_idle(stash)
                removed = _clear_rows(conn, what, payload, plugin_dir)
        else:
            # A catalog or cache clear touches tables the workers do not
            # write; the marker and the queue check are enough.
            busy.require_idle(stash)
            removed = _clear_rows(conn, what, payload, plugin_dir)

    return {"what": what, "removed": removed}
