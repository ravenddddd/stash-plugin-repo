"""Payload coercion: the store accepts what the frontend sends and nothing more.

Each helper either returns a normalized value or raises ValueError; the op that
received it decides whether that loses one record or the whole call.
"""

from urllib.parse import urlsplit

# Guard rails for a malformed client. The browser already clips its snapshots
# well below this, and one patch is a handful of ops.
MAX_VALUE_CHARS = 20000
MAX_URLS = 10


def text(op, key, required=True, max_chars=MAX_VALUE_CHARS):
    value = op.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value):
        raise ValueError("{} must be a non-empty string".format(key))
    if len(value) > max_chars:
        raise ValueError("{} is too long".format(key))
    return value


def part(op, key):
    """A key part: trimmed and lower-cased, so endpoints compare equal."""
    return text(op, key).strip().lower()


def image_url(value, endpoint):
    """A stored source image as the browser can load it.

    A source may store a relative path (`/images/<uuid>`); the browser needs
    the host, and the endpoint names it. An absolute URL is left alone.
    """
    text_value = str(value or "").strip()
    if not text_value:
        return None
    if text_value.startswith("//"):
        return "https:" + text_value
    if text_value.startswith("/"):
        parts = urlsplit(str(endpoint or ""))
        if parts.scheme and parts.netloc:
            return "{}://{}{}".format(parts.scheme, parts.netloc, text_value)
    return text_value


def optional_text(value, max_chars=MAX_VALUE_CHARS):
    if value is None:
        return ""
    text_value = value if isinstance(value, str) else str(value)
    return text_value[:max_chars]


def string_list(value, take):
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:take]:
        if isinstance(item, str) and item:
            out.append(item)
    return out


def url_list(value, take=None):
    """Scene URLs as [{url, site, icon, category, category_order}].

    The box supplies site {name, icon, category {name, sort_order}}; rows
    stored before these fields existed simply come back with empty values.
    """
    out = []
    if not isinstance(value, list):
        return out
    for item in value[:take]:
        if isinstance(item, str) and item:
            out.append({"url": item, "site": "", "icon": "",
                        "category": "", "category_order": 0})
            continue
        if not isinstance(item, dict):
            continue
        url = optional_text(item.get("url"), 2000)
        if not url:
            continue
        icon = optional_text(item.get("icon"), 2000)
        category = optional_text(item.get("category"), 200)
        try:
            order = int(item.get("category_order") or 0)
        except (TypeError, ValueError):
            order = 0
        site = item.get("site")
        if isinstance(site, dict):
            icon = icon or optional_text(site.get("icon"), 2000)
            cat = site.get("category")
            if isinstance(cat, dict):
                category = category or optional_text(cat.get("name"), 200)
                try:
                    order = int(cat.get("sort_order") or order)
                except (TypeError, ValueError):
                    pass
            site = site.get("name")
        out.append({
            "url": url,
            "site": optional_text(site, 200),
            "icon": icon,
            "category": category,
            "category_order": order,
        })
    return out


def tag_list(value):
    """stash-box tags as [{"id", "name"}] (strings accepted for old rows)."""
    out = []
    if not isinstance(value, list):
        return out
    for item in value:
        if isinstance(item, dict):
            tag_id = item.get("id")
            name = item.get("name")
            if tag_id or name:
                out.append(
                    {"id": "" if tag_id is None else entity_key(tag_id),
                     "name": "" if name is None else str(name)}
                )
        elif isinstance(item, str) and item:
            out.append({"id": "", "name": item})
    return out


def id_text(value, what="id"):
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str) or not value:
        raise ValueError("{} must be a non-empty string".format(what))
    return value


def entity_key(value):
    """An entity id as the store keys it: stringified, stripped, lowercased."""
    return str(value or "").strip().lower()


def stash_key(endpoint, scene_id):
    """The key `owned_keys` and `decisions` store for a scene on this source.

    Computed at write time and indexed on `scenes`, so the ownership filter is
    an index lookup; computing it in the query would force a scan.
    """
    return "{}:{}".format(endpoint, scene_id).lower()
