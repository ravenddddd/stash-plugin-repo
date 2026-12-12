"""The indexer providers, one descriptor per kind.

Jackett, Prowlarr and a generic Torznab endpoint. A descriptor says which
settings keys the provider reads, whether its key is required, what its site
picker offers (a slug, a number, or nothing) and which probe the settings
page runs. `indexer.py` is the facade over the provider modules; both sides
read this table so a new provider is one entry plus one module.

An absent `indexerType` is Jackett, the pre-Prowlarr default. A value that is
not in the table is an error, not a silent fallback: searching with the wrong
provider would speak the wrong protocol.
"""

from ...core.errors import PluginError
from ...core.settings import flag, text

DEFAULT = "jackett"

SPECS = {
    "jackett": {
        "name": "Jackett",
        "url_key": "jackettUrl",
        "key_key": "jackettApiKey",
        "key_required": True,
        "id_kind": "slug",
        "sites": True,
        "serve": "torznab",
        "probe": "jackett",
    },
    "prowlarr": {
        "name": "Prowlarr",
        "url_key": "prowlarrUrl",
        "key_key": "prowlarrApiKey",
        # Prowlarr can disable authentication for local addresses.
        "key_required": False,
        "id_kind": "numeric",
        "sites": True,
        "serve": "api",
        "probe": "prowlarr",
    },
    "torznab": {
        "name": "Torznab",
        "url_key": "torznabUrl",
        "key_key": "torznabApiKey",
        "key_required": False,
        "id_kind": "none",
        "sites": False,
        "serve": "torznab",
        "probe": "torznab",
    },
}


def chosen(cfg):
    """The stored provider id, or the default for an unset one."""
    raw = str((cfg or {}).get("indexerType") or "").strip().lower()
    return raw or DEFAULT


def spec(kind):
    """One descriptor; an unknown id is an error, not Jackett."""
    found = SPECS.get(str(kind or "").strip().lower() or DEFAULT)
    if found is None:
        raise PluginError("indexer.unsupported", type=kind)
    return found


def spec_for(cfg):
    return spec(chosen(cfg))


def url(cfg):
    return text(cfg, spec_for(cfg)["url_key"])


def key(cfg):
    return text(cfg, spec_for(cfg)["key_key"])


def configured(cfg):
    found = spec_for(cfg)
    return bool(url(cfg)) and (not found["key_required"] or bool(key(cfg)))


def enabled(cfg):
    """The switch, defaulting to "on when it was configured"."""
    return flag(cfg, "indexerEnabled", configured(cfg))
