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

from ...core import values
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


def _stored_rate_limits(cfg):
    """Per-source request caps the reader set for the plugin's own requests.

    The setting is one JSON object keyed by endpoint (`sourceRateLimits`). A
    missing, unreadable or non-positive value means the source follows Stash's
    own limit, so only positive integers are kept.
    """
    raw = (cfg or {}).get("sourceRateLimits")
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            raw = json.loads(text)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for endpoint, value in raw.items():
        key = str(endpoint or "").strip().lower()
        if not key:
            continue
        limit = values.positive_int(value, 0)
        if limit > 0:
            out[key] = limit
    return out


def _plugin_config(stash):
    """The plugin configuration from the host, or an empty map.

    Test hosts and callers without a Stash connection have no configuration to
    read; the plugin limits then fall back to Stash's own values.
    """
    getter = getattr(stash, "config", None)
    if not callable(getter):
        return {}
    cfg = getter()
    return cfg if isinstance(cfg, dict) else {}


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
    plugin_limits = _stored_rate_limits(_plugin_config(stash))
    for entry in boxes:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("endpoint") or "").strip()
        endpoint = url.lower()
        if not endpoint:
            continue
        limit = values.positive_int(entry.get("max_requests_per_minute"), 0)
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
            # The plugin's own cap, 0 when the reader follows Stash's value.
            "plugin_max_requests_per_minute": plugin_limits.get(endpoint, 0),
        }
    return out
