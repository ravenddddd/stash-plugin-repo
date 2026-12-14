"""Whisparr v3 (the eros branch): the *arr service the plugin can hand a scene to.

Whisparr is a Radarr-derived service: JSON over `/api/v3`, authenticated with
the `X-Api-Key` header. This module is only the transport and the endpoints
the settings card, the push op and the poller use, so no caller talks urllib
directly and every failure carries a message code the catalogs know.

Only v3 is accepted. v2 is a different application (Sonarr-derived, with no
stash-box scene ids), so a version that does not start with `3.` is refused by
the settings check rather than half-supported here.
"""

import json
import urllib.parse

from ...adapters import net
from ...core import settings as settings_service
from ...core.errors import PluginError
from .. import path_marker

API_ROOT = "/api/v3"
DEFAULT_TIMEOUT = 8


def base_url(cfg):
    """The service root, without a trailing slash or a pasted `/api/v3`."""
    raw = settings_service.text(cfg, "whisparrUrl").strip().rstrip("/")
    for suffix in ("/api/v3", "/api"):
        if raw.lower().endswith(suffix):
            raw = raw[: -len(suffix)].rstrip("/")
    return raw


def api_key(cfg):
    return settings_service.text(cfg, "whisparrApiKey")


def configured(cfg):
    return bool(base_url(cfg) and api_key(cfg))


def enabled(cfg):
    """The switch, unset reading as "on when it was configured"."""
    return settings_service.flag(cfg, "whisparrEnabled", configured(cfg))


def host(cfg):
    try:
        return urllib.parse.urlparse(base_url(cfg)).netloc or base_url(cfg)
    except Exception:  # noqa: BLE001 - a malformed URL is the settings' problem
        return base_url(cfg)


def call(cfg, method, path, payload=None, timeout=DEFAULT_TIMEOUT):
    """One API call; the parsed JSON answer (or None for an empty body).

    A refusal is a `PluginError` with a catalog code, never an exception the
    caller has to parse: unreachable, key rejected, an HTTP error, or a body
    that is not JSON.
    """
    base = base_url(cfg)
    if not base:
        raise PluginError("whisparr.notConfigured")
    headers = {"Accept": "application/json"}
    key = api_key(cfg)
    if key:
        headers["X-Api-Key"] = key
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False)
        headers["Content-Type"] = "application/json"
    status, text, _ = net.request(
        base + API_ROOT + path,
        method=method,
        data=body,
        headers=headers,
        timeout=timeout,
    )
    if status == 0:
        raise PluginError("common.unreachable", host=host(cfg))
    if status in (401, 403):
        raise PluginError("common.keyRejected", status=status)
    if status >= 400:
        raise PluginError(
            "whisparr.httpError", status=status, detail=str(text or "")[:200]
        )
    data = None
    if text:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
    return data


def _object(cfg, path, timeout=DEFAULT_TIMEOUT):
    data = call(cfg, "GET", path, timeout=timeout)
    if not isinstance(data, dict):
        raise PluginError("whisparr.badResponse", status=200)
    return data


def _list(cfg, path, timeout=DEFAULT_TIMEOUT):
    data = call(cfg, "GET", path, timeout=timeout)
    if not isinstance(data, list):
        raise PluginError("whisparr.badResponse", status=200)
    return [entry for entry in data if isinstance(entry, dict)]


def status(cfg, timeout=DEFAULT_TIMEOUT):
    """`GET /system/status`: the version the settings check gates on."""
    return _object(cfg, "/system/status", timeout=timeout)


def version(cfg, timeout=DEFAULT_TIMEOUT):
    return str(status(cfg, timeout=timeout).get("version") or "")


def quality_profiles(cfg, timeout=DEFAULT_TIMEOUT):
    return _list(cfg, "/qualityprofile", timeout=timeout)


def root_folders(cfg, timeout=DEFAULT_TIMEOUT):
    return _list(cfg, "/rootfolder", timeout=timeout)


def _entry_names(payload):
    """Every name or path basename in a Whisparr filesystem listing.

    Whisparr/Radarr have answered with a flat list of entries and with a
    `{directories, files}` object; collecting both keeps the probe tolerant of
    that shape difference.
    """
    names = set()

    def visit(value):
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            for key in ("directories", "files", "items", "entries"):
                if key in value:
                    visit(value[key])
            text = value.get("name")
            if not isinstance(text, str):
                text = value.get("path")
            if isinstance(text, str) and text:
                names.add(path_marker.name(text))
        elif isinstance(value, str) and value:
            names.add(path_marker.name(value))

    visit(payload)
    return names


def filesystem_names(cfg, path, timeout=DEFAULT_TIMEOUT):
    """The entry names Whisparr lists under `path`, files included."""
    query = urllib.parse.urlencode(
        {
            "path": str(path or ""),
            "includeFiles": "true",
            "allowFoldersWithoutTrailingSlashes": "true",
        }
    )
    data = call(cfg, "GET", "/filesystem?" + query, timeout=timeout)
    if not isinstance(data, (list, dict)):
        raise PluginError("whisparr.badResponse", status=200)
    return _entry_names(data)


def tags(cfg, timeout=DEFAULT_TIMEOUT):
    """`GET /tag`: the labels a movie can carry inside Whisparr."""
    return _list(cfg, "/tag", timeout=timeout)


def movie_by_stash_id(cfg, stash_id, timeout=DEFAULT_TIMEOUT):
    """The movie Whisparr already holds for a StashDB scene, or None."""
    wanted = urllib.parse.quote(str(stash_id or "").strip(), safe="")
    if not wanted:
        return None
    movies = _list(cfg, "/movie?stashId=" + wanted, timeout=timeout)
    return movies[0] if movies else None


def movie(cfg, movie_id, timeout=DEFAULT_TIMEOUT):
    """One movie by its Whisparr id."""
    wanted = urllib.parse.quote(str(movie_id or "").strip(), safe="")
    if not wanted:
        return None
    data = call(cfg, "GET", "/movie/" + wanted, timeout=timeout)
    return data if isinstance(data, dict) else None


def add_movie(cfg, payload, timeout=DEFAULT_TIMEOUT):
    """`POST /movie`: add the scene by its StashDB id. Returns the new movie."""
    data = call(cfg, "POST", "/movie", payload, timeout=timeout)
    if not isinstance(data, dict):
        raise PluginError("whisparr.badResponse", status=200)
    return data


def search_movie(cfg, movie_id, timeout=DEFAULT_TIMEOUT):
    """`POST /command` MoviesSearch: the explicit search a retry also uses."""
    return call(
        cfg,
        "POST",
        "/command",
        {"name": "MoviesSearch", "movieIds": [movie_id]},
        timeout=timeout,
    )


def movie_file(movie):
    """The movie's imported file path (Whisparr's namespace), or None."""
    found = (movie or {}).get("movieFile")
    if not isinstance(found, dict):
        return None
    path = str(found.get("path") or "").strip()
    return path or None


def require_enabled(cfg):
    """A push needs the switch on and a complete endpoint pair."""
    if not enabled(cfg):
        raise PluginError("whisparr.disabled")
    if not configured(cfg):
        raise PluginError("whisparr.notConfigured")


def movies(cfg, timeout=DEFAULT_TIMEOUT):
    """`GET /movie`: every movie, for the poller's one-request pass."""
    return _list(cfg, "/movie", timeout=timeout)


def queue(cfg, timeout=DEFAULT_TIMEOUT):
    """`GET /queue`: the active downloads, newest first.

    Unlike `/movie`, the queue answers a paged resource (`{page, records}`),
    so its entries are unwrapped here; the caller sees one list.
    """
    data = call(
        cfg,
        "GET",
        "/queue?page=1&pageSize=200&includeMovie=false",
        timeout=timeout,
    )
    if isinstance(data, dict):
        data = data.get("records")
    if not isinstance(data, list):
        raise PluginError("whisparr.badResponse", status=200)
    return [entry for entry in data if isinstance(entry, dict)]


def remove_queue_entry(cfg, queue_id, timeout=DEFAULT_TIMEOUT):
    """Cancel one queue entry: remove it from the client.

    The release is not blocklisted: cancelling means "not this time", not
    "this release is bad", and blocklisting it would make a later retry fail
    when that release is the only one available.
    """
    wanted = urllib.parse.quote(str(queue_id or "").strip(), safe="")
    if not wanted:
        return None
    return call(
        cfg,
        "DELETE",
        "/queue/{}?removeFromClient=true".format(wanted),
        timeout=timeout,
    )


def remove_movie(cfg, movie_id, delete_files=False, timeout=DEFAULT_TIMEOUT):
    """`DELETE /movie/{id}`: drop the movie, and its files only when asked.

    `deleteFiles` is explicit in Whisparr's API and defaults to false, so a
    removal that should keep the files sends the false. The movie is not
    added to the import exclusion list: the reader can push it again later.
    """
    wanted = urllib.parse.quote(str(movie_id or "").strip(), safe="")
    if not wanted:
        return None
    return call(
        cfg,
        "DELETE",
        "/movie/{}?deleteFiles={}&addImportExclusion=false".format(
            wanted, "true" if delete_files else "false"
        ),
        timeout=timeout,
    )


def set_monitored(cfg, movie_id, monitored, timeout=DEFAULT_TIMEOUT):
    """Turn a movie's monitoring on or off, keeping the rest of the record."""
    found = movie(cfg, movie_id, timeout=timeout)
    if not found:
        return None
    wanted = urllib.parse.quote(str(movie_id or "").strip(), safe="")
    found["monitored"] = bool(monitored)
    return call(cfg, "PUT", "/movie/" + wanted, found, timeout=timeout)


def ensure_tags(cfg, movie, tag_ids, timeout=DEFAULT_TIMEOUT):
    """Add the configured tags to a movie, keeping the ones it already has."""
    if not tag_ids:
        return movie
    found = movie if isinstance(movie, dict) else {}
    movie_id = str(found.get("id") or "").strip()
    if not movie_id:
        return found
    current = found.get("tags")
    current = list(current) if isinstance(current, list) else []
    merged = list(current)
    for tag in tag_ids:
        if tag not in merged:
            merged.append(tag)
    if merged == current:
        return found
    found["tags"] = merged
    call(
        cfg,
        "PUT",
        "/movie/" + urllib.parse.quote(movie_id, safe=""),
        found,
        timeout=timeout,
    )
    return found
