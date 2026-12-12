"""A generic Torznab endpoint: one URL, its own caps, no site list.

NZBHydra2 or a self-hosted Torznab aggregator. Unlike Jackett the URL is the
feed itself (whatever path it serves), so it is used as entered; unlike
Prowlarr there is no site picker — one search covers everything behind it.
"""

import urllib.parse

from ...adapters import net
from ...core import log
from ...core.errors import PluginError
from ...core.settings import indexer_timeout
from . import specs, torznab

# The caps map is keyed by site id. This provider has one implicit site, so
# the panel reads its categories under the empty id.
CAPS_ID = ""


def endpoint(cfg):
    return (specs.url(cfg) or "").strip().rstrip("/"), specs.key(cfg)


def require_enabled(cfg):
    if not specs.enabled(cfg):
        raise PluginError("indexer.disabled")


def fetch_indexers(cfg):
    """No site picker: the endpoint searches everything it aggregates."""
    return []


def _caps_url(base, key):
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}t=caps"
    if key:
        url += f"&apikey={urllib.parse.quote(key)}"
    return url


def fetch_caps(cfg, _indexers=None):
    base, key = endpoint(cfg)
    if not specs.enabled(cfg) or not base:
        return {}
    status, body, _ = net.request(_caps_url(base, key), timeout=20)
    if status != 200:
        log.warn(f"Torznab caps: HTTP {status}")
        return {}
    return {CAPS_ID: torznab.parse_caps(body)}


def search(cfg, query, cat="", _indexers=None):
    """One Torznab query against the endpoint."""
    base, key = endpoint(cfg)
    if not base:
        raise PluginError("indexer.notConfigured")
    timeout = indexer_timeout(cfg)
    url = torznab.search_url(
        base, key, query, torznab.sanitize_cat(cat), torznab.SEARCH_RESULT_LIMIT
    )
    log.info(f"Torznab search: {query}")
    status, body, _ = net.request(url, timeout=timeout)
    if status != 200:
        raise PluginError(
            "indexer.requestFailed", detail=f"HTTP {status}: {body[:120]}"
        )
    results = torznab.dedupe_results(torznab.parse_torznab(body))
    total = len(results)
    shown = results[: torznab.SEARCH_RESULT_LIMIT]
    log.info(f"Torznab returned {total} results (showing {len(shown)})")
    return {
        "mode": "search",
        "query": query,
        "count": total,
        "shown": len(shown),
        "truncated": total >= torznab.SEARCH_RESULT_LIMIT,
        "results": shown,
    }
