"""The image cache ledger: which URL has a file, and what to evict.

Covers, performer photos and studio logos are written under assets/cache and
served by
Stash's own plugin-asset route, so the browser never requests the box CDN.
Files are content-addressed by source URL; this module keeps the ledger that
the budget, the failure backoff and the reconcile sweep work from.
"""

import os

from ...services import images as image_service
from ...services import scrapers
from .. import db
from .pool import Pool

IMAGE_BATCH = 6
# The cap is a plugin setting (`imageCacheMb`); this is the default when the
# caller does not pass one.
DEFAULT_CACHE_MB = 512
IMAGE_ERROR_TTL_MS = 3600 * 1000


POOL = Pool("image_files", DEFAULT_CACHE_MB, content_type=True)


_MISSING_SQL = (
    "SELECT cover_url FROM ("
    " SELECT s.cover_url AS cover_url FROM scenes s"
    " WHERE s.cover_url != '' AND NOT EXISTS ("
    "   SELECT 1 FROM image_files f WHERE f.source_url = s.cover_url"
    "   AND (f.status = 'ok' OR f.fetched_at > ?))"
    " UNION"
    " SELECT bp.image AS cover_url FROM box_performers bp"
    " WHERE bp.image != '' AND NOT EXISTS ("
    "   SELECT 1 FROM image_files f WHERE f.source_url = bp.image"
    "   AND (f.status = 'ok' OR f.fetched_at > ?))"
    " UNION"
    " SELECT bs.image AS cover_url FROM box_studios bs"
    " WHERE bs.image != '' AND NOT EXISTS ("
    "   SELECT 1 FROM image_files f WHERE f.source_url = bs.image"
    "   AND (f.status = 'ok' OR f.fetched_at > ?))"
    ")"
)


def _missing_urls(conn, limit, now):
    """URLs with no file and no recent failure, capped at `limit`."""
    rows = conn.execute(
        _MISSING_SQL + " LIMIT ?",
        (
            now - IMAGE_ERROR_TTL_MS,
            now - IMAGE_ERROR_TTL_MS,
            now - IMAGE_ERROR_TTL_MS,
            limit,
        ),
    ).fetchall()
    return [row[0] for row in rows if row[0]]


def _missing_count(conn, now):
    row = conn.execute(
        "SELECT COUNT(*) FROM (" + _MISSING_SQL + ")",
        (
            now - IMAGE_ERROR_TTL_MS,
            now - IMAGE_ERROR_TTL_MS,
            now - IMAGE_ERROR_TTL_MS,
        ),
    ).fetchone()
    return row[0] or 0


def missing_count(conn, now=None):
    """How many catalog URLs have no cached file (the prefetch backlog)."""
    return _missing_count(conn, db.now_ms() if now is None else now)


def ensure(conn, payload, plugin_dir):
    # The reader switched the cache off: nothing may be written, even if a
    # caller missed the page's own check. Existing files keep being served by
    # the ledger; clearing them is a separate, explicit action.
    if payload.get("enabled") is False:
        return {"files": {}, "errors": {}, "evicted": 0, "disabled": True}
    urls = payload.get("urls")
    urls = urls if isinstance(urls, list) else []
    missing_mode = payload.get("missing") is True
    limit = payload.get("limit")
    if not isinstance(limit, int) or limit <= 0:
        limit = IMAGE_BATCH
    limit = min(limit, 20)
    if missing_mode:
        urls = _missing_urls(conn, limit, db.now_ms())
    files, errors, evicted = POOL.localize(
        conn,
        plugin_dir,
        urls,
        POOL.budget(payload),
        "cache/",
        lambda url, headers: image_service.image_fetch(url, headers),
        lambda url: scrapers.image_headers(plugin_dir or "", url),
        limit,
        error_ttl_ms=IMAGE_ERROR_TTL_MS,
    )
    result = {"files": files, "errors": errors, "evicted": evicted}
    if missing_mode:
        result["remaining"] = _missing_count(conn, db.now_ms())
    return result


def reconcile(conn, _payload=None, plugin_dir=None):
    """Drop ledger rows whose file is gone and files nothing references.

    The stat scan runs without a write transaction: a `DELETE` on the first
    dead row would otherwise open one and hold the database's write lock
    through every remaining `exists()`. The dead rows are collected and
    removed in one batch, committed before the sweep, which is filesystem
    work and needs no lock. Every Sync starts with this call.
    """
    root = image_service.asset_root(plugin_dir)
    dead = []
    for url, rel_path in conn.execute(
        "SELECT source_url, rel_path FROM image_files WHERE status='ok'"
    ).fetchall():
        if not rel_path or not os.path.exists(os.path.join(root, rel_path)):
            dead.append(url)
    if dead:
        conn.executemany(
            "DELETE FROM image_files WHERE source_url=?",
            [(url,) for url in dead],
        )
        conn.commit()
    removed_files = POOL.sweep(conn, plugin_dir, "cache/")
    return {"rows": len(dead), "files": removed_files}


def stats(conn, budget_mb=None):
    """The ledger as the settings page draws it (the shared pool fields)."""
    return POOL.stats(conn, budget_mb)


def by_status(conn):
    """Per-status counts and bytes, for the image card's extra column."""
    return POOL.by_status(conn)


def clear(conn, plugin_dir):
    """Deletes the ledger's files and rows; returns the row count."""
    return POOL.clear(conn, plugin_dir)
