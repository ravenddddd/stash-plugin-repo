"""Pushing a magnet or a .torrent URL to qBittorrent."""

import json
import re
import urllib.parse

from ...adapters import net
from ...core import log
from ...core.errors import PluginError
from ...core.urls import redact_source


def session_cookie(headers):
    """qBittorrent ≤5.1 sends `SID=…`, 5.2+ renamed the session cookie to
    `QBT_SID_<port>` (and may split Set-Cookie across header lines). Collect
    every SID-bearing cookie pair instead of hard-coding the old name."""
    lines = []
    try:
        lines = headers.get_all("Set-Cookie") or []
    except AttributeError:
        for key, value in (headers or {}).items():
            if key.lower() == "set-cookie":
                lines.append(value)
    pairs = []
    for line in lines:
        # a server may combine several cookies into one header line
        for part in re.split(r",\s*(?=[^=;,\s]+=)", line or ""):
            match = re.match(r"\s*([^=;,\s]+)=([^;,]*)", part)
            if not match:
                continue
            if "SID" in match.group(1).upper():
                pairs.append(f"{match.group(1)}={match.group(2)}")
    return "; ".join(pairs)


def _login(base_url, username, password):
    status, body, headers = net.request(
        f"{base_url}/api/v2/auth/login",
        method="POST",
        data={"username": username, "password": password},
        timeout=15,
    )
    # qBittorrent ≤5.2: 200 + "Ok."; qBittorrent 5.3: 204 with an empty body
    # and the session cookie in Set-Cookie. Testing for 200 alone turned a
    # successful login into a failure.
    if status == 204 or (status == 200 and body.strip() == "Ok."):
        cookie = session_cookie(headers)
        if cookie:
            return cookie
        raise PluginError("qbittorrent.noCookie")
    raise PluginError(
        "qbittorrent.loginFailed", status=status, detail=body[:100]
    )


def _auth_headers(base_url, username, password, token=""):
    """The auth the request carries: an API key, or a session cookie."""
    if token:
        return {"Authorization": "Bearer " + token}
    return {"Cookie": _login(base_url, username, password)}


def statuses(base_url, username, password, hashes=None, token=""):
    """The torrents' current state, one dict each (`/torrents/info`).

    `hashes` narrows the answer to the torrents the ledger tracks; without it
    the whole list comes back, which is what an untracked row needs to be
    claimed by save path or name.
    """
    headers = _auth_headers(base_url, username, password, token)
    query = ""
    wanted = [str(item) for item in (hashes or []) if str(item or "").strip()]
    if wanted:
        query = "?hashes=" + "|".join(wanted)
    status, body, _ = net.request(
        f"{base_url}/api/v2/torrents/info{query}",
        headers=headers,
        timeout=15,
    )
    if status != 200:
        raise RuntimeError(f"qBittorrent info failed: HTTP {status}")
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise RuntimeError("qBittorrent info was not JSON") from exc
    return [item for item in data or [] if isinstance(item, dict)]


def list_directory(base_url, username, password, path, token=""):
    """The entries under a folder, as the client sees them.

    qBittorrent exposes this for its own save-path picker; it is the only way
    to ask a client "what is in that folder", and the path-connectivity test
    needs exactly that. Older builds (and some reverse proxies) may not have
    the endpoint at all.
    """
    headers = _auth_headers(base_url, username, password, token)
    query = urllib.parse.urlencode({"dirPath": path, "mode": "all"})
    status, body, _ = net.request(
        f"{base_url}/api/v2/app/getDirectoryContent?{query}",
        headers=headers,
        timeout=15,
    )
    if status == 404:
        raise RuntimeError("directory listing is not available")
    if status != 200:
        raise RuntimeError(f"qBittorrent listing failed: HTTP {status}")
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise RuntimeError("qBittorrent listing was not JSON") from exc
    return [str(item) for item in data or [] if isinstance(item, str)]


def default_save_path(base_url, username, password, token=""):
    """The instance's default save path, or "" when it cannot be read.

    The push uses it as the base of the per-scene folder; a failure here only
    costs the exact save-path match, not the push.
    """
    try:
        headers = _auth_headers(base_url, username, password, token)
        status, body, _ = net.request(
            f"{base_url}/api/v2/app/preferences",
            headers=headers,
            timeout=10,
        )
        data = json.loads(body) if status == 200 else None
        return str((data or {}).get("save_path") or "").strip()
    except Exception:
        return ""


def _control(base_url, username, password, paths, form, token=""):
    """One torrents call, trying each path qBittorrent has named it by.

    qBittorrent 5 renamed pause/resume to stop/start; 4.x only knows the old
    names, so the first 404 moves on to the next. Any other failure is the
    client's answer and is reported as it came.
    """
    headers = _auth_headers(base_url, username, password, token)
    status, body = 0, ""
    for path in paths:
        status, body, _ = net.request(
            f"{base_url}/api/v2/torrents/{path}",
            method="POST",
            data=form,
            headers=headers,
            timeout=15,
        )
        if status == 200:
            return True
        if status != 404:
            break
    raise PluginError(
        "qbittorrent.actionFailed", status=status, detail=(body or "")[:100]
    )


def pause(base_url, username, password, hashes, token=""):
    return _control(
        base_url,
        username,
        password,
        ("stop", "pause"),
        _hashes_form(hashes),
        token,
    )


def resume(base_url, username, password, hashes, token=""):
    return _control(
        base_url,
        username,
        password,
        ("start", "resume"),
        _hashes_form(hashes),
        token,
    )


def remove(base_url, username, password, hashes, delete_files=False, token=""):
    form = _hashes_form(hashes)
    form["deleteFiles"] = "true" if delete_files else "false"
    headers = _auth_headers(base_url, username, password, token)
    status, body, _ = net.request(
        f"{base_url}/api/v2/torrents/delete",
        method="POST",
        data=form,
        headers=headers,
        timeout=15,
    )
    if status != 200:
        raise PluginError(
            "qbittorrent.actionFailed", status=status, detail=(body or "")[:100]
        )
    return True


def _hashes_form(hashes):
    """qBittorrent takes several torrents in one `|`-separated field."""
    return {"hashes": "|".join(str(item) for item in (hashes or []) if str(item or ""))}


def _added(status, body):
    """`(accepted, added id)` for an add answer.

    qBittorrent ≤5.2 answers 200 with "Ok."/"Fails."; 5.3 answers 202 with a
    JSON summary, and an empty added_torrent_ids with pending_count > 0 still
    means the torrent was queued and will appear a moment later. Only a
    summary where everything failed counts as a failure.
    """
    accepted = 200 <= status < 300
    added = ""
    if accepted and status == 202:
        try:
            summary = json.loads(body)
            accepted = not (
                int(summary.get("failure_count") or 0) > 0
                and int(summary.get("pending_count") or 0) == 0
                and int(summary.get("success_count") or 0) == 0
            )
            ids = summary.get("added_torrent_ids") or []
            if isinstance(ids, list) and ids and isinstance(ids[0], str):
                added = ids[0]
        except (AttributeError, TypeError, ValueError):
            pass
    elif accepted and status == 200:
        # qBittorrent ≤5.2 answers a rejected add with 200 and "Fails." —
        # the same body `_login` already reads as a failure. An empty or
        # unknown body stays a success: some versions answer 200 with
        # nothing and rejecting them would break those pushes.
        if (body or "").strip().lower().startswith("fail"):
            accepted = False
    return accepted, added


def push(base_url, username, password, source, savepath="", options=None, token=""):
    """Add one torrent; raises PluginError unless qBittorrent accepted it.

    `options` is the resolved download policy's qB half: the category (the
    path comes from it — autoTMM is always on and no save path is sent), the
    free tags plus the claim tag, and the three add flags. Returns what the
    client said about the new torrent: qBittorrent 5.3 may answer with its id
    (the summary's `added_torrent_ids`), older versions say only "Ok." and
    leave it to the caller to find the torrent afterwards.
    """
    options = options or {}
    headers = _auth_headers(base_url, username, password, token)

    form_data = {"urls": source, "autoTMM": "true"}
    category = str(options.get("category") or "").strip()
    if category:
        form_data["category"] = category
    tags = [
        str(tag).strip()
        for tag in (options.get("tags") or [])
        if str(tag or "").strip()
    ]
    if tags:
        form_data["tags"] = ",".join(tags)
    if options.get("startNow") is False:
        # qBittorrent 4.x reads `paused`, 5.x reads `stopped`; the other is
        # ignored, so both are sent rather than guessing the version.
        form_data["paused"] = "true"
        form_data["stopped"] = "true"
    if options.get("sequential"):
        form_data["sequentialDownload"] = "true"
    if options.get("firstLast"):
        form_data["firstLastPiecePrio"] = "true"

    status, body, _ = net.request(
        f"{base_url}/api/v2/torrents/add",
        method="POST",
        data=form_data,
        headers=headers,
        timeout=15,
    )
    accepted, added = _added(status, body)
    if not accepted:
        raise PluginError(
            "qbittorrent.addFailed", status=status, detail=body[:200]
        )
    log.info(f"Pushed to qBittorrent: {redact_source(source)[:60]}...")
    return {"hash": added}


def version(base_url, username, password, token=""):
    """The instance's application version, e.g. "v4.6.2"; "" if unreadable.

    The policy editor reads it to decide whether the sequential-download
    switches exist on this build; an unknown version leaves them enabled.
    """
    headers = _auth_headers(base_url, username, password, token)
    status, body, _ = net.request(
        f"{base_url}/api/v2/app/version",
        headers=headers,
        timeout=10,
    )
    return body.strip() if status == 200 else ""


def categories(base_url, username, password, token=""):
    """The instance's categories: [{name, savePath}], and its default path.

    qBittorrent keeps a category's download path; the profile editor reads
    this to show where the files will land. A category may carry an empty
    path, in which case the default save path is what autoTMM uses.
    """
    headers = _auth_headers(base_url, username, password, token)
    status, body, _ = net.request(
        f"{base_url}/api/v2/torrents/categories",
        headers=headers,
        timeout=10,
    )
    rows = []
    if status == 200:
        try:
            data = json.loads(body)
        except ValueError:
            data = {}
        for name, entry in (data or {}).items():
            if not isinstance(entry, dict):
                continue
            rows.append(
                {
                    "name": str(name),
                    "savePath": str(entry.get("savePath") or "").strip(),
                }
            )
    return {
        "categories": sorted(rows, key=lambda item: item["name"].lower()),
        "defaultPath": default_save_path(base_url, username, password),
    }


def remove_tags(base_url, username, password, hashes, tags, token=""):
    """Removes tags from the named torrents; the tags stay in qB's list until
    no torrent uses them."""
    names = [str(tag) for tag in (tags or []) if str(tag or "").strip()]
    if not hashes or not names:
        return False
    headers = _auth_headers(base_url, username, password, token)
    form = _hashes_form(hashes)
    form["tags"] = ",".join(names)
    status, _body, _ = net.request(
        f"{base_url}/api/v2/torrents/removeTags",
        method="POST",
        data=form,
        headers=headers,
        timeout=10,
    )
    return 200 <= status < 300


def delete_tags(base_url, username, password, tags, token=""):
    """Deletes tag definitions from qB's global tag list (4.6+).

    On 4.6 and later a tag is its own object: removing it from a torrent
    leaves the name in the tag menu. Older versions have no such list, so
    their answer is a 404 and the caller treats it as "nothing to delete".
    """
    names = [str(tag) for tag in (tags or []) if str(tag or "").strip()]
    if not names:
        return False
    headers = _auth_headers(base_url, username, password, token)
    status, _body, _ = net.request(
        f"{base_url}/api/v2/torrents/deleteTags",
        method="POST",
        data={"tags": ",".join(names)},
        headers=headers,
        timeout=10,
    )
    return 200 <= status < 300


# The per-scene tag a hashless push uses to find its torrent again.
CLAIM_TAG = re.compile(r"^sdl-[0-9a-f]{8}$")


def cleanup_claim_tags(base_url, username, password, token=""):
    """Deletes claim tags qB still lists but no torrent carries.

    The tag menu keeps a claim tag after its torrent is gone or the tag was
    removed. Only this plugin's per-scene names match, and a name any
    torrent still uses is left alone. Returns the names it deleted.
    """
    headers = _auth_headers(base_url, username, password, token)
    status, body, _ = net.request(
        f"{base_url}/api/v2/torrents/tags", headers=headers, timeout=10
    )
    if not 200 <= status < 300:
        return []
    try:
        names = json.loads(body or "[]")
    except ValueError:
        return []
    candidates = [
        str(name) for name in names or [] if CLAIM_TAG.match(str(name))
    ]
    if not candidates:
        return []
    status, body, _ = net.request(
        f"{base_url}/api/v2/torrents/info", headers=headers, timeout=20
    )
    if not 200 <= status < 300:
        return []
    try:
        torrents = json.loads(body or "[]")
    except ValueError:
        return []
    used = set()
    for entry in torrents or []:
        for tag in str((entry or {}).get("tags") or "").split(","):
            if tag.strip():
                used.add(tag.strip())
    stale = [name for name in candidates if name not in used]
    if not stale:
        return []
    return (
        stale
        if delete_tags(base_url, username, password, stale, token=token)
        else []
    )
