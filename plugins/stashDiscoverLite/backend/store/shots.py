"""Screenshot URLs and the preview trailer for one scene, cached on its row.

"ok" and "nosource" live for 30 days, "none"/errors for one day; a `force`
request bypasses the cache. "nosource" means no rule matched a link on the
scene, so there is nothing to retry until the URL list changes
(`catalog.write._upsert_scene` clears it when a link appears).

The sources are the rule files under `assets/scrapers` (r18.dev and data18.com
today). A rule may provide shots, a trailer, or both; the ordered list decides
which is tried first. The discovered trailer URL and the rule's cache policy
are stored on the row, so a cached read does not ask the sources again.

A rule with `cache: always` says the browser cannot load its media (the data18
image CDN needs a data18 Referer), so those images are downloaded through the
image cache and served from the plugin's own asset route.
"""

import json

from .. import PLUGIN_ID
from ..core.errors import PluginError
from ..services import scrapers
from . import db, fields
from .cache import shot_cache, trailers

SHOTS_TTL_MS = 30 * 24 * 3600 * 1000
SHOTS_MISS_TTL_MS = 24 * 3600 * 1000


def _write(conn, endpoint, scene_id, urls, status, now, trailer_url="", cache=""):
    with conn:
        conn.execute(
            "UPDATE scenes SET shots_json=?, shots_at=?, shots_status=?,"
            " trailer_url=?, shots_cache=?"
            " WHERE endpoint=? AND box_scene_id=?",
            (
                json.dumps(urls, ensure_ascii=False),
                now,
                status,
                trailer_url,
                cache,
                endpoint,
                scene_id,
            ),
        )


def _write_trailer(conn, endpoint, scene_id, url):
    """Record a URL discovered after the shots were cached."""
    if not url:
        return
    with conn:
        conn.execute(
            "UPDATE scenes SET trailer_url=? WHERE endpoint=? AND box_scene_id=?",
            (url, endpoint, scene_id),
        )


def _needs_cache(policy):
    """Whether the current route asks the shot pool to localize."""
    return policy == "always" or scrapers.shots_route() in (
        "cache",
        "prefer-cache",
    )


def _closed_for_route(policy):
    """A gallery only the cache can serve, under a direct-only route.

    A rule with `cache: always` says the page cannot load its media at all
    (data18's CDN wants a Referer the browser cannot send). With the reader's
    route set to direct-only there is no route left for it, so its shots are
    withheld rather than quietly coming from the cache the reader refused.
    """
    return scrapers.route_closed(policy)


def _route_for(policy, urls):
    """The route the page should use for the URLs it received."""
    route = scrapers.shots_route()
    if policy == "always":
        return "cache"
    if route == "direct":
        return "direct"
    if route == "prefer-direct":
        return "auto"
    # Cache-first: a source URL left after a failed download means the
    # browser gets its chance as the fallback.
    if route == "prefer-cache" and any(
        isinstance(url, str) and url.startswith("http") for url in urls
    ):
        return "auto"
    return "cache"


def _local_urls(conn, payload, plugin_dir, urls, cache, fallback=False):
    """Localize the shots when the route asks the shot pool to."""
    if not _needs_cache(cache) or not plugin_dir:
        return urls
    sources = [
        url
        for url in urls
        if isinstance(url, str) and url.startswith("http")
    ]
    if not sources:
        return urls
    files = {}
    try:
        result = shot_cache.localize(
            conn,
            {"cache_mb": payload.get("shots_cache_mb")},
            plugin_dir,
            sources,
        )
        files.update(result.get("files") or {})
    except Exception:
        # A failed cache write must not blank the modal: fall back to the
        # source URLs (the browser may still refuse them).
        return urls
    out = []
    for url in urls:
        rel_path = files.get(url) if isinstance(url, str) else None
        if rel_path:
            out.append("/plugin/{}/assets/{}".format(PLUGIN_ID, rel_path))
        elif not isinstance(url, str) or not url.startswith("http"):
            out.append(url)
        elif fallback:
            # Cache-first, download failed: the page may still load the source
            # if this browser can reach it.
            out.append(url)
    return out


def fetch(conn, payload, plugin_dir=None, stash=None):
    endpoint = fields.part(payload, "endpoint")
    scene_id = fields.text(payload, "scene_id").strip()
    force = payload.get("force") is True
    manual_link = str(payload.get("link") or "").strip()
    if manual_link:
        if not scrapers.manual_link_allowed(plugin_dir or "", manual_link):
            raise PluginError("shots.invalidLink")
        force = True
    # Both media are off: answer without a row read and without a source
    # request. An old page that still asks gets the same "off".
    if not scrapers.shots_enabled() and not scrapers.trailers_enabled():
        return {
            "json_url": "",
            "urls": [],
            "status": "off",
            "fetched_at": 0,
            "cached": False,
            "cache": "",
            "route": "cache",
            "trailer": "",
            "trailer_local": "",
        }
    row = conn.execute(
        """
        SELECT urls_json,
               shots_json,
               shots_at,
               shots_status,
               trailer_url,
               shots_cache
        FROM scenes
        WHERE endpoint = ? AND box_scene_id = ?
        """,
        (endpoint, scene_id),
    ).fetchone()
    if row is None:
        return {
            "json_url": "",
            "urls": [],
            "status": "missing",
            "fetched_at": 0,
            "cached": False,
            "route": "cache",
            "trailer": "",
            "trailer_local": "",
        }

    now = db.now_ms()
    status = str(row[3] or "")
    fetched_at = int(row[2] or 0)
    ttl = SHOTS_TTL_MS if status in ("ok", "nosource") else SHOTS_MISS_TTL_MS
    links = (
        fields.url_list([manual_link])
        if manual_link
        else fields.url_list(json.loads(row[0] or "[]"))
    )
    stored_trailer = str(row[4] or "")
    stored_cache = str(row[5] or "")

    # A stale "nosource" with a link a rule matches is refetched once; a row
    # that already carries a trailer (a DMM-only scene) is cached.
    stale_nosource = (
        status == "nosource"
        and not stored_trailer
        and scrapers.matches(plugin_dir or "", links)
    )
    if (
        not force
        and status
        and now - fetched_at < ttl
        and not stale_nosource
    ):
        try:
            cached = json.loads(row[1] or "[]")
        except ValueError:
            cached = []
        cached_urls = [
            url
            for url in cached
            if isinstance(url, str) and url.startswith("https://")
        ]
        urls = cached_urls if scrapers.shots_enabled() else []
        # A row with no stored policy: the rule that owns the URL's host still
        # says whether the media can only come from the cache.
        cache = stored_cache or scrapers.shots_cache_for(
            plugin_dir or "", cached_urls
        )
        if _closed_for_route(cache):
            urls = []
        trailer_url = ""
        if scrapers.trailers_enabled():
            trailer_url = stored_trailer or scrapers.trailer_only(
                plugin_dir or "", links
            )
            if trailer_url and not stored_trailer:
                _write_trailer(conn, endpoint, scene_id, trailer_url)
        localized = _local_urls(
            conn,
            payload,
            plugin_dir,
            urls,
            cache,
            fallback=(
                cache == "auto"
                and scrapers.shots_route() == "prefer-cache"
            ),
        )
        # An empty answer can still name the rule behind it: the patterns are
        # local, and the dialog explains "matched but empty" with the name.
        reason = ""
        rule = ""
        if not localized:
            if _closed_for_route(cache):
                reason = "withheld"
            elif status == "nosource":
                reason = "nosource"
            elif status == "none":
                reason = "empty"
            if reason in ("empty", "withheld"):
                _rule_id, rule = scrapers.matching_rule(
                    plugin_dir or "", links
                )
        return {
            "json_url": "",
            "urls": localized,
            "status": status,
            "reason": reason,
            "rule": rule,
            "fetched_at": fetched_at,
            "cached": True,
            "cache": cache,
            "route": _route_for(cache, localized),
            "trailer": trailer_url,
            "trailer_local": trailers.lookup(conn, plugin_dir, trailer_url),
        }

    shots, found_trailer, cache, source, matched = scrapers.find(
        plugin_dir or "", links
    )
    if not scrapers.shots_enabled():
        # Trailers only: discover the preview, but leave the stored shots and
        # their status alone for when the reader turns shots back on.
        trailer_url = found_trailer if scrapers.trailers_enabled() else ""
        if trailer_url:
            _write_trailer(conn, endpoint, scene_id, trailer_url)
        return {
            "json_url": source,
            "urls": [],
            "status": "none",
            "reason": "off",
            "rule": "",
            "fetched_at": now,
            "cached": False,
            "cache": "",
            "route": "cache",
            "trailer": trailer_url,
            "trailer_local": trailers.lookup(conn, plugin_dir, trailer_url),
        }

    # A shot write must not wipe a trailer the reader still wants, and a
    # discovered trailer is worth keeping even while the trailer side is off.
    stored_after = found_trailer
    returned_trailer = found_trailer
    if not scrapers.trailers_enabled():
        returned_trailer = ""
        stored_after = found_trailer or stored_trailer
    if _closed_for_route(cache):
        # The rule's gallery cannot reach the page under a direct-only route.
        # Its trailer is still worth caching; the shots are withheld and the
        # row is left as it was, so switching the route back restores them.
        if stored_after:
            _write_trailer(conn, endpoint, scene_id, stored_after)
        return {
            "json_url": source,
            "urls": [],
            "status": "none",
            "reason": "withheld",
            "rule": matched,
            "fetched_at": now,
            "cached": False,
            "cache": cache,
            "route": "cache",
            "trailer": returned_trailer,
            "trailer_local": trailers.lookup(
                conn, plugin_dir, returned_trailer
            ),
        }
    if shots:
        status = "ok"
    elif matched:
        status = "none"
    else:
        status = "nosource"
    _write(
        conn,
        endpoint,
        scene_id,
        shots,
        status,
        now,
        stored_after,
        cache,
    )
    localized = _local_urls(
        conn,
        payload,
        plugin_dir,
        shots,
        cache,
        fallback=(cache == "auto" and scrapers.shots_route() == "prefer-cache"),
    )
    return {
        "json_url": source,
        "urls": localized,
        "status": status,
        "reason": (
            "empty" if status == "none" else "nosource" if not matched else ""
        ),
        "rule": matched if status == "none" else "",
        "fetched_at": now,
        "cached": False,
        "cache": cache,
        "route": _route_for(cache, localized),
        "trailer": returned_trailer,
        "trailer_local": trailers.lookup(
            conn, plugin_dir, returned_trailer
        ),
    }
