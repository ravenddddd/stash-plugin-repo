"""The image cache ledger: which URL has a file, and what to evict.

Covers, performer photos and studio logos are written under assets/cache and
served by
Stash's own plugin-asset route, so the browser never requests the box CDN.
Files are content-addressed by source URL; this module keeps the ledger that
the budget, the failure backoff and the reconcile sweep work from.
"""

import json

from ...core import values
from ...services import images as image_service
from ...services import scrapers
from .. import db, fields
from .pool import IMAGE_DIR, Pool, present_paths

IMAGE_BATCH = 6
# The cap is a plugin setting (`imageCacheMb`); this is the default when the
# caller does not pass one.
DEFAULT_CACHE_MB = 512
IMAGE_ERROR_TTL_MS = 3600 * 1000


POOL = Pool("image_files", DEFAULT_CACHE_MB, content_type=True)


_MISSING_SQL = """
    SELECT cover_url
    FROM (
        SELECT s.cover_url AS cover_url
        FROM scenes s
        WHERE s.cover_url != ''
          AND NOT EXISTS (
            SELECT 1 FROM image_files f
            WHERE f.source_url = s.cover_url
              AND (f.status = 'ok' OR f.fetched_at > ?)
        )
        UNION
        SELECT bp.image AS cover_url
        FROM box_performers bp
        WHERE bp.image != ''
          AND NOT EXISTS (
            SELECT 1 FROM image_files f
            WHERE f.source_url = bp.image
              AND (f.status = 'ok' OR f.fetched_at > ?)
        )
        UNION
        SELECT bs.image AS cover_url
        FROM box_studios bs
        WHERE bs.image != ''
          AND NOT EXISTS (
            SELECT 1 FROM image_files f
            WHERE f.source_url = bs.image
              AND (f.status = 'ok' OR f.fetched_at > ?)
        )
    )
"""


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
    """Distinct catalog URLs with no cached file or recent failure.

    Counting with one set difference avoids the UNION's temporary sort over
    every catalog URL and the per-row ledger probes.
    """
    cached = {
        row[0]
        for row in conn.execute(
            "SELECT source_url FROM image_files"
            " WHERE status = 'ok' OR fetched_at > ?",
            (now - IMAGE_ERROR_TTL_MS,),
        )
    }
    urls = set()
    for sql in (
        "SELECT cover_url FROM scenes WHERE cover_url != ''",
        "SELECT image FROM box_performers WHERE image != ''",
        "SELECT image FROM box_studios WHERE image != ''",
    ):
        urls.update(row[0] for row in conn.execute(sql))
    return len(urls - cached)


def missing_count(conn, now=None):
    """How many catalog URLs have no cached file (the prefetch backlog)."""
    return _missing_count(conn, db.now_ms() if now is None else now)


# Where each row kind's image lives. The scene `image` and site `icon` kinds
# are the exception: their URL must already be in the row's stored list.
_ROW_KINDS = {
    "cover": ("scenes", "box_scene_id", "cover_url"),
    "performer": ("box_performers", "box_performer_id", "image"),
    "studio": ("box_studios", "box_studio_id", "image"),
}


def _limit(payload):
    return min(values.positive_int(payload.get("limit"), IMAGE_BATCH), 20)


def _item_url(conn, item, cache):
    """The stored URL one item names, or "" when the store names none.

    `cache` holds the scene JSON columns read for this batch, so a row that
    contributes several images is parsed once.
    """
    if not isinstance(item, dict):
        return ""
    kind = str(item.get("kind") or "").strip().lower()
    endpoint = str(item.get("endpoint") or "").strip().lower()
    box_id = str(item.get("id") or "").strip()
    if not endpoint or not box_id:
        return ""
    row_kind = _ROW_KINDS.get(kind)
    if row_kind is not None:
        table, id_column, column = row_kind
        row = conn.execute(
            "SELECT {} FROM {} WHERE endpoint=? AND {}=?".format(
                column, table, id_column
            ),
            (endpoint, box_id),
        ).fetchone()
        # A source may store a relative image; the browser needs the host,
        # and the endpoint names it.
        return (fields.image_url(row[0], endpoint) or "") if row else ""
    if kind not in ("image", "icon"):
        return ""
    url = str(item.get("url") or "").strip()
    if not url:
        return ""
    column = "images_json" if kind == "image" else "urls_json"
    key = (endpoint, box_id, column)
    if key not in cache:
        row = conn.execute(
            "SELECT {} FROM scenes WHERE endpoint=? AND box_scene_id=?".format(
                column
            ),
            (endpoint, box_id),
        ).fetchone()
        try:
            cache[key] = json.loads(row[0] or "[]") if row else []
        except ValueError:
            cache[key] = []
    entries = cache[key]
    if kind == "image":
        stored = {str(entry) for entry in entries if isinstance(entry, str)}
    else:
        stored = {
            str(entry.get("icon") or "")
            for entry in fields.url_list(entries)
        }
    return url if url in stored else ""


def _item_urls(conn, payload, limit):
    """The stored URLs a batch of items names, deduplicated and in order."""
    items = payload.get("items")
    items = items if isinstance(items, list) else []
    urls = []
    seen = set()
    cache = {}
    for item in items[:limit]:
        url = _item_url(conn, item, cache)
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


def localize(conn, payload, plugin_dir, urls, limit):
    """Fetch these URLs into the image pool; the caller resolved them."""
    files, errors, evicted = POOL.localize(
        conn,
        plugin_dir,
        urls,
        POOL.budget(payload),
        IMAGE_DIR,
        lambda url, headers: image_service.image_fetch(url, headers),
        lambda url: scrapers.image_headers(plugin_dir or "", url),
        limit,
        error_ttl_ms=IMAGE_ERROR_TTL_MS,
    )
    return {"files": files, "errors": errors, "evicted": evicted}


def ensure(conn, payload, plugin_dir):
    """`image.ensure`: localize the images a batch of catalog rows names.

    The browser sends rows, not URLs: a cover, a performer's portrait, a
    studio's logo, or a scene's stored image and site icon. The URL is read
    back from the store, so a caller with Stash access cannot point the
    fetch at a host the plugin does not already know.
    """
    # The reader switched the cache off: nothing may be written, even if a
    # caller missed the page's own check. Existing files keep being served by
    # the ledger; clearing them is a separate, explicit action.
    if payload.get("enabled") is False:
        return {"files": {}, "errors": {}, "evicted": 0, "disabled": True}
    limit = _limit(payload)
    missing_mode = payload.get("missing") is True
    if missing_mode:
        urls = _missing_urls(conn, limit, db.now_ms())
        result = localize(conn, payload, plugin_dir, urls, limit)
        result["remaining"] = _missing_count(conn, db.now_ms())
        return result
    return localize(
        conn, payload, plugin_dir, _item_urls(conn, payload, limit), limit
    )


def reconcile(conn, _payload=None, plugin_dir=None):
    """Drop ledger rows whose file is gone and files nothing references.

    The liveness check is the same one a read uses (`present_paths`), so a
    large cache is one directory scan rather than one stat per row. The dead
    rows are collected and removed in one batch, committed before the sweep,
    which is filesystem work and needs no lock. Every Sync starts with this.
    """
    root = image_service.asset_root(plugin_dir)
    rows = conn.execute(
        "SELECT source_url, rel_path FROM image_files WHERE status='ok'"
    ).fetchall()
    live = present_paths(root, [rel_path for _url, rel_path in rows])
    dead = [
        url
        for url, rel_path in rows
        if not rel_path or rel_path not in live
    ]
    if dead:
        conn.executemany(
            "DELETE FROM image_files WHERE source_url=?",
            [(url,) for url in dead],
        )
        conn.commit()
    removed_files = POOL.sweep(conn, plugin_dir, IMAGE_DIR)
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
