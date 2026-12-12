"""The downloader provider the settings name.

qBittorrent and Transmission. The provider and its settings keys come from
`specs.SPECS`; `push` reads the selected provider's own keys, so both stay
configured while the type switches. An unknown type is an error rather than a
silent qBittorrent.
"""

import base64
import re

from ...core.errors import PluginError
from . import qbittorrent, transmission
from .specs import SPECS, chosen, enabled, spec, spec_for
from .specs import url as spec_url

PROVIDERS = {"qbittorrent": qbittorrent, "transmission": transmission}

__all__ = [
    "SPECS",
    "categories",
    "chosen",
    "default_save_path",
    "display_name",
    "endpoint",
    "enabled",
    "name",
    "paused_state",
    "provider",
    "provider_endpoint",
    "provider_module",
    "push",
    "remove_tags",
    "delete_tags",
    "cleanup_claim_tags",
    "scene_folder",
    "spec",
    "spec_for",
    "stopped",
    "torrent_hash_from_source",
    "auth_mode",
    "provider_token",
    "token",
    "with_token",
]


def name(cfg):
    return chosen(cfg)


def display_name(cfg):
    """The provider name a toast can say, rather than the settings slug."""
    return spec_for(cfg)["name"]


def provider(cfg):
    selected = name(cfg)
    found = PROVIDERS.get(selected)
    if found is None:
        raise PluginError("downloader.unsupported", type=selected)
    return found


def endpoint(cfg):
    """The selected provider's values, in the order every provider takes them."""
    found = spec_for(cfg)
    cfg = cfg or {}
    return (
        str(cfg.get(found["url_key"]) or "").strip().rstrip("/"),
        str(cfg.get(found["user_key"]) or "").strip(),
        str(cfg.get(found["password_key"]) or "").strip(),
    )


def url(cfg):
    """The selected provider's URL."""
    return spec_url(cfg)


def push(cfg, source, savepath="", options=None):
    """Add one torrent through the configured provider.

    `options` is the resolved policy's provider half; a category provider
    reads the category, tags and add flags, a directory provider reads its
    labels and keeps the per-scene folder.
    """
    url, username, password = endpoint(cfg)
    return with_token(
        provider(cfg).push,
        url,
        username,
        password,
        source,
        savepath,
        options,
        token=token(cfg),
    )


def auth_mode(cfg):
    """The selected downloader's auth mode; only qBittorrent has a choice."""
    return str((cfg or {}).get("qbittorrentAuthMode") or "credential").strip().lower()


def provider_token(cfg, name):
    """The API key a named provider uses, or "" when it signs in by cookie."""
    if str(name or "").strip().lower() != "qbittorrent":
        return ""
    if auth_mode(cfg) != "token":
        return ""
    return str((cfg or {}).get("qbittorrentToken") or "").strip()


def token(cfg):
    """The selected provider's API key, or ""."""
    return provider_token(cfg, name(cfg))


def with_token(call, *args, token="", **kwargs):
    """Call a provider function with an API key only when it has one.

    Transmission signs in with Basic auth and has no key; passing an empty
    argument there would be noise, so the call stays two-argument.
    """
    if token:
        kwargs["token"] = token
    return call(*args, **kwargs)


def categories(cfg):
    """The provider's categories, default path, and version where it has one."""
    found = spec_for(cfg)
    url, username, password = endpoint(cfg)
    module = provider(cfg)
    key = token(cfg)
    if not found["caps"]["categories"]:
        result = {
            "categories": [],
            "defaultPath": with_token(
                module.default_save_path, url, username, password, token=key
            ),
        }
    else:
        result = with_token(
            module.categories, url, username, password, token=key
        )
    reader = getattr(module, "version", None)
    if reader is not None:
        try:
            result["version"] = with_token(
                reader, url, username, password, token=key
            )
        except Exception:  # noqa: BLE001 - the version only gates two switches
            result["version"] = ""
    return result


def remove_tags(cfg, provider_name, hashes, tags):
    """Drops tags from torrents on a provider that can; best effort."""
    found = SPECS.get(str(provider_name or "").strip().lower())
    if not found or not found["caps"]["removeTags"]:
        return False
    values = provider_endpoint(cfg, provider_name)
    module = provider_module(provider_name)
    if values is None or module is None:
        return False
    remove = getattr(module, "remove_tags", None)
    if remove is None:
        return False
    url, username, password = values
    try:
        return remove(url, username, password, hashes, tags)
    except Exception:
        return False


def delete_tags(cfg, provider_name, tags):
    """Deletes tag definitions on a provider that keeps them; best effort."""
    name_key = str(provider_name or "").strip().lower()
    found = SPECS.get(name_key)
    if not found:
        return False
    values = provider_endpoint(cfg, name_key)
    module = provider_module(name_key)
    if values is None or module is None:
        return False
    delete = getattr(module, "delete_tags", None)
    if delete is None:
        return False
    url, username, password = values
    try:
        return with_token(
            delete,
            url,
            username,
            password,
            tags,
            token=provider_token(cfg, name_key),
        )
    except Exception:
        return False


def cleanup_claim_tags(cfg, provider_name=None):
    """Deletes a provider's leftover claim tags; returns the names that went."""
    selected = str(provider_name or name(cfg)).strip().lower()
    found = SPECS.get(selected)
    if not found or not found.get("claims_by_tag"):
        return []
    values = provider_endpoint(cfg, selected)
    module = provider_module(selected)
    if values is None or module is None:
        return []
    cleanup = getattr(module, "cleanup_claim_tags", None)
    if cleanup is None:
        return []
    url, username, password = values
    try:
        return list(
            with_token(
                cleanup,
                url,
                username,
                password,
                token=provider_token(cfg, selected),
            )
            or []
        )
    except Exception:
        return []


def provider_endpoint(cfg, name):
    """A named provider's (url, username, password), or None when unset.

    The ledger rows name the provider they were pushed to, so a poll reads
    that provider's own keys rather than the one currently selected for new
    pushes.
    """
    found = SPECS.get(str(name or "").strip().lower())
    if not found:
        return None
    cfg = cfg or {}
    url = str(cfg.get(found["url_key"]) or "").strip().rstrip("/")
    if not url:
        return None
    return (
        url,
        str(cfg.get(found["user_key"]) or "").strip(),
        str(cfg.get(found["password_key"]) or "").strip(),
    )


def provider_module(name):
    """The provider module a ledger row names, or None."""
    return PROVIDERS.get(str(name or "").strip().lower())


def default_save_path(cfg):
    """The configured provider's default save path, or "" when unreadable."""
    url, username, password = endpoint(cfg)
    try:
        return with_token(
            provider(cfg).default_save_path,
            url,
            username,
            password,
            token=token(cfg),
        )
    except Exception:
        return ""


def stopped(provider_name, state):
    """Whether a client state means the torrent is stopped."""
    found = SPECS.get(str(provider_name or "").strip().lower())
    return bool(found and found["stopped"](state))


def paused_state(provider_name):
    """The word a paused row carries until the next poll answers."""
    found = SPECS.get(str(provider_name or "").strip().lower())
    return found["paused_state"] if found else "paused"


def torrent_hash_from_source(source):
    """The v1 infohash a magnet names, as lower-case hex; "" otherwise.

    Parsed here rather than asked of the client: an old qBittorrent answers a
    push with "Ok." and no id, while the magnet itself always carries the
    hash.
    """
    text = str(source or "")
    if not text.lower().startswith("magnet:"):
        return ""
    query = text.split("?", 1)[1] if "?" in text else ""
    for part in query.split("&"):
        if not part.lower().startswith("xt="):
            continue
        value = part[3:]
        if not value.lower().startswith("urn:btih:"):
            continue
        raw = value[len("urn:btih:") :]
        if re.fullmatch(r"[0-9a-fA-F]{40}", raw):
            return raw.lower()
        if re.fullmatch(r"[A-Za-z2-7]{32}", raw):
            try:
                return base64.b32decode(raw.upper()).hex()
            except Exception:
                return ""
    return ""


def scene_folder(label):
    """A filesystem-safe folder for one push: `sdl-<label>`.

    The folder is the scene's identity on disk: it is what the ledger matches
    against `save_path` when the client gives no hash, and what the import
    step scans.
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(label or "")).strip("-._")
    cleaned = cleaned[:80].strip("-._")
    return "sdl-" + (cleaned or "scene")
