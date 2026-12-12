"""The downloader providers, one capability descriptor per kind.

A descriptor says which settings keys a provider reads, how a push is placed
(a category, or a directory with a per-scene folder), what its free labels are
called, which optional calls it answers, whether a push without a hash is
claimed by a tag, and how a stopped torrent reads. The facade and the profile
resolver read this table; a new provider is one entry plus one module.
"""

from ...core.errors import PluginError
from ...core.settings import flag, text


def _qb_stopped(state):
    return str(state or "").strip().lower().startswith(("paused", "stopped"))


def _transmission_stopped(state):
    return str(state or "").strip() == "0"


SPECS = {
    "qbittorrent": {
        "name": "qBittorrent",
        "probe": "qbittorrent",
        "url_key": "qbittorrentUrl",
        "user_key": "qbittorrentUsername",
        "password_key": "qbittorrentPassword",
        "location": "category",
        "label_field": "tags",
        "caps": {
            "sequential": True,
            "firstLast": True,
            "categories": True,
            "listDirectory": True,
            "removeTags": True,
        },
        "claims_by_tag": True,
        "paused_state": "paused",
        "stopped": _qb_stopped,
    },
    "transmission": {
        "name": "Transmission",
        "probe": "transmission",
        "url_key": "transmissionUrl",
        "user_key": "transmissionUsername",
        "password_key": "transmissionPassword",
        "location": "directory",
        "label_field": "labels",
        "caps": {
            "sequential": True,
            "firstLast": False,
            "categories": False,
            "listDirectory": False,
            "removeTags": False,
        },
        "claims_by_tag": False,
        "paused_state": "0",
        "stopped": _transmission_stopped,
    },
}


def chosen(cfg):
    """The stored provider id; empty when the reader never chose one."""
    return str((cfg or {}).get("downloaderType") or "").strip().lower()


def spec(kind):
    """One descriptor; no id is "not configured", an unknown one is an error."""
    selected = str(kind or "").strip().lower()
    if not selected:
        raise PluginError("downloader.notConfigured")
    found = SPECS.get(selected)
    if found is None:
        raise PluginError("downloader.unsupported", type=kind)
    return found


def spec_for(cfg):
    return spec(chosen(cfg))


def url(cfg):
    return text(cfg, spec_for(cfg)["url_key"])


def enabled(cfg):
    """The switch, defaulting to "on when it was configured".

    No provider, or one this build does not know, reads as off; the push op
    reports the provider error before this switch.
    """
    selected = chosen(cfg)
    found = SPECS.get(selected)
    if not found:
        return False
    return flag(
        cfg,
        "downloaderEnabled",
        bool(text(cfg, found["url_key"])),
    )
