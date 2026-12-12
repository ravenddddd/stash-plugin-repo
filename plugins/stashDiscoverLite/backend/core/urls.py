"""The URLs the plugin hands to downloaders, as they may be stored or logged.

A search index answers with a download URL that carries its API key in the
query — Prowlarr and a generic Torznab endpoint append `apikey`, and Jackett
links carry `jackett_apikey`. The key is needed only for the request that
fetches the torrent or hands it to the downloader; a stored ledger row or a
pasted log does not need it, and either copy would leak the indexer key.
"""

import urllib.parse

# Query names that carry a credential, compared case-insensitively. Every
# other parameter is kept, so a redacted URL still names the release.
_SECRET_PARAMS = frozenset({"apikey", "jackett_apikey", "api_key"})


def host_of(value):
    """The lower-cased hostname of a URL, or "" when it cannot be read."""
    try:
        return (urllib.parse.urlsplit(str(value or "")).hostname or "").lower()
    except ValueError:
        return ""


def asset_path(value):
    """A Stash asset URL as the path the page loads it from.

    Stash answers image and screenshot URLs with its configured external
    origin; the plugin is served from that same origin, so the prefix goes. A
    relative path is returned unchanged, and an unreadable URL is left as it
    came rather than losing the image.
    """
    text = str(value or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        return text
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return text
    return parts.path + ("?" + parts.query if parts.query else "")


def redact_source(source):
    """`source` with its credentials removed.

    A magnet link, a URL with neither a secret query parameter nor userinfo,
    and anything that is not an HTTP(S) URL are returned unchanged. The path,
    host and every other query parameter survive, so a stored row still shows
    where the release came from; a `user:pass@` pair does not, because it is
    as much a credential as the key and would otherwise reach the ledger or a
    pasted log.
    """
    text = str(source or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        return text
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return text
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    kept = [
        (name, value)
        for name, value in pairs
        if name.lower() not in _SECRET_PARAMS
    ]
    userinfo = parts.username is not None or parts.password is not None
    if len(kept) == len(pairs) and not userinfo:
        return text
    # Rebuild the netloc without `user:pass@`; IPv6 hosts keep their brackets.
    host = parts.hostname or ""
    if ":" in host:
        host = "[{}]".format(host)
    if parts.port is not None:
        host = "{}:{}".format(host, parts.port)
    return urllib.parse.urlunsplit(
        (
            parts.scheme,
            host,
            parts.path,
            urllib.parse.urlencode(kept, doseq=True),
            parts.fragment,
        )
    )
