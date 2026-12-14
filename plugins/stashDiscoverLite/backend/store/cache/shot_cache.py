"""The shot pool: scene galleries localized by the server.

A data18 still needs a Referer the browser cannot send; the frontend probe
sends the same URLs here when a reader's browser cannot reach them. The pool
has its own ledger (`shot_files`), folder (`assets/cache/shots/`) and budget
(`shotsCacheMb`), so a gallery fetch cannot evict covers, and clearing media
does not touch the image cache.
"""

import json

from ...services import images as image_service
from ...services import scrapers
from .. import fields
from .pool import Pool

SHOT_BATCH = 20
DEFAULT_CACHE_MB = 512
ERROR_TTL_MS = 3600 * 1000
# A full-size still (Kink's gallery PNGs, say) can be large; the cap matches
# the cover cache's own.
SHOT_MAX_BYTES = 16 * 1024 * 1024


POOL = Pool("shot_files", DEFAULT_CACHE_MB, content_type=True)


def localize(conn, payload, plugin_dir, urls):
    """Localize these shot URLs, one pool batch at a time.

    The caller resolved them. A gallery longer than one batch is walked here,
    so an op covers the whole scene the way `shots.fetch` already does, while
    each fetch batch stays at the pool's own size.
    """
    files = {}
    errors = {}
    evicted = 0
    chunks = [
        urls[start:start + SHOT_BATCH]
        for start in range(0, len(urls), SHOT_BATCH)
    ] or [[]]
    for chunk in chunks:
        got, failed, removed = POOL.localize(
            conn,
            plugin_dir,
            chunk,
            POOL.budget(payload),
            "cache/shots/",
            lambda url, headers: image_service.image_fetch(
                url, headers, SHOT_MAX_BYTES
            ),
            lambda url: scrapers.image_headers(plugin_dir, url),
            SHOT_BATCH,
            error_ttl_ms=ERROR_TTL_MS,
            force=payload.get("force") is True,
        )
        files.update(got)
        errors.update(failed)
        evicted += removed
    return {"files": files, "errors": errors, "evicted": evicted}


def ensure(conn, payload, plugin_dir):
    """`shots.cache`: the stills `shots.fetch` stored on one scene.

    The browser sends `(endpoint, scene_id)`, not URLs: the pool may only
    fetch what the scene row already names, so the op cannot be pointed at
    another host.
    """
    if not plugin_dir:
        return {"files": {}, "errors": {}, "evicted": 0}
    endpoint = fields.part(payload, "endpoint")
    scene_id = fields.text(payload, "scene_id").strip()
    row = conn.execute(
        "SELECT shots_json FROM scenes"
        " WHERE endpoint=? AND box_scene_id=?",
        (endpoint, scene_id),
    ).fetchone()
    try:
        urls = json.loads(row[0] or "[]") if row else []
    except ValueError:
        urls = []
    urls = [
        url
        for url in urls
        if isinstance(url, str) and url.startswith(("http://", "https://"))
    ]
    return localize(conn, payload, plugin_dir, urls)


def stats(conn, budget_mb=None):
    """The pool as the settings page draws it."""
    return POOL.stats(conn, budget_mb)


def clear(conn, plugin_dir):
    """Deletes every shot file and ledger row; returns the row count."""
    return POOL.clear(conn, plugin_dir)
