"""Jackett as the user configured it: indexers, caps and the search itself."""

import concurrent.futures
import json
import urllib.parse

from ...adapters import net
from ...core import log
from ...core.errors import PluginError
from ...core.settings import indexer_timeout
from . import specs as indexer_specs
from . import torznab


def endpoint(cfg):
    return (
        torznab.normalize_torznab_url(indexer_specs.url(cfg)),
        indexer_specs.key(cfg),
    )


def require_enabled(cfg):
    """The settings switch, checked before any request is made."""
    if not indexer_specs.enabled(cfg):
        raise PluginError("indexer.disabled")


def _configured(cfg):
    """`(ok, indexers)`: the configured list, or ok=False when unreadable.

    `t=indexers` is part of the Torznab surface and takes the same API key as
    the search. An unreadable list is not the same as an empty one: the caller
    must not drop a selection it could not check.
    """
    jackett_url, jackett_key = endpoint(cfg)
    if not indexer_specs.enabled(cfg) or not jackett_url or not jackett_key:
        return False, []
    sep = "&" if "?" in jackett_url else "?"
    url = (
        f"{jackett_url}{sep}apikey={urllib.parse.quote(jackett_key)}"
        "&t=indexers&configured=true"
    )
    status, body, _ = net.request(url, timeout=20)
    if status != 200:
        log.warn(f"Jackett indexers: HTTP {status}")
        return False, []
    return True, torznab.parse_indexers(body)


def fetch_indexers(cfg):
    """The configured indexers, so the advanced panel can list sites before
    the first search. A failure returns an empty list."""
    ok, indexers = _configured(cfg)
    if ok:
        log.info(f"Jackett indexers: {len(indexers)} configured")
    return indexers


def _prune(cfg, indexers):
    """The requested ids this Jackett actually has.

    A selection can outlive the provider it was made for (Prowlarr ids are
    numbers, Jackett's are slugs) or a site the reader removed. When the list
    cannot be read the selection is left alone: an unverified id is not a
    wrong one. An empty answer means "no filter" for the caller, which is the
    same thing an empty selection means.
    """
    requested = torznab.sanitize_indexers(indexers)
    if not requested:
        return []
    ok, configured = _configured(cfg)
    if not ok:
        return requested
    known = {item["id"] for item in configured}
    kept = [indexer_id for indexer_id in requested if indexer_id in known]
    dropped = len(requested) - len(kept)
    if dropped:
        log.warn(
            "Jackett: {} selected site(s) are not configured".format(dropped)
        )
    return kept


UNKNOWN_INDEXER = "Unknown indexer:"


def _unknown_site(body):
    """The site Jackett named in its error body, or "".

    Jackett answers a request for an id it does not have with an HTTP 500 and
    `{"result":"error","error":"Unknown indexer: <name>", ...}`; the name is
    what the reader needs to hear, not the stack trace.
    """
    try:
        data = json.loads(body or "")
    except (TypeError, ValueError):
        return ""
    text = str((data or {}).get("error") or "").strip()
    if text.startswith(UNKNOWN_INDEXER):
        return text[len(UNKNOWN_INDEXER) :].strip()
    return ""


def fetch_caps(cfg, indexers):
    """The categories of the requested indexers.

    One request per site, a few at a time; a site that fails simply reports no
    categories and the panel can still use the others.
    """
    jackett_url, jackett_key = endpoint(cfg)
    indexers = _prune(cfg, indexers)
    if (
        not indexer_specs.enabled(cfg)
        or not jackett_url
        or not jackett_key
        or not indexers
    ):
        return {}

    targets = {}
    for indexer_id in indexers:
        target = torznab.indexer_url(jackett_url, indexer_id)
        if target is not None:
            targets[indexer_id] = target

    def fetch(item):
        indexer_id, target = item
        sep = "&" if "?" in target else "?"
        url = f"{target}{sep}apikey={urllib.parse.quote(jackett_key)}&t=caps"
        status, body, _ = net.request(url, timeout=20)
        if status != 200:
            log.warn(f"Jackett caps {indexer_id}: HTTP {status}")
            return indexer_id, []
        return indexer_id, torznab.parse_caps(body)

    caps = {}
    items = list(targets.items())
    if len(items) > 1:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(4, len(items))
        ) as pool:
            for indexer_id, categories in pool.map(fetch, items):
                caps[indexer_id] = categories
    else:
        for item in items:
            indexer_id, categories = fetch(item)
            caps[indexer_id] = categories

    log.info(f"Jackett caps: {len(caps)} indexer(s)")
    return caps


def search(cfg, query, cat="", indexers=None):
    """One Torznab query per selected site, merged and deduped by infohash."""
    jackett_url, jackett_key = endpoint(cfg)
    # Aggregate searches on a NAS or a slow indexer often take over 30s; 30s
    # timed out reliably, so the default is 120. The key is not on the settings
    # page — nobody tunes it in practice — but configurePlugin can still set it
    # for a setup that needs longer.
    jackett_timeout = indexer_timeout(cfg)

    if not jackett_url or not jackett_key:
        raise PluginError("indexer.notConfigured")

    log.info(f"Jackett endpoint: {jackett_url}")

    cat = torznab.sanitize_cat(cat)
    indexers = _prune(cfg, indexers)
    targets = []
    for indexer_id in indexers:
        target = torznab.indexer_url(jackett_url, indexer_id)
        if target is None:
            targets = []
            break
        targets.append(target)
    if not targets:
        targets = [jackett_url]
    per_limit = (
        max(10, torznab.SEARCH_RESULT_LIMIT // len(targets))
        if len(targets) > 1
        else torznab.SEARCH_RESULT_LIMIT
    )
    urls = [
        torznab.search_url(target, jackett_key, query, cat, per_limit)
        for target in targets
    ]

    log.info(f"Jackett search: {query} ({len(urls)} request(s))")
    results = []
    failures = []
    unknown_site = ""

    def fetch(url):
        return net.request(url, timeout=jackett_timeout)

    # One request per selected indexer; run a few at a time like Jackett's own
    # aggregate search, so ten sites do not add up to ten timeouts.
    if len(urls) > 1:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(4, len(urls))
        ) as pool:
            responses = list(pool.map(fetch, urls))
    else:
        responses = [fetch(urls[0])]
    for status, body, _ in responses:
        if status != 200:
            site = _unknown_site(body)
            if site and not unknown_site:
                unknown_site = site
            failures.append(f"HTTP {status}: {body[:120]}")
            continue
        results.extend(torznab.parse_torznab(body))
    if not results and failures:
        if unknown_site:
            raise PluginError("indexer.unknownSite", site=unknown_site)
        raise PluginError("indexer.requestFailed", detail=failures[0])
    if failures:
        log.warn(f"Jackett: {len(failures)} of {len(urls)} request(s) failed")
    results = torznab.dedupe_results(results)
    # count is the total before slicing: the payload is capped at
    # SEARCH_RESULT_LIMIT, and reporting the total as `count` once made the
    # header say 230 results while the list showed a few.
    total = len(results)
    shown = results[: torznab.SEARCH_RESULT_LIMIT]
    log.info(f"Jackett returned {total} results (showing {len(shown)})")
    return {
        "mode": "search",
        "query": query,
        "count": total,
        "shown": len(shown),
        "truncated": total > torznab.SEARCH_RESULT_LIMIT,
        "results": shown,
    }
