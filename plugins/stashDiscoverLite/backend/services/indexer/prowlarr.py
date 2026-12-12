"""Prowlarr as the indexer provider: its v1 API, not Torznab.

One search request across the selected indexers answers the same release set
the Torznab surface would, in JSON; the mapper below turns each release into
the row the panel already draws. The API key travels in `X-Api-Key`, which the
download endpoint also accepts as `apikey` — the one place a URL handed to the
downloader may need it.
"""

import json
import re
import urllib.parse

from ...adapters import net
from ...core import log
from ...core.errors import PluginError
from ...core.settings import indexer_timeout
from . import specs as indexer_specs
from . import torznab

SEARCH_RESULT_LIMIT = torznab.SEARCH_RESULT_LIMIT


def _base(cfg):
    """The Prowlarr root, without a pasted `/api/v1` or `/api` tail."""
    url = indexer_specs.url(cfg).rstrip("/")
    for suffix in ("/api/v1", "/api"):
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    return url


def endpoint(cfg):
    return _base(cfg), indexer_specs.key(cfg)


def require_enabled(cfg):
    if not indexer_specs.enabled(cfg):
        raise PluginError("indexer.disabled")


def _json(body):
    try:
        return json.loads(body)
    except ValueError:
        return None


def _headers(key):
    """Prowlarr's API key, or nothing when it accepts local requests without one."""
    return {"X-Api-Key": key} if key else {}


def fetch_indexers(cfg):
    """The enabled indexers Prowlarr searches, for the panel's site picker."""
    base, key = endpoint(cfg)
    if not indexer_specs.enabled(cfg) or not base:
        return []
    status, body, _ = net.request(
        f"{base}/api/v1/indexer", headers=_headers(key), timeout=20
    )
    if status != 200:
        log.warn(f"Prowlarr indexers: HTTP {status}")
        return []
    rows = _json(body)
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("enable") is False:
            continue
        indexer_id = row.get("id")
        if not isinstance(indexer_id, int):
            continue
        out.append(
            {"id": str(indexer_id), "name": str(row.get("name") or indexer_id)}
        )
    log.info(f"Prowlarr indexers: {len(out)} enabled")
    return out


def _categories(row):
    capabilities = row.get("capabilities") if isinstance(row, dict) else None
    raw = (
        capabilities.get("categories")
        if isinstance(capabilities, dict)
        else None
    )
    out = []
    seen = set()

    def walk(nodes):
        for node in nodes if isinstance(nodes, list) else []:
            if not isinstance(node, dict):
                continue
            category_id = node.get("id")
            if isinstance(category_id, int) and str(category_id) not in seen:
                seen.add(str(category_id))
                out.append(
                    {
                        "id": str(category_id),
                        "name": str(node.get("name") or category_id),
                    }
                )
            walk(node.get("subCategories"))

    walk(raw)
    return out


def fetch_caps(cfg, indexers):
    """Each selected indexer's categories, in the panel's own shape."""
    base, key = endpoint(cfg)
    wanted = [str(item) for item in indexers or [] if str(item).isdigit()]
    if not indexer_specs.enabled(cfg) or not base or not wanted:
        return {}
    status, body, _ = net.request(
        f"{base}/api/v1/indexer", headers=_headers(key), timeout=20
    )
    if status != 200:
        log.warn(f"Prowlarr caps: HTTP {status}")
        return {}
    rows = _json(body)
    by_id = {}
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict):
                by_id[str(row.get("id"))] = row
    caps = {}
    for indexer_id in wanted:
        row = by_id.get(indexer_id)
        caps[indexer_id] = _categories(row) if row else []
    log.info(f"Prowlarr caps: {len(caps)} indexer(s)")
    return caps


def _with_key(link, base, key):
    """Add the API key to a download URL on Prowlarr's own host.

    A release's `downloadUrl` may point at Prowlarr (the proxy) or straight at
    the indexer. Only the former takes the key, and only when the URL does not
    already carry one.
    """
    if not link.startswith("http") or not key:
        return link
    try:
        target = urllib.parse.urlsplit(link)
        root = urllib.parse.urlsplit(base)
    except ValueError:
        return link
    if target.netloc.lower() != root.netloc.lower():
        return link
    query = urllib.parse.parse_qs(target.query)
    if any(name.lower() == "apikey" for name in query):
        return link
    sep = "&" if target.query else "?"
    return f"{link}{sep}apikey={urllib.parse.quote(key)}"


def _download_volume(flags):
    """The discount from `indexerFlags`, which is where Prowlarr carries it.

    The v1 API has no `downloadvolumefactor`; the flags name the discount
    (`G_Freeleech`, `G_Halfleech`, and the partial variants some indexers
    use). Unknown stays -1, the panel's "???".
    """
    for flag in flags or []:
        name = str(flag or "").strip().lower()
        if "freeleech" in name:
            if "75" in name:
                return 0.25
            if "50" in name:
                return 0.5
            if "25" in name:
                return 0.75
            return 0.0
        if "halfleech" in name:
            return 0.5
    return -1


def _result(row, base, key):
    title = str(row.get("title") or "").strip()
    magnet = str(row.get("magnetUrl") or "").strip()
    link = str(row.get("downloadUrl") or "").strip()
    guid = str(row.get("guid") or "").strip()
    if not magnet and guid.startswith("magnet:"):
        magnet = guid
    if not link and guid.startswith("http"):
        link = guid
    if not link and magnet:
        link = magnet
    link = _with_key(link, base, key)

    infohash = str(row.get("infoHash") or "").strip().lower()
    if not infohash and magnet:
        match = re.search(r"urn:btih:([A-Za-z0-9]+)", magnet)
        if match:
            infohash = match.group(1).lower()

    size = 0
    try:
        size = int(row.get("size") or 0)
    except (TypeError, ValueError):
        pass

    def count(name):
        value = row.get(name)
        return value if isinstance(value, int) and value >= 0 else -1

    return {
        "title": title,
        "magnet": magnet,
        "link": link,
        "size": size,
        "size_human": torznab.human_size(size),
        "seeders": count("seeders"),
        "leechers": count("leechers"),
        "pub_date": str(row.get("publishDate") or ""),
        "indexer": str(row.get("indexer") or ""),
        "indexer_id": str(row.get("indexerId") or ""),
        "infohash": infohash,
        "download_volume": _download_volume(row.get("indexerFlags")),
    }


def _enabled_ids(cfg):
    """The ids Prowlarr has enabled now, or None when the list is unreadable.

    None and an empty set are different answers: an unreadable list must not
    drop a selection it could not check.
    """
    base, key = endpoint(cfg)
    if not base:
        return None
    status, body, _ = net.request(
        f"{base}/api/v1/indexer", headers=_headers(key), timeout=20
    )
    if status != 200:
        return None
    rows = _json(body)
    if not isinstance(rows, list):
        return None
    ids = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("enable") is False or row.get("id") is None:
            continue
        ids.add(str(row.get("id")))
    return ids


def search(cfg, query, cat="", indexers=None):
    """One Prowlarr search across the selected indexers."""
    base, key = endpoint(cfg)
    timeout = indexer_timeout(cfg)
    if not base:
        raise PluginError("indexer.notConfigured")

    log.info(f"Prowlarr endpoint: {base}")
    params = [
        ("query", query),
        ("type", "search"),
        ("limit", str(SEARCH_RESULT_LIMIT)),
    ]
    requested = [str(item) for item in indexers or [] if str(item).isdigit()]
    if requested:
        known = _enabled_ids(cfg)
        if known is not None:
            kept = [item for item in requested if item in known]
            dropped = len(requested) - len(kept)
            if dropped:
                log.warn(
                    "Prowlarr: {} selected indexer(s) are not enabled".format(
                        dropped
                    )
                )
            requested = kept
    for indexer_id in requested:
        params.append(("indexerIds", indexer_id))
    for category in torznab.sanitize_cat(cat).split(","):
        if category.strip():
            params.append(("categories", category.strip()))
    url = f"{base}/api/v1/search?{urllib.parse.urlencode(params)}"

    log.info(f"Prowlarr search: {query}")
    status, body, _ = net.request(
        url, headers=_headers(key), timeout=timeout
    )
    if status != 200:
        raise PluginError(
            "indexer.requestFailed", detail=f"HTTP {status}: {body[:120]}"
        )
    rows = _json(body)
    if not isinstance(rows, list):
        raise PluginError("indexer.requestFailed", detail=body[:120])
    results = torznab.dedupe_results(
        [_result(row, base, key) for row in rows if isinstance(row, dict)]
    )
    total = len(results)
    shown = results[:SEARCH_RESULT_LIMIT]
    log.info(f"Prowlarr returned {total} results (showing {len(shown)})")
    return {
        "mode": "search",
        "query": query,
        "count": total,
        "shown": len(shown),
        "truncated": total >= SEARCH_RESULT_LIMIT,
        "results": shown,
    }
