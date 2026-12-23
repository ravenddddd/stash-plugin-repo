"""Fetch a shop site's icon as a raster data URI.

The lookup prefers the page's touch icons and icon links, then falls back to
`/favicon.ico`. Requests are bounded in time and size, and redirects may stay
only on HTTP(S).
"""

from __future__ import annotations

import base64
import re
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any, Optional

from ..core.errors import PluginError

if TYPE_CHECKING:
    from ..entry.context import Ctx

MAX_PAGE_BYTES = 512 * 1024
MAX_ICON_BYTES = 1024 * 1024
MAX_ICON_LINKS = 5
PAGE_CHUNK = 16 * 1024
FETCH_TIMEOUT = 10
USER_AGENT = "Mozilla/5.0 (compatible; mangaTools icon fetcher)"
HEAD_END = b"</head"
DOMAIN_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


def http_url(url: str) -> urllib.parse.ParseResult | None:
    """Parse an HTTP(S) URL with a hostname and no credentials.

    Args:
        url: Candidate URL.

    Returns:
        The parsed URL, or None when it is not a safe HTTP(S) target.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    return parsed


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows only HTTP(S) redirects, with a bounded chain."""

    max_redirections = 5

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Optional[urllib.request.Request]:
        """Follow the redirect only when its target is HTTP(S)."""
        if http_url(newurl) is None:
            raise PluginError("assets.fetchFailed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(SafeRedirectHandler())


class _IconLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.touch: list[str] = []
        self.icons: list[str] = []

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if tag.lower() != "link":
            return
        values = {key.lower(): (value or "").strip() for key, value in attrs}
        href = values.get("href", "")
        if not href:
            return
        rel = values.get("rel", "").lower().split()
        if "apple-touch-icon" in rel or "apple-touch-icon-precomposed" in rel:
            self.touch.append(href)
        elif "icon" in rel:
            self.icons.append(href)


def parse_icon_links(html_text: str, page_url: str) -> list[str]:
    """Resolve icon links from a page, preferring touch icons.

    Args:
        html_text: Page HTML decoded as text.
        page_url: URL the page was served from.

    Returns:
        Absolute HTTP(S) icon URLs, in preference order.
    """
    parser = _IconLinks()
    parser.feed(html_text)
    seen: set[str] = set()
    out: list[str] = []
    for href in parser.touch + parser.icons:
        url = urllib.parse.urljoin(page_url, href)
        if http_url(url) is None or url in seen:
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= MAX_ICON_LINKS:
            break
    return out


def sniff_icon(data: bytes) -> str | None:
    """Answer the MIME type of a raster icon, or None for anything else.

    Args:
        data: Downloaded bytes.

    Returns:
        The MIME type for PNG, JPEG, GIF, WebP or ICO, else None.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    return None


def fetch_bytes(
    url: str, limit: int, stop_at_head: bool = False
) -> tuple[bytes, str] | None:
    """Fetch one URL with a size bound and HTTP(S)-only redirects.

    Args:
        url: URL to fetch.
        limit: Maximum number of body bytes to keep.
        stop_at_head: Stop reading once the closing head tag is seen.

    Returns:
        The body bytes and final URL, or None on failure or oversize.
    """
    if http_url(url) is None:
        return None
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"}
    )
    try:
        with OPENER.open(request, timeout=FETCH_TIMEOUT) as response:
            final_url = str(response.geturl())
            if http_url(final_url) is None:
                return None
            if stop_at_head:
                data = bytearray()
                while len(data) <= limit:
                    chunk = response.read(PAGE_CHUNK)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if HEAD_END in chunk.lower() or (
                        len(data) > len(HEAD_END)
                        and HEAD_END in bytes(data[-len(HEAD_END) :]).lower()
                    ):
                        break
                body = bytes(data)
            else:
                body = response.read(limit + 1)
    except (OSError, ValueError, PluginError):
        return None
    if len(body) > limit:
        return None
    return body, final_url


def icon_at_url(url: str) -> tuple[str, bytes] | None:
    """Fetch one candidate icon and validate its raster signature.

    Args:
        url: Candidate icon URL.

    Returns:
        The detected MIME type and bytes, or None when unusable.
    """
    fetched = fetch_bytes(url, MAX_ICON_BYTES)
    if fetched is None:
        return None
    data, _final_url = fetched
    mime = sniff_icon(data)
    return (mime, data) if mime else None


def icon_from_site_url(base_url: str) -> tuple[str, bytes] | None:
    """Find an icon through a page's links, then its favicon.ico fallback.

    Args:
        base_url: Site root URL ending with a slash.

    Returns:
        The detected MIME type and bytes, or None when no usable icon exists.
    """
    page = fetch_bytes(base_url, MAX_PAGE_BYTES, stop_at_head=True)
    if page is not None:
        data, final_url = page
        html_text = data.decode("utf-8", errors="replace")
        for url in parse_icon_links(html_text, final_url):
            found = icon_at_url(url)
            if found is not None:
                return found
    fallback = urllib.parse.urljoin(base_url, "/favicon.ico")
    return icon_at_url(fallback)


def normalize_fetch_domain(raw: Any) -> str:
    """Normalize one bare domain for an outbound request.

    Args:
        raw: Domain value from the operation arguments.

    Returns:
        The lowercased bare hostname, or "" when it is not a valid domain.
    """
    host = str(raw or "").strip().lower().rstrip(".")
    if not host or len(host) > 253 or not DOMAIN_RE.match(host):
        return ""
    return host


def fetch_icon_for_domain(raw: Any) -> tuple[str, bytes] | None:
    """Try HTTPS then HTTP for one shop domain.

    Args:
        raw: Domain value from the operation arguments.

    Returns:
        The detected MIME type and bytes, or None when the domain yields none.
    """
    host = normalize_fetch_domain(raw)
    if not host:
        return None
    for scheme in ("https", "http"):
        found = icon_from_site_url("{}://{}/".format(scheme, host))
        if found is not None:
            return found
    return None


def fetch(ctx: Ctx) -> dict[str, Any]:
    """Fetch the first usable site icon among the shop's domains.

    Args:
        ctx: Plugin invocation context carrying `domains`.

    Returns:
        A dictionary with `dataUrl` holding the image as a base64 data URI.
    """
    raw = ctx.arg("domains", [])
    domains = raw if isinstance(raw, list) else []
    for domain in domains:
        found = fetch_icon_for_domain(domain)
        if found is None:
            continue
        mime, data = found
        encoded = base64.b64encode(data).decode("ascii")
        return {"dataUrl": "data:{};base64,{}".format(mime, encoded)}
    raise PluginError("assets.fetchFailed")
