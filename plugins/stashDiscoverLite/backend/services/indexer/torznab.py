"""Torznab feeds: search results, caps and the indexer list.

Everything here is a pure function over a URL or an XML string, which is why
the parsing rules can be tested without a Jackett instance.
"""

import re
import urllib.parse
import xml.etree.ElementTree as ET

from ...core import log

# The result limit goes to Jackett as `limit` and also caps the payload after
# parsing: Jackett's own default is 100, so asking for the same number makes
# the count predictable and the local slice a guard for a source that ignores
# the parameter. The UI still pages through what arrives.
SEARCH_RESULT_LIMIT = 100

# Indexers may define their own ids beyond Newznab's four-digit space; M-Team
# for instance answers 100401. Up to nine digits keeps the value a plain int
# list while leaving room for those mappings.
_CATEGORY_RE = re.compile(r"^\d{1,9}(?:,\d{1,9})*$")
_INDEXER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_AGGREGATE_MARKER = "/indexers/all/results/torznab"

_NS = {"torznab": "http://torznab.com/schemas/2015/feed"}


def parse_torznab(xml_text):
    results = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        log.warn(f"Torznab XML parse error: {e}")
        return results

    channel = root.find("channel")
    if channel is None:
        return results

    for item in channel.findall("item"):
        title = (item.findtext("title") or "").strip()
        guid = (item.findtext("guid") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        size = 0
        try:
            size = int(item.findtext("size") or "0")
        except ValueError:
            pass

        seeders = leechers = None
        magnet = None
        tracker = None
        infohash = None
        download_volume = None
        for attr in item.findall("torznab:attr", _NS):
            name = attr.get("name", "")
            value = attr.get("value", "")
            if name == "seeders":
                try:
                    seeders = int(value)
                except ValueError:
                    pass
            elif name == "peers":
                try:
                    leechers = int(value)
                except ValueError:
                    pass
            elif name == "magneturl":
                magnet = value
            elif name == "infohash":
                infohash = value.strip()
            elif name == "downloadvolumefactor":
                try:
                    download_volume = float(value)
                except ValueError:
                    pass
            elif name == "tracker":
                tracker = value

        # An aggregate search tags each item with its indexer:
        #   <jackettindexer id="torrentdownload">TorrentDownload</jackettindexer>
        # The tag is unprefixed in most versions and <jackett:indexer> in a
        # few, so match on the local name. The information is already in the
        # response; reading it costs no extra request.
        indexer = None
        indexer_id = ""
        for child in item:
            if not isinstance(child.tag, str):
                continue
            if child.tag.rsplit("}", 1)[-1].lower().endswith("indexer"):
                indexer_id = (child.get("id") or "").strip()
                indexer = (child.text or "").strip() or indexer_id
                break

        if not magnet and link.startswith("magnet:"):
            magnet = link
        if not magnet and guid.startswith("magnet:"):
            magnet = guid
        if not infohash and magnet:
            match = re.search(r"urn:btih:([A-Za-z0-9]+)", magnet)
            if match:
                infohash = match.group(1)

        if not title and magnet:
            match = re.search(r"dn=([^&]+)", magnet)
            if match:
                title = urllib.parse.unquote_plus(match.group(1))

        results.append({
            "title": title,
            "magnet": magnet or "",
            "link": link or guid,
            "size": size,
            "size_human": human_size(size),
            "seeders": seeders if seeders is not None else -1,
            "leechers": leechers if leechers is not None else -1,
            "pub_date": pub_date,
            "indexer": indexer or tracker or "",
            "indexer_id": indexer_id,
            "infohash": (infohash or "").strip().lower(),
            "download_volume": (
                download_volume if download_volume is not None else -1
            ),
        })

    return dedupe_results(results)


def dedupe_results(results):
    """Keep the first occurrence of each torrent: the aggregate endpoint can
    return the same infohash from several indexers."""
    seen = set()
    out = []
    for result in results:
        infohash = result.get("infohash") or ""
        if infohash and infohash in seen:
            continue
        if infohash:
            seen.add(infohash)
        out.append(result)
    return out


def human_size(n):
    if not n or n <= 0:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


AGGREGATE_PATH = "/api/v2.0/indexers/all/results/torznab/api"


def normalize_torznab_url(url):
    """Complete a Jackett address to the Torznab aggregate endpoint.

    Jackett's README documents the endpoint with a trailing `/api`:
    `http://host:9117/api/v2.0/indexers/<indexer>/results/torznab/api`, and
    the aggregate one the same way. Jackett itself also answers the shorter
    `/torznab`, but a reverse proxy configured for the documented path may
    not — so a completed address uses `/api`. A value that already carries a
    query is left alone: it is a full request, not a base.
    """
    u = (url or "").strip().rstrip("/")
    if not u or "?" in u:
        return u
    if u.endswith("/torznab/api"):
        return u
    if u.endswith("/torznab"):
        return u + "/api"
    if "/api/v2." in u:
        # A path that already names the API but not its endpoint: complete it
        # from the Torznab tail rather than appending a second `/torznab`.
        return u + "/torznab/api"
    return u + AGGREGATE_PATH


def sanitize_cat(value):
    """A Newznab category list ("2000,5000") or "" when it is anything else."""
    text = str(value or "").strip()
    return text if _CATEGORY_RE.fullmatch(text) else ""


def sanitize_indexers(value):
    """Jackett indexer ids; anything that is not a plain id is dropped."""
    if not isinstance(value, list):
        return []
    out = []
    for raw in value[:10]:
        text = str(raw or "").strip()
        if _INDEXER_ID_RE.fullmatch(text):
            out.append(text)
    return out


def indexer_url(jackett_url, indexer_id):
    """The single-indexer Torznab endpoint, or None for a custom URL.

    Selecting indexers is a path, not a query parameter: Jackett routes
    `/indexers/<id>/results/torznab`. A URL that is not the aggregate one
    cannot be rewritten and the caller falls back to it as-is.
    """
    if _AGGREGATE_MARKER not in jackett_url:
        return None
    encoded = urllib.parse.quote(indexer_id, safe="")
    return jackett_url.replace(
        _AGGREGATE_MARKER, f"/indexers/{encoded}/results/torznab", 1
    )


def search_url(jackett_url, jackett_key, query, cat="", limit=None):
    sep = "&" if "?" in jackett_url else "?"
    limit = SEARCH_RESULT_LIMIT if limit is None else limit
    pieces = []
    # A generic Torznab endpoint may have no key; an empty `apikey=` is
    # harmless to Jackett but noise on a keyless feed.
    if jackett_key:
        pieces.append(f"apikey={urllib.parse.quote(jackett_key)}")
    pieces.append(f"q={urllib.parse.quote(query)}")
    pieces.append(f"limit={limit}")
    if cat:
        pieces.append(f"cat={cat}")
    return f"{jackett_url}{sep}{'&'.join(pieces)}"


def parse_indexers(xml_text):
    """The `t=indexers` feed: <indexer id="…" configured="true"><title>…</title>."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    indexers = []
    for node in root.findall("indexer"):
        indexer_id = (node.get("id") or "").strip()
        if not indexer_id:
            continue
        if (node.get("configured") or "").lower() == "false":
            continue
        name = (node.findtext("title") or "").strip() or indexer_id
        indexers.append({"id": indexer_id, "name": name})
    return indexers


def parse_caps(xml_text):
    """The `t=caps` feed: <categories><category id name><subcat …/></category>.

    Each site maps its own categories, including ids outside the Newznab
    range, so the list is returned as-is and the panel only shows the union
    of the sites the user picked.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    categories = []
    seen = set()
    for node in root.iter("category"):
        for item in [node, *node.findall("subcat")]:
            category_id = (item.get("id") or "").strip()
            if not category_id or category_id in seen:
                continue
            seen.add(category_id)
            name = (item.get("name") or "").strip() or category_id
            categories.append({"id": category_id, "name": name})
    return categories
