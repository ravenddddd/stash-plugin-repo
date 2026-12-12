"""The shot pool: scene galleries localized by the server.

A data18 still needs a Referer the browser cannot send; the frontend probe
sends the same URLs here when a reader's browser cannot reach them. The pool
has its own ledger (`shot_files`), folder (`assets/cache/shots/`) and budget
(`shotsCacheMb`), so a gallery fetch cannot evict covers, and clearing media
does not touch the image cache.
"""

from ...services import images as image_service
from ...services import scrapers
from .pool import Pool

SHOT_BATCH = 20
DEFAULT_CACHE_MB = 512
ERROR_TTL_MS = 3600 * 1000
# A full-size still (Kink's gallery PNGs, say) can be large; the cap matches
# the cover cache's own.
SHOT_MAX_BYTES = 16 * 1024 * 1024


POOL = Pool("shot_files", DEFAULT_CACHE_MB, content_type=True)


def ensure(conn, payload, plugin_dir):
    """Localizes the URLs; the answer is `{files, errors, evicted}`."""
    if not plugin_dir:
        return {"files": {}, "errors": {}, "evicted": 0}
    urls = payload.get("urls")
    urls = urls if isinstance(urls, list) else []
    limit = payload.get("limit")
    if not isinstance(limit, int) or limit <= 0:
        limit = SHOT_BATCH
    limit = min(limit, 20)
    files, errors, evicted = POOL.localize(
        conn,
        plugin_dir,
        urls,
        POOL.budget(payload),
        "cache/shots/",
        lambda url, headers: image_service.image_fetch(
            url, headers, SHOT_MAX_BYTES
        ),
        lambda url: scrapers.image_headers(plugin_dir, url),
        limit,
        error_ttl_ms=ERROR_TTL_MS,
        force=payload.get("force") is True,
    )
    return {"files": files, "errors": errors, "evicted": evicted}


def stats(conn, budget_mb=None):
    """The pool as the settings page draws it."""
    return POOL.stats(conn, budget_mb)


def clear(conn, plugin_dir):
    """Deletes every shot file and ledger row; returns the row count."""
    return POOL.clear(conn, plugin_dir)
