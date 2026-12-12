"""Pushing a magnet or .torrent URL to Transmission over its RPC endpoint.

Transmission has no login call: HTTP Basic auth (or none) guards the RPC
path, and the first request answers 409 with an `X-Transmission-Session-Id`
header that the retry has to echo. A custom reverse-proxy path is accepted as
the full RPC URL.
"""

import base64
import json
import urllib.error
import urllib.request

from ...adapters import net
from ...core import log
from ...core.errors import PluginError

RPC_PATH = "/transmission/rpc"
TORRENT_UA = "stashDiscoverLite/1.0"
TORRENT_MAX_BYTES = 10 * 1024 * 1024


def _fetch_torrent(url):
    """("magnet", url) or ("torrent", bytes) for one download URL.

    The URL is fetched by the plugin, not by Transmission: a redirect to a
    magnet or an indexer that only answers a browser is something the client's
    web fetch cannot follow, and the bytes can be handed over instead. Python
    refuses a non-http(s) redirect before any redirect hook runs, so the
    Location of that answer is read from the error itself.
    """
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": TORRENT_UA,
            "Accept": "application/x-bittorrent, application/octet-stream",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = response.read(TORRENT_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        location = ""
        if exc.headers is not None:
            location = str(
                exc.headers.get("Location") or exc.headers.get("URI") or ""
            ).strip()
        if location and not location.lower().startswith(
            ("http://", "https://", "ftp://")
        ):
            return "magnet", location
        raise
    if len(data) > TORRENT_MAX_BYTES:
        raise PluginError("transmission.torrentTooLarge")
    if not data:
        raise PluginError("transmission.torrentEmpty")
    if not data.startswith(b"d"):
        raise PluginError("transmission.torrentInvalid")
    return "torrent", data


def rpc_url(base_url):
    """The RPC endpoint: the configured URL or its `/transmission/rpc` tail."""
    url = (base_url or "").strip().rstrip("/")
    if url.endswith("/rpc") or url.endswith("/transmission/rpc"):
        return url
    return url + RPC_PATH


def _headers(session_id, username, password):
    headers = {"Content-Type": "application/json"}
    if session_id:
        headers["X-Transmission-Session-Id"] = session_id
    if username or password:
        token = base64.b64encode(
            "{}:{}".format(username, password).encode("utf-8")
        ).decode("ascii")
        headers["Authorization"] = "Basic " + token
    return headers


def _session_id(headers):
    try:
        return str(headers.get("X-Transmission-Session-Id") or "")
    except AttributeError:
        for key, value in (headers or {}).items():
            if key.lower() == "x-transmission-session-id":
                return str(value or "")
    return ""


def call(base_url, username, password, payload, timeout=15):
    """One RPC call, doing the 409 session handshake once: (status, body)."""
    url = rpc_url(base_url)
    status, body, headers = net.request(
        url,
        method="POST",
        data=json.dumps(payload),
        headers=_headers("", username, password),
        timeout=timeout,
    )
    if status != 409:
        return status, body
    session = _session_id(headers)
    if not session:
        return status, body
    status, body, _ = net.request(
        url,
        method="POST",
        data=json.dumps(payload),
        headers=_headers(session, username, password),
        timeout=timeout,
    )
    return status, body


def _payload(body):
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


STATUS_FIELDS = (
    "id",
    "hashString",
    "name",
    "percentDone",
    "rateDownload",
    "eta",
    "status",
    "downloadDir",
    "error",
    "errorString",
)


def statuses(base_url, username, password, hashes=None):
    """The torrents' current state, one dict each (`torrent-get`).

    `hashes` narrows the answer to the torrents the ledger tracks; without it
    every torrent comes back, which is what an untracked row needs to be
    claimed by download directory or name.
    """
    arguments = {"fields": list(STATUS_FIELDS)}
    wanted = [str(item) for item in (hashes or []) if str(item or "").strip()]
    if wanted:
        arguments["ids"] = wanted
    status, body = call(
        base_url,
        username,
        password,
        {"method": "torrent-get", "arguments": arguments},
    )
    data = _payload(body)
    if status != 200 or data is None or str(data.get("result") or "") != "success":
        raise RuntimeError("transmission status read failed: HTTP {}".format(status))
    torrents = (data.get("arguments") or {}).get("torrents") or []
    return [item for item in torrents if isinstance(item, dict)]


def default_save_path(base_url, username, password):
    """The daemon's download directory, or "" when it cannot be read."""
    try:
        status, body = call(
            base_url,
            username,
            password,
            {"method": "session-get"},
            timeout=10,
        )
        data = _payload(body) if status == 200 else None
        return str(
            ((data or {}).get("arguments") or {}).get("download-dir") or ""
        ).strip()
    except Exception:
        return ""


def _control(base_url, username, password, method, ids, extra=None):
    """One torrent-control call (`torrent-stop`, `torrent-start`, …).

    The answer's `result` is the only thing trusted; a failed one names the
    client's own word for it.
    """
    arguments = {
        "ids": [str(item) for item in (ids or []) if str(item or "").strip()]
    }
    if extra:
        arguments.update(extra)
    status, body = call(
        base_url,
        username,
        password,
        {"method": method, "arguments": arguments},
    )
    data = _payload(body)
    result = str((data or {}).get("result") or "")
    if status != 200 or data is None or result != "success":
        raise PluginError(
            "common.errorResponse",
            product="Transmission",
            description=result or body[:100] or "HTTP {}".format(status),
        )
    return True


def pause(base_url, username, password, ids):
    """Stops the torrents; Transmission calls it `torrent-stop`."""
    return _control(base_url, username, password, "torrent-stop", ids)


def resume(base_url, username, password, ids):
    return _control(base_url, username, password, "torrent-start", ids)


def remove(base_url, username, password, ids, delete_files=False):
    """Removes the torrent(s); `delete_files` also takes the downloaded data."""
    return _control(
        base_url,
        username,
        password,
        "torrent-remove",
        ids,
        {"delete-local-data": bool(delete_files)},
    )


def push(base_url, username, password, source, savepath="", options=None):
    """Add one torrent; raises PluginError unless Transmission accepted it.

    The answer names the torrent (`torrent-added`, or `torrent-duplicate` when
    it was already there): its `hashString` is what the ledger records.
    """
    text = str(source or "").strip()
    args = {}
    if text.lower().startswith("magnet:"):
        # A real magnet is Transmission's to parse.
        args["filename"] = text
    elif text.lower().startswith(("http://", "https://")):
        try:
            kind, value = _fetch_torrent(text)
        except PluginError:
            raise
        except Exception as exc:  # noqa: BLE001 - the answer names the reason
            raise PluginError(
                "transmission.fetchFailed", detail=str(exc)[:200]
            ) from exc
        if kind == "magnet":
            args["filename"] = value
        else:
            args["metainfo"] = base64.b64encode(value).decode("ascii")
    else:
        args["filename"] = text
    if savepath:
        args["download-dir"] = savepath
    options = options or {}
    if options.get("startNow") is False:
        args["paused"] = True
    if options.get("sequential"):
        args["sequentialDownload"] = True
    labels = [
        str(label).strip()
        for label in (options.get("labels") or [])
        if str(label or "").strip()
    ]
    if labels:
        args["labels"] = labels
    status, body = call(
        base_url,
        username,
        password,
        {"method": "torrent-add", "arguments": args},
    )
    data = _payload(body)
    result = str((data or {}).get("result") or "")
    if status != 200 or data is None or result != "success":
        raise PluginError(
            "transmission.addFailed",
            status=status,
            detail=(result or body[:100] or "error"),
        )
    arguments = data.get("arguments") or {}
    added = (
        arguments.get("torrent-added")
        or arguments.get("torrent-duplicate")
        or {}
    )
    log.info("Transmission accepted the torrent")
    if not isinstance(added, dict):
        return {}
    return {
        "hash": str(added.get("hashString") or ""),
        "id": added.get("id") or "",
    }
