"""The profile each detail page fetches from its source.

A card needs a handful of fields and the crawl keeps those fresh. The rest is
fetched once, when the reader opens the entity's page, and kept here as JSON:
nothing filters on it, so a dozen columns would buy nothing.

Performers live on `box_performers` (ethnicity, colours, height, measurements,
career); studios on `box_studios` (aliases, links, the parent relationship).
"""

import json

from . import db, fields

# A source edit to these fields is rare; a week is a cheap bound on staleness.
TTL_MS = 7 * 24 * 60 * 60 * 1000

EXTRA_KEYS = (
    "ethnicity",
    "hair_color",
    "eye_color",
    "height",
    "band_size",
    "cup_size",
    "waist_size",
    "hip_size",
    "breast_type",
    "career_start_year",
    "career_end_year",
    "death_date",
    "disambiguation",
    "tattoos",
    "piercings",
)

# stash-box spells these as enums ("MIDDLE_EASTERN"); Stash shows and filters
# on the title-cased form ("Middle Eastern"), so the stored value matches.
DISPLAY_KEYS = ("ethnicity", "hair_color", "eye_color", "breast_type")


def display(value):
    """An enum spelling as native Stash stores and shows it."""
    if not isinstance(value, str) or not value.strip():
        return value
    return value.replace("_", " ").strip().lower().title()


def _basics(row):
    if not row:
        return None
    try:
        aliases = json.loads(row[5] or "[]")
    except ValueError:
        aliases = []
    return {
        "id": row[0],
        "name": row[1] or "",
        "image": row[2] or "",
        "gender": row[3] or "",
        "birth_date": row[4] or "",
        "aliases": [str(alias) for alias in aliases if alias],
        "country": row[6] or "",
    }


def extras_of(data):
    """The page-only fields worth storing; empty answers are left out.

    Shared by the page's own fetch and the crawl's inline selection, so both
    write the same JSON shape.
    """
    extra = {}
    for key in EXTRA_KEYS:
        value = data.get(key)
        if value in (None, ""):
            continue
        extra[key] = display(value) if key in DISPLAY_KEYS else value
    return extra


def load(conn, endpoint, performer_id):
    """The stored basics, the extra profile and when it was fetched."""
    performer_id = fields.entity_key(performer_id)
    row = conn.execute(
        """
        SELECT box_performer_id,
               name,
               image,
               gender,
               birth_date,
               aliases_json,
               country,
               profile_json,
               profile_at
        FROM box_performers
        WHERE endpoint = ? AND box_performer_id = ?
        """,
        (endpoint, performer_id),
    ).fetchone()
    if not row:
        return {"performer": None, "profile": {}, "at": 0}
    performer = _basics(row[:7])
    try:
        profile = json.loads(row[7] or "{}")
    except ValueError:
        profile = {}
    if not isinstance(profile, dict):
        profile = {}
    if performer is not None:
        performer.update(profile)
    return {"performer": performer, "profile": profile, "at": int(row[8] or 0)}


def save(conn, endpoint, performer_id, data, now=None):
    """Store one source answer: the basics and the extra fields.

    A field present in `data` is authoritative even when empty; a field
    absent from `data` keeps the stored value (a partial payload names only
    the fields it has). The image comes from `data["images"]`, the source
    detail query's shape.
    """
    performer_id = fields.entity_key(performer_id)
    now = db.now_ms() if now is None else now
    data = data if isinstance(data, dict) else {}
    extra = extras_of(data)
    aliases = fields.string_list(data.get("aliases"), 40)
    images = data.get("images") or []
    image = ""
    if isinstance(images, list) and images and isinstance(images[0], dict):
        image = str(images[0].get("url") or "")
    name = fields.optional_text(data.get("name"), 200)
    gender = fields.optional_text(data.get("gender"), 40)
    birth_date = fields.optional_text(data.get("birth_date"), 20)
    country = fields.optional_text(data.get("country"), 8)
    aliases_json = json.dumps(aliases, ensure_ascii=False)
    with conn:
        conn.execute(
            "INSERT INTO box_performers"
            "(endpoint, box_performer_id, name, image, gender, birth_date,"
            " country, aliases_json, updated_at, profile_json, profile_at)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(endpoint, box_performer_id) DO UPDATE SET"
            " name=CASE WHEN ? THEN excluded.name"
            "      ELSE box_performers.name END,"
            " image=CASE WHEN ? THEN excluded.image"
            "      ELSE box_performers.image END,"
            " gender=CASE WHEN ? THEN excluded.gender"
            "      ELSE box_performers.gender END,"
            " birth_date=CASE WHEN ? THEN excluded.birth_date"
            "      ELSE box_performers.birth_date END,"
            " country=CASE WHEN ? THEN excluded.country"
            "      ELSE box_performers.country END,"
            " aliases_json=CASE WHEN ? THEN excluded.aliases_json"
            "      ELSE box_performers.aliases_json END,"
            " updated_at=excluded.updated_at,"
            " profile_json=excluded.profile_json,"
            " profile_at=excluded.profile_at",
            (
                endpoint,
                performer_id,
                name,
                image,
                gender,
                birth_date,
                country,
                aliases_json,
                now,
                json.dumps(extra, ensure_ascii=False) if extra else "",
                now,
                1 if "name" in data else 0,
                1 if "images" in data else 0,
                1 if "gender" in data else 0,
                1 if "birth_date" in data else 0,
                1 if "country" in data else 0,
                1 if "aliases" in data else 0,
            ),
        )
    return load(conn, endpoint, performer_id)


def _studio_basics(row):
    if not row:
        return None
    return {"id": row[0], "name": row[1] or "", "image": row[2] or ""}


def load_studio(conn, endpoint, studio_id):
    """The stored studio, with its profile merged in."""
    studio_id = fields.entity_key(studio_id)
    row = conn.execute(
        """
        SELECT box_studio_id,
               name,
               image,
               profile_json,
               profile_at
        FROM box_studios
        WHERE endpoint = ? AND box_studio_id = ?
        """,
        (endpoint, studio_id),
    ).fetchone()
    if not row:
        return {"studio": None, "profile": {}, "at": 0}
    studio = _studio_basics(row[:3])
    try:
        profile = json.loads(row[3] or "{}")
    except ValueError:
        profile = {}
    if not isinstance(profile, dict):
        profile = {}
    if studio is not None:
        studio.update(profile)
    return {"studio": studio, "profile": profile, "at": int(row[4] or 0)}


def studio_extra(data):
    """The page-only fields, in the shape the frontend renders."""
    extra = {}
    aliases = fields.string_list(data.get("aliases"), 40)
    if aliases:
        extra["aliases"] = aliases
    urls = []
    for item in data.get("urls") or []:
        url = item.get("url") if isinstance(item, dict) else None
        url = str(url or "").strip()
        if url:
            urls.append(url)
    if urls:
        extra["urls"] = urls
    parent = data.get("parent")
    if isinstance(parent, dict) and (parent.get("id") or parent.get("name")):
        extra["parent"] = {
            "id": str(parent.get("id") or ""),
            "name": str(parent.get("name") or ""),
        }
    return extra


def save_studio(conn, endpoint, studio_id, data, now=None):
    """Store one source answer: the basics, the logo and the page fields."""
    studio_id = fields.entity_key(studio_id)
    now = db.now_ms() if now is None else now
    data = data if isinstance(data, dict) else {}
    extra = studio_extra(data)
    images = data.get("images") or []
    image = ""
    if isinstance(images, list) and images and isinstance(images[0], dict):
        image = str(images[0].get("url") or "")
    name = fields.optional_text(data.get("name"), 200)
    with conn:
        conn.execute(
            "INSERT INTO box_studios"
            "(endpoint, box_studio_id, name, image, profile_json, profile_at)"
            " VALUES(?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(endpoint, box_studio_id) DO UPDATE SET"
            " name=CASE WHEN ? THEN excluded.name"
            "      ELSE box_studios.name END,"
            " image=CASE WHEN ? THEN excluded.image"
            "      ELSE box_studios.image END,"
            " profile_json=excluded.profile_json,"
            " profile_at=excluded.profile_at",
            (
                endpoint,
                studio_id,
                name,
                image,
                json.dumps(extra, ensure_ascii=False) if extra else "",
                now,
                1 if "name" in data else 0,
                1 if "images" in data else 0,
            ),
        )
    return load_studio(conn, endpoint, studio_id)


def _tag_basics(row):
    if not row:
        return None
    return {"id": row[0], "name": row[1] or ""}


def load_tag(conn, endpoint, tag_id):
    """The stored tag, with its profile merged in."""
    tag_id = fields.entity_key(tag_id)
    row = conn.execute(
        """
        SELECT box_tag_id,
               name,
               profile_json,
               profile_at
        FROM box_tags
        WHERE endpoint = ? AND box_tag_id = ?
        """,
        (endpoint, tag_id),
    ).fetchone()
    if not row:
        return {"tag": None, "profile": {}, "at": 0}
    tag = _tag_basics(row[:2])
    try:
        profile = json.loads(row[2] or "{}")
    except ValueError:
        profile = {}
    if not isinstance(profile, dict):
        profile = {}
    if tag is not None:
        tag.update(profile)
    return {"tag": tag, "profile": profile, "at": int(row[3] or 0)}


def tag_extra(data):
    """The tag page's fields, in the shape the frontend renders."""
    extra = {}
    aliases = fields.string_list(data.get("aliases"), 40)
    if aliases:
        extra["aliases"] = aliases
    description = str(data.get("description") or "").strip()
    if description:
        extra["description"] = description
    category = data.get("category")
    if isinstance(category, dict) and (category.get("id") or category.get("name")):
        extra["category"] = {
            "id": str(category.get("id") or ""),
            "name": str(category.get("name") or ""),
        }
    return extra


def save_tag(conn, endpoint, tag_id, data, now=None):
    """Store one source answer: the name and the page fields."""
    tag_id = fields.entity_key(tag_id)
    now = db.now_ms() if now is None else now
    data = data if isinstance(data, dict) else {}
    extra = tag_extra(data)
    name = fields.optional_text(data.get("name"), 200)
    with conn:
        conn.execute(
            "INSERT INTO box_tags"
            "(endpoint, box_tag_id, name, profile_json, profile_at)"
            " VALUES(?, ?, ?, ?, ?)"
            " ON CONFLICT(endpoint, box_tag_id) DO UPDATE SET"
            " name=CASE WHEN ? THEN excluded.name ELSE box_tags.name END,"
            " profile_json=excluded.profile_json,"
            " profile_at=excluded.profile_at",
            (
                endpoint,
                tag_id,
                name,
                json.dumps(extra, ensure_ascii=False) if extra else "",
                now,
                1 if "name" in data else 0,
            ),
        )
    return load_tag(conn, endpoint, tag_id)
