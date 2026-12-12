"""The configured sources, keyed by endpoint.

A plugin process is authenticated against Stash, so reading the source list
here means the page never hands an API key over. A payload may carry the list
instead (a test, or a caller that already resolved it).

`enabled_endpoints` is the page's source list, read by a task that runs
without a page (`Sync`, and `Scan` from Stash's own Tasks page). Whether the
endpoint actually speaks stash-box is a separate question, answered by the
capability probe in `capabilities.py`.
"""

import json

from ...core.errors import PluginError


def _stored_sources(cfg):
    """The saved `sources` list as endpoint → enabled, or None when unset.

    The setting is one JSON string (`[{endpoint, enabled}]`). A missing,
    unreadable or empty list means "not saved yet".
    """
    raw = str((cfg or {}).get("sources") or "").strip()
    if not raw:
        return None
    try:
        entries = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(entries, list):
        return None
    out = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        endpoint = str(entry.get("endpoint") or "").strip().lower()
        if endpoint:
            out[endpoint] = entry.get("enabled") is not False
    return out or None


def source_states(cfg, boxes):
    """endpoint → (listed, enabled), as the settings page draws them.

    A saved list is authoritative: an endpoint it does not mention is off.
    With no saved list every configured box is on, so a fresh install syncs
    before the settings page is ever opened.
    """
    stored = _stored_sources(cfg)
    out = {}
    for endpoint in boxes:
        if stored is None:
            out[endpoint] = (False, True)
        else:
            listed = endpoint in stored
            out[endpoint] = (listed, listed and stored.get(endpoint) is True)
    return out


def enabled_endpoints(cfg, boxes):
    """The configured endpoints the reader switched on."""
    return {
        endpoint
        for endpoint, (_listed, enabled) in source_states(cfg, boxes).items()
        if enabled
    }


def ordered_endpoints(cfg, boxes):
    """The saved order first, then the configured boxes it does not mention."""
    stored = _stored_sources(cfg)
    if stored is None:
        return list(boxes)
    return [endpoint for endpoint in stored if endpoint in boxes] + [
        endpoint for endpoint in boxes if endpoint not in stored
    ]


def boxes_from(payload, stash):
    """The payload's sources, or the configured ones, keyed by endpoint.

    Raises `PluginError("source.notConfigured")` when there is no list at all.
    A source with no endpoint is skipped: keying by one is what makes it
    usable.
    """
    out = {}
    boxes = payload.get("boxes") if isinstance(payload, dict) else None
    if boxes is None and stash is not None:
        boxes = stash.stash_boxes()
    if not isinstance(boxes, list):
        raise PluginError("source.notConfigured")
    for entry in boxes:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("endpoint") or "").strip()
        endpoint = url.lower()
        if not endpoint:
            continue
        try:
            limit = int(entry.get("max_requests_per_minute") or 0)
        except (TypeError, ValueError):
            limit = 0
        out[endpoint] = {
            # The lowercase endpoint is the identity the store keys by; the
            # URL keeps the reader's case for the request itself (a proxy
            # path like /StashProxy/graphql can be case-sensitive).
            "endpoint": endpoint,
            "url": url,
            "name": str(entry.get("name") or "").strip(),
            "api_key": str(entry.get("api_key") or "").strip(),
            # 0 is Stash's "use the default" (240); box.py reads it as such.
            "max_requests_per_minute": limit if limit > 0 else 0,
        }
    return out
