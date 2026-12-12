"""The settings page's Test button.

One check, returning its own row; the frontend draws the tick or cross and
turns the message objects into sentences in the UI language:

    qbittorrent  login → app/version, plus the default save path

The indexer is tested through `indexer_check`, which picks Jackett's caps
probe or Prowlarr's status probe from the provider. A stash-box is not tested
either — Stash owns its connection, and this plugin reads the box only through
the cached catalog.

`detail` and `hint` are `{"code", "params"}` objects, or — for a third-party
response body, which is data and not text — a plain string that is shown as-is.
A success uses `common.ready`, `common.titled` or `common.reachable`, with the
product name as a parameter.
"""

import json
import time
import urllib.parse
import xml.etree.ElementTree as ET

from ..adapters import net
from ..core.messages import message
from ..services.downloader import qbittorrent, transmission
from ..services.downloader import specs as downloader_specs
from ..services.indexer import specs as indexer_specs
from ..services.indexer import torznab


def _host_of(url):
    # The netloc can carry `user:pass@`; a message shows the host alone.
    try:
        parts = urllib.parse.urlparse(url)
    except Exception:
        return url
    if not parts.hostname:
        return parts.netloc or url
    host = parts.hostname
    if ":" in host:
        host = "[{}]".format(host)
    return "{}:{}".format(host, parts.port) if parts.port else host


def _body_hint(body):
    """A response body is shown verbatim, or not at all."""
    return body[:150] or None


def _local_name(tag):
    """The element name without its namespace, so torznab's NS is optional."""
    return str(tag).rsplit("}", 1)[-1]


def _torznab_probe(
    url,
    key,
    timeout,
    *,
    prefix,
    require_key,
    product,
    missing,
):
    """A Torznab `t=caps` check, shared by Jackett and a generic endpoint.

    `(ok, detail, hint)`; a missing URL (or key, when required) fails with
    `missing` and sends no request. `detail`/`hint` are message objects (or a
    third-party body, shown as-is).
    """
    url = (url or "").strip().rstrip("/")
    key = (key or "").strip()
    if not url or (require_key and not key):
        return False, missing, None
    sep = "&" if "?" in url else "?"
    caps = f"{url}{sep}t=caps"
    if key:
        caps += f"&apikey={urllib.parse.quote(key)}"
    status, body, _ = net.request(caps, timeout=timeout)
    host = _host_of(url)
    if status == 200:
        # A 200 does not mean success: Torznab answers errors with a 200 and
        # an <error> document (Jackett does for a bad API key), and a wrong
        # host or port can answer with something that is not Torznab at all.
        # The body is what tells them apart.
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            # A web page (a NAS UI, a proxy login) is not Torznab either.
            return False, message(f"{prefix}.notTorznab"), None
        name = _local_name(root.tag)
        if name == "error":
            description = (root.get("description") or "").strip()
            detail = message(
                "common.errorResponse",
                product=product,
                description=description or root.get("code") or "error",
            )
            return False, detail, None
        if name != "caps":
            return False, message(f"{prefix}.notTorznab"), None
        server = next(
            (child for child in root if _local_name(child.tag) == "server"),
            None,
        )
        title = (server.get("title") or "") if server is not None else ""
        detail = (
            message("common.titled", host=host, title=title)
            if title
            else message("common.reachable", host=host)
        )
        return True, detail, None
    if status in (401, 403):
        return (
            False,
            message("common.keyRejected", status=status),
            None,
        )
    if status == 0:
        return False, message("common.unreachable", host=host), _body_hint(body)
    return (
        False,
        message("common.httpStatus", status=status),
        _body_hint(body),
    )


def jackett_probe(url, key, timeout=8):
    """Jackett's Torznab caps check, with its URL completed to the endpoint."""
    return _torznab_probe(
        torznab.normalize_torznab_url(url or ""),
        key,
        timeout,
        prefix="jackett",
        require_key=True,
        product="Jackett",
        missing=message("common.missingConfig", product="Jackett"),
    )


def torznab_probe(url, key, timeout=8):
    """A generic Torznab endpoint's caps check; its key is optional."""
    return _torznab_probe(
        url,
        key,
        timeout,
        prefix="torznab",
        require_key=False,
        product="Torznab",
        missing=message("common.missingConfig", product="Torznab"),
    )


def prowlarr_probe(url, key, timeout=8):
    """Prowlarr's `system/status` check, shared by the manual and auto tests.

    `(ok, detail, hint)`. A missing URL fails with the same sentence the manual
    row uses and sends no request; a missing key is allowed (Prowlarr may
    disable authentication for local addresses). A 200 that is not JSON is not
    Prowlarr (a proxy login page, say), so the body decides.
    """
    base = (url or "").strip().rstrip("/")
    for suffix in ("/api/v1", "/api"):
        if base.lower().endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
    key = (key or "").strip()
    if not base:
        return False, message("common.missingConfig", product="Prowlarr"), None
    host = _host_of(base)
    status, body, _ = net.request(
        f"{base}/api/v1/system/status",
        headers={"X-Api-Key": key} if key else None,
        timeout=timeout,
    )
    if status == 200:
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return (
                False,
                message(
                    "common.errorResponse",
                    product="Prowlarr",
                    description=body[:150],
                ),
                None,
            )
        version = str(data.get("version") or "?")
        return (
            True,
            message(
                "common.ready", host=host, product="Prowlarr", version=version
            ),
            None,
        )
    if status in (401, 403):
        return (
            False,
            message("common.keyRejected", status=status),
            None,
        )
    if status == 0:
        return False, message("common.unreachable", host=host), _body_hint(body)
    return (
        False,
        message("common.httpStatus", status=status),
        _body_hint(body),
    )


def qbittorrent_probe(url, user, password, timeout=8, token=""):
    """The qBittorrent WebUI login check, shared by the manual and auto tests.

    `(ok, detail, hint)`. Credentials follow the cookie login across versions;
    an API key (5.2+) is stateless and is sent as `Authorization: Bearer`.
    """
    url = (url or "").strip().rstrip("/")
    if not url:
        return False, message("common.missingConfig", product="qBittorrent"), None
    host = _host_of(url)
    if token:
        status, body, _ = net.request(
            f"{url}/api/v2/app/version",
            headers={"Authorization": "Bearer " + token},
            timeout=timeout,
        )
        if status in (401, 403):
            return (
                False,
                message("qbittorrent.loginRefused", status=status),
                message("qbittorrent.loginRefusedHint"),
            )
        if status == 0:
            return (
                False,
                message("common.unreachable", host=host),
                _body_hint(body),
            )
        if status != 200:
            return (
                False,
                message("qbittorrent.loginFailed", status=status, detail=body[:100]),
                None,
            )
        return (
            True,
            message(
                "common.ready",
                host=host,
                product="qBittorrent",
                version=body.strip() or "?",
            ),
            None,
        )
    status, body, headers = net.request(
        f"{url}/api/v2/auth/login", method="POST",
        data={"username": user, "password": password}, timeout=timeout,
    )
    if status == 403:
        return (
            False,
            message("qbittorrent.loginRefused", status=status),
            message("qbittorrent.loginRefusedHint"),
        )
    if status == 0:
        return False, message("common.unreachable", host=host), _body_hint(body)
    if not (status == 204 or (status == 200 and body.strip() == "Ok.")):
        return (
            False,
            message("qbittorrent.loginFailed", status=status, detail=body[:100]),
            message("qbittorrent.checkCredentials"),
        )
    cookie = qbittorrent.session_cookie(headers)
    if not cookie:
        return (
            False,
            message("qbittorrent.noCookie"),
            message("qbittorrent.noCookieHint"),
        )
    header = {"Cookie": cookie}
    status, body, _ = net.request(
        f"{url}/api/v2/app/version", headers=header, timeout=timeout
    )
    if status != 200:
        return (
            False,
            message("qbittorrent.sessionRejected", status=status),
            message("qbittorrent.sessionRejectedHint"),
        )
    version = body.strip() or "?"
    return (
        True,
        message("common.ready", host=host, product="qBittorrent", version=version),
        None,
    )


def transmission_probe(url, user, password, timeout=8, token=""):
    """Transmission's `session-get`, shared by the manual and auto tests.

    `(ok, detail, hint)`. The RPC handshake happens inside `transmission.call`;
    an empty account is normal (Transmission may not require auth).
    """
    base = (url or "").strip().rstrip("/")
    if not base:
        return False, message("common.missingConfig", product="Transmission"), None
    host = _host_of(base)
    status, body = transmission.call(
        base,
        user,
        password,
        {"method": "session-get"},
        timeout=timeout,
    )
    if status == 200:
        data = _json_object(body)
        result = str((data or {}).get("result") or "")
        if data is None or result != "success":
            return (
                False,
                message(
                    "common.errorResponse",
                    product="Transmission",
                    description=result or body[:150],
                ),
                None,
            )
        version = str((data.get("arguments") or {}).get("version") or "?")
        return (
            True,
            message(
                "common.ready",
                host=host,
                product="Transmission",
                version=version,
            ),
            None,
        )
    if status in (401, 403):
        return (
            False,
            message("transmission.authFailed", status=status),
            message("transmission.authFailedHint"),
        )
    if status == 0:
        return False, message("common.unreachable", host=host), _body_hint(body)
    return (
        False,
        message("common.httpStatus", status=status),
        _body_hint(body),
    )


def _json_object(body):
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _detail_version(detail):
    """The version a probe put in its success message, or ""."""
    if not isinstance(detail, dict):
        return ""
    params = detail.get("params")
    return str(params.get("version") or "") if isinstance(params, dict) else ""


def _jackett_base(url):
    """The Jackett root, from either a base address or a Torznab endpoint."""
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return ""
    lowered = raw.lower()
    marker = "/api/v2.0"
    at = lowered.find(marker)
    if at != -1:
        return raw[:at].rstrip("/")
    for suffix in ("/torznab/api", "/torznab", "/api"):
        if lowered.endswith(suffix):
            return raw[: -len(suffix)].rstrip("/")
    return raw


def _jackett_version(url, key, timeout=8):
    """Jackett's own version (`app_version`), which its caps do not carry."""
    base = _jackett_base(url)
    if not base:
        return ""
    path = "/api/v2.0/server/config"
    if key:
        path += "?apikey=" + urllib.parse.quote(key)
    status, body, _ = net.request(base + path, timeout=timeout)
    if status != 200:
        return ""
    data = _json_object(body)
    return str((data or {}).get("app_version") or "").strip()


def _timeout(value, fallback=8):
    try:
        seconds = int(str(value or "").strip())
    except (TypeError, ValueError):
        return fallback
    if seconds <= 0:
        return fallback
    return max(1, min(15, seconds))


def indexer_check(ctx):
    """One indexer check: the provider the payload names, else the saved one.

    The payload's values win over the saved settings (a field that was just
    saved is what gets checked); an explicit empty value is checked as empty
    rather than falling back.
    """
    cfg = ctx.config

    def value(name, *keys, default=""):
        raw = ctx.raw_arg(name, None)
        if raw is not None:
            return str(raw or "")
        for key in keys:
            found = str(cfg.get(key) or "")
            if found:
                return found
        return default

    kind = value("type", "indexerType", default="jackett").strip().lower()
    found = indexer_specs.SPECS.get(kind)
    timeout = _timeout(ctx.raw_arg("timeout", 8))
    version = ""
    if found is None:
        ok, detail, hint = (
            False,
            message("indexer.unsupported", type=kind),
            None,
        )
    else:
        url = value("url", found["url_key"])
        key = value("key", found["key_key"])
        probes = {
            "jackett": jackett_probe,
            "prowlarr": prowlarr_probe,
            "torznab": torznab_probe,
        }
        probe = probes[found["probe"]]
        ok, detail, hint = probe(url, key, timeout=timeout)
        if ok:
            version = _detail_version(detail)
            if kind == "jackett":
                version = _jackett_version(url, key, timeout)
    return {
        "mode": "test_indexer",
        "state": "ok" if ok else "fail",
        "detail": detail,
        "hint": hint,
        "version": version,
        "checked_at": int(time.time() * 1000),
    }


def downloader_check(ctx):
    """One downloader check: the provider the payload names, else the saved one.

    The payload's values win over the saved settings (a field that was just
    saved is what gets checked; an explicit empty value is checked as empty).
    """
    cfg = ctx.config

    def pick(name, key, default=""):
        raw = ctx.raw_arg(name, None)
        return str(raw or "") if raw is not None else str(cfg.get(key) or default)

    kind = pick("type", "downloaderType", "qbittorrent").strip().lower()
    found = downloader_specs.SPECS.get(kind)
    timeout = _timeout(ctx.raw_arg("timeout", 8))
    token = ""
    if not kind:
        ok, detail, hint = False, message("downloader.notConfigured"), None
    elif found is None:
        ok, detail, hint = (
            False,
            message("downloader.unsupported", type=kind),
            None,
        )
    else:
        probes = {
            "qbittorrent": qbittorrent_probe,
            "transmission": transmission_probe,
        }
        probe = probes[found["probe"]]
        token = ""
        if kind == "qbittorrent" and (
            pick("auth_mode", "qbittorrentAuthMode", "credential")
            .strip()
            .lower()
            == "token"
        ):
            token = pick("token", "qbittorrentToken").strip()
        ok, detail, hint = probe(
            pick("url", found["url_key"]),
            pick("username", found["user_key"]),
            pick("password", found["password_key"]),
            timeout=timeout,
            token=token,
        )
    # The probe already read the version as part of its answer; do not ask a
    # second time (and do not make a token-only setup depend on a login).
    version = _detail_version(detail) if ok else ""
    return {
        "mode": "test_downloader",
        "state": "ok" if ok else "fail",
        "detail": detail,
        "hint": hint,
        "version": version,
        "checked_at": int(time.time() * 1000),
    }
