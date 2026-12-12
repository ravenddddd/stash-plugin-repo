"""The indexer provider the settings name.

Jackett, Prowlarr and a generic Torznab endpoint. The facade exists so the
search op and the site/caps lookups ask for "the indexer" rather than a site
by name; the provider and its settings keys come from `specs.SPECS`, and
an unknown type is an error rather than a silent Jackett.
"""

from ...core.errors import PluginError
from . import generic, jackett, prowlarr, specs

PROVIDERS = {
    "jackett": jackett,
    "prowlarr": prowlarr,
    "torznab": generic,
}


def name(cfg):
    return specs.chosen(cfg)


def provider(cfg):
    chosen = name(cfg)
    found = PROVIDERS.get(chosen)
    if found is None:
        raise PluginError("indexer.unsupported", type=chosen)
    return found


def with_provider(cfg, kind):
    """The settings with this request's provider, when it names one."""
    kind = str(kind or "").strip().lower()
    return {**cfg, "indexerType": kind} if kind else cfg


def require_enabled(cfg):
    return provider(cfg).require_enabled(cfg)


def fetch_indexers(cfg):
    return provider(cfg).fetch_indexers(cfg)


def fetch_caps(cfg, indexers):
    return provider(cfg).fetch_caps(cfg, indexers)


def search(cfg, query, cat="", indexers=None):
    return provider(cfg).search(cfg, query, cat, indexers)
