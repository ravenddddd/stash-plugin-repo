"""The performers page's lists, aggregated and paged on the store side.

`performers.list` answers one window of one list. The browser sends the page,
the sort and the search; the aggregation over stored scenes, the scene filters
and the ordering happen here, so the page draws whatever it is given.

`mode=local` is the subscription feed's performer list: the performers the
reader follows that have new works in the recent window. The ranking
(`hot`) and the catalog (`cached`) lists follow the same shape once they move
here; until then they are their own ops.
"""

import json

from ..core import log, values
from ..core import settings as settings_service
from ..core.urls import asset_path
from ..store import criteria as criteria_filter
from ..store import fields, shuffle
from ..store.sql import in_clause

DEFAULT_LIMIT = 40
MAX_LIMIT = 500
DEFAULT_RECENT_DAYS = 30

# The filter dialog's criteria that read the source profile rather than the
# card fields. They are attached to the rows only while the filter runs: the
# reader's cards do not show them, so the wire answer stays the card shape.
PROFILE_CRITERIA = frozenset({
    "disambiguation",
    "ethnicity",
    "hair_color",
    "eye_color",
    "measurements",
    "fake_tits",
    "tattoos",
    "piercings",
    "height_cm",
    "career_start",
    "career_end",
    "death_date",
    "death_year",
})

PROFILE_ROW_KEYS = (
    "disambiguation",
    "ethnicity",
    "hair_color",
    "eye_color",
    "measurements",
    "fake_tits",
    "tattoos",
    "piercings",
    "height_cm",
    "career_start",
    "career_end",
    "death_date",
    "death_year",
)

# The sorts that read the stored source profile rather than a card field.
PROFILE_SORT_KEYS = frozenset({
    "height",
    "measurements",
    "career_start",
    "career_end",
})


def _image_path(value):
    """A performer image as the browser can load it.

    The library's `image_path` is absolute in the host the plugin called
    Stash on — the plugin process's loopback — and that address is not the
    browser's. The path is the same on any host, so the absolute prefix goes.
    """
    return asset_path(str(value or "").strip()) or None


def _library_portrait(value):
    """The performer's own portrait, or None when Stash has none.

    Stash never answers a null `image_path`: a performer without a photo gets
    `<origin>/performer/<id>/image?t=…&default=true`, and that route serves the
    generic silhouette. A source row already has a real portrait, which is the
    better picture, so the default does not replace it.
    """
    path = _image_path(value)
    if path and "default=true" in path:
        return None
    return path


def _attach_local_images(stash, rows):
    """Add `local_image` for the page's in-library rows.

    The row already names its local record; one batched `findPerformers(ids:)`
    gets the portrait Stash would draw. A source-only row keeps the source
    image, and a failed lookup leaves every row as it was.
    """
    local_ids = [
        str(row.get("local_id") or "").strip()
        for row in rows
        if str(row.get("local_id") or "").strip()
    ]
    if not local_ids:
        return rows
    images = {}
    try:
        wanted = list(dict.fromkeys(local_ids))
        for start in range(0, len(wanted), 100):
            chunk = wanted[start:start + 100]
            data = stash.graphql(
                "query($ids:[ID!]!){findPerformers(ids:$ids){performers{id"
                " image_path}}}",
                {"ids": chunk},
            ) or {}
            for performer in (
                (data.get("findPerformers") or {}).get("performers") or []
            ):
                image = _library_portrait(performer.get("image_path"))
                if image:
                    images[str(performer.get("id") or "")] = image
    except Exception as error:  # noqa: BLE001 - a portrait is not worth a failure
        log.warn("local performer images unavailable: {}".format(error))
        return rows
    for row in rows:
        image = images.get(str(row.get("local_id") or ""))
        if image:
            row["local_image"] = image
    return rows


def _window(payload):
    limit = payload.get("limit", DEFAULT_LIMIT)
    if not isinstance(limit, int) or limit <= 0:
        limit = DEFAULT_LIMIT
    limit = min(limit, MAX_LIMIT)
    offset = payload.get("offset", 0)
    if not isinstance(offset, int) or offset < 0:
        offset = 0
    return offset, limit


def _scene_payload(payload, endpoint, cutoff):
    """The scene conditions a mode's aggregation runs with.

    The release window and the scene state are criteria on the performers
    page; they are read here, before the aggregation, because they choose
    which scenes count for a performer. The old request flags remain a
    fallback for callers that still send them.
    """
    # The store's own readers: the lists and these aggregations must read the
    # same criteria the same way.
    scene = {
        "endpoint": endpoint,
        "release_states": criteria_filter.release_states(payload)
        or ["released", "upcoming"],
        "decision_states": criteria_filter.decision_states(payload),
    }
    if cutoff:
        scene["since"] = cutoff
    return scene


def _works_counts(conn, endpoint, ids):
    """How many catalog scenes carry each performer — the dialog's work count.

    One grouped read over the link table, batched so a long candidate list
    stays inside SQLite's parameter limit. This is the filmography the store
    holds, independent of the list the reader is on.
    """
    counts = {}
    ordered = list(ids)
    for start in range(0, len(ordered), 900):
        chunk = ordered[start:start + 900]
        marks = ",".join("?" for _ in chunk)
        sql = f"""
            SELECT sp.box_performer_id,
                   COUNT(DISTINCT sp.box_scene_id)
            FROM scene_performers sp
            WHERE sp.endpoint = ?
              AND sp.box_performer_id IN ({marks})
            GROUP BY sp.box_performer_id
        """
        rows = conn.execute(sql, [endpoint, *chunk]).fetchall()
        for box_id, count in rows:
            counts[box_id] = int(count)
    return counts


def _present(value):
    return value not in (None, "")


def _sorted_by_value(rows, value_of, reverse):
    """Sort by a value, with rows that have none last either way."""
    present = [row for row in rows if _present(value_of(row))]
    missing = [row for row in rows if not _present(value_of(row))]
    present.sort(
        key=lambda row: (value_of(row), str(row.get("id") or "")),
        reverse=reverse,
    )
    missing.sort(key=lambda row: (row["name"].casefold(), row["id"]))
    return present + missing


def _ordered(rows, sort, direction, seed=None):
    """The rows in the order the toolbar asked for."""
    sort = str(sort or "").strip().lower()
    if sort not in (
        "",
        "name",
        "scenes",
        "newest",
        "random",
        "birthdate",
        "height",
        "measurements",
        "career_start",
        "career_end",
    ):
        sort = ""
    direction = str(direction or "").strip().lower()
    if direction not in ("asc", "desc"):
        direction = "asc" if sort == "name" else "desc"
    reverse = direction == "desc"
    # A stable tiebreak keeps paging deterministic; the name is unique enough
    # within one source and is the list's own secondary order.
    if sort == "random":
        # A seeded shuffle like the scene list's: the same seed keeps the
        # order across page turns; choosing random again draws a new seed.
        keys = [("performer", str(row.get("id") or "")) for row in rows]
        ordered = shuffle.order_keys(keys, seed, reverse)
        by_id = {str(row.get("id") or ""): row for row in rows}
        return [by_id[key[1]] for key in ordered if key[1] in by_id]
    if sort == "name":
        rows.sort(key=lambda row: (row["name"].casefold(), row["id"]), reverse=reverse)
    elif sort == "scenes":
        rows.sort(key=lambda row: (row["scene_count"], row["id"]), reverse=reverse)
    elif sort == "newest":
        rows.sort(key=lambda row: (row["newest"], row["id"]), reverse=reverse)
    elif sort == "birthdate":
        return _sorted_by_value(rows, lambda row: row.get("birth_date"), reverse)
    elif sort == "height":
        return _sorted_by_value(rows, lambda row: row.get("height_cm"), reverse)
    elif sort == "measurements":
        return _sorted_by_value(rows, lambda row: row.get("measurements"), reverse)
    elif sort == "career_start":
        return _sorted_by_value(rows, lambda row: row.get("career_start"), reverse)
    elif sort == "career_end":
        return _sorted_by_value(rows, lambda row: row.get("career_end"), reverse)
    else:
        rows.sort(
            key=lambda row: (row["scene_count"], row["newest"], row["id"]),
            reverse=reverse,
        )
    return rows


def _display(value):
    """An enum spelling as native Stash stores and shows it."""
    if not isinstance(value, str) or not value.strip():
        return ""
    return value.replace("_", " ").strip().lower().title()


def _measurements(data):
    """The native measurements string, e.g. ``86D-58-85``."""
    band = data.get("band_size")
    cup = data.get("cup_size")
    waist = data.get("waist_size")
    hip = data.get("hip_size")
    if band is None or cup is None or waist is None or hip is None:
        return ""
    return "{}{}-{}-{}".format(band, cup, waist, hip)


def _body_mods(values):
    """Tattoos/piercings as native Stash composes them: ``arm, x; back``."""
    if not isinstance(values, list):
        return ""
    parts = []
    for item in values:
        if not isinstance(item, dict):
            continue
        location = str(item.get("location") or "").strip()
        description = str(item.get("description") or "").strip()
        if location and description:
            parts.append("{}, {}".format(location, description))
        elif location:
            parts.append(location)
    return "; ".join(parts)


def _profile_payload(data):
    """One stored profile as the filter criteria's row fields."""
    return {
        "disambiguation": str(data.get("disambiguation") or ""),
        "ethnicity": _display(data.get("ethnicity")),
        "hair_color": _display(data.get("hair_color")),
        "eye_color": _display(data.get("eye_color")),
        "measurements": _measurements(data),
        "fake_tits": _display(data.get("breast_type")),
        "tattoos": _body_mods(data.get("tattoos")),
        "piercings": _body_mods(data.get("piercings")),
        "height_cm": data.get("height"),
        "career_start": data.get("career_start_year"),
        "career_end": data.get("career_end_year"),
        "death_date": str(data.get("death_date") or ""),
        "death_year": values.year_of(data.get("death_date")),
    }


def _attach_profile_fields(conn, endpoint, rows):
    """Put the stored profile fields on the rows for the criteria pass.

    All modes build rows from different sources (the follow list, the co
    aggregation, the ranking, the catalog); this merges the one profile cache
    they share, so a criterion answers the same way whichever list it filters.
    """
    ids = [str(row.get("id") or "") for row in rows if row.get("id")]
    if not ids:
        return rows
    stored = {}
    for start in range(0, len(ids), 900):
        chunk = ids[start:start + 900]
        marks = ",".join("?" for _ in chunk)
        for box_id, text in conn.execute(
            "SELECT box_performer_id, profile_json FROM box_performers"
            " WHERE endpoint=? AND box_performer_id IN ({})".format(marks),
            [endpoint, *chunk],
        ):
            try:
                data = json.loads(text or "{}")
            except ValueError:
                data = {}
            if isinstance(data, dict):
                stored[box_id] = data
    for row in rows:
        row.update(_profile_payload(stored.get(str(row.get("id") or ""), {})))
    return rows


def _local(conn, payload, plugin_dir, stash):
    """Subscribed performers with new works in the recent window."""
    from ..services import subscriptions as subscriptions_service
    from ..store import catalog
    from . import entities, owned

    endpoint = fields.part(payload, "endpoint")
    config = stash.config() if hasattr(stash, "config") else {}
    days = values.positive_int(
            config.get("recentDays"), DEFAULT_RECENT_DAYS
        )
    cutoff = settings_service.cutoff_date(days)

    subscribed = [
        row
        for row in subscriptions_service.subscribed(stash, kind="performer")
        if row.get("endpoint") == endpoint
    ]
    if not subscribed:
        return []

    boxes = _boxes(payload, stash)
    # The scene filters read the ownership mirror ("missing") and the entity
    # states (ignored entities); refresh both before the aggregation, the way
    # the subscribed feed's own read does.
    owned.refresh(conn, {"boxes": boxes}, plugin_dir, stash=stash)
    entities.refresh(conn, {}, plugin_dir, stash=stash)

    if not cutoff:
        # A window of "everything" is not what the setting means; the feed's
        # cutoff is always a date.
        cutoff = settings_service.cutoff_date(DEFAULT_RECENT_DAYS)
    scene = _scene_payload(payload, endpoint, cutoff)
    scene["missing_only"] = True
    clauses, params = catalog.scene_filter(scene)
    ids = sorted({row["stash_id"] for row in subscribed})
    clause, extra = in_clause("sp.box_performer_id", ids)
    clauses.append(clause)
    params.extend(extra)
    sql = f"""
        SELECT sp.box_performer_id,
               COUNT(DISTINCT sp.box_scene_id),
               MAX(s.release_date)
        FROM scenes s
        JOIN scene_performers sp
          ON sp.endpoint = s.endpoint
         AND sp.box_scene_id = s.box_scene_id
        WHERE {" AND ".join(clauses)}
        GROUP BY sp.box_performer_id
    """
    rows = conn.execute(sql, params).fetchall()
    groups = {
        row[0]: {"scene_count": int(row[1]), "newest": row[2] or ""}
        for row in rows
    }

    query = str(payload.get("q") or "").strip().casefold()
    performers = []
    for row in subscribed:
        group = groups.get(row["stash_id"])
        if group is None:
            continue
        name = row.get("name") or ""
        if query and query not in name.casefold():
            continue
        performers.append(
            {
                "id": row["stash_id"],
                "local_id": row.get("local_id") or "",
                "name": name,
                "image": _image_path(row.get("image")),
                "aliases": row.get("aliases") or [],
                "favorite": row.get("favorite") is True,
                "gender": row.get("gender") or None,
                "birth_date": row.get("birth_date") or None,
                "country": row.get("country") or None,
                # The card's number here is the new works, not the lifetime
                # count: that is what this list is about.
                "scene_count": group["scene_count"],
                "newest": group["newest"],
                "state": "subscribed",
                "in_library": True,
            }
        )
    return performers


def _co(conn, payload, plugin_dir, stash):
    """Co-stars of the subscribed performers across the cached scenes."""
    from ..services import subscriptions as subscriptions_service
    from ..store import catalog
    from ..store.mirrors import performer_links
    from . import entities
    from . import links as link_ops

    endpoint = fields.part(payload, "endpoint")
    subscribed = [
        row
        for row in subscriptions_service.subscribed(stash, kind="performer")
        if row.get("endpoint") == endpoint
    ]
    if not subscribed:
        return []
    ids = sorted({row["stash_id"] for row in subscribed})
    names = {row["stash_id"]: row.get("name") or "" for row in subscribed}
    # The partner rows are portraits in the card's popover, the way the scene
    # card draws its performers: the followed performer's library portrait and
    # local id travel with the pair.
    images = {row["stash_id"]: _image_path(row.get("image")) for row in subscribed}
    local_ids = {
        row["stash_id"]: row.get("local_id") or "" for row in subscribed
    }

    # The scene filters read the ignored-entity mirror; the library question
    # (is this co-star already mine?) reads the link mirror. Both are copied
    # out of Stash's database here, like the ownership mirror is for scenes.
    entities.refresh(conn, {}, plugin_dir, stash=stash)
    link_ops.refresh(conn, None, plugin_dir, stash=stash)
    library = performer_links.listing(conn, endpoint)

    scene = _scene_payload(payload, endpoint, None)
    # Co-stars are about every cached scene, not the recent window.
    scene.pop("since", None)
    clauses, params = catalog.scene_filter(scene)
    clause, extra = in_clause("sp1.box_performer_id", ids)
    clauses.append(clause)
    params.extend(extra)
    where = " WHERE " + " AND ".join(clauses)
    # One pass over the pair join, not two: the CTE is materialized once and
    # both aggregates read it. A scene a co-star shares with two followed
    # performers is one row per (co-star, followed performer), so the totals
    # still count distinct scenes while the detail counts each pair's scenes.
    sql = f"""
        WITH pairs AS MATERIALIZED (
            SELECT sp2.box_performer_id AS co_id,
                   sp1.box_performer_id AS sub_id,
                   s.box_scene_id AS scene_id,
                   s.release_date AS release_date
            FROM scenes s
            JOIN scene_performers sp1
              ON sp1.endpoint = s.endpoint
             AND sp1.box_scene_id = s.box_scene_id
            JOIN scene_performers sp2
              ON sp2.endpoint = s.endpoint
             AND sp2.box_scene_id = s.box_scene_id
            {where}
             AND sp2.box_performer_id <> sp1.box_performer_id
        )
        SELECT co_id,
               sub_id,
               COUNT(*),
               MAX(release_date)
        FROM pairs
        GROUP BY co_id, sub_id
        UNION ALL
        SELECT co_id,
               NULL,
               COUNT(DISTINCT scene_id),
               MAX(release_date)
        FROM pairs
        GROUP BY co_id
    """
    rows = conn.execute(sql, params).fetchall()
    totals = {}
    partners = {}
    for co_id, sub_id, count, newest in rows:
        if sub_id is None:
            totals[co_id] = (int(count), newest or "")
            continue
        partners.setdefault(co_id, []).append(
            {
                "id": sub_id,
                "name": names.get(sub_id, ""),
                "count": int(count),
                "image": images.get(sub_id),
                "local_id": local_ids.get(sub_id, ""),
            }
        )
    if not totals:
        return []
    profiles = _profiles(conn, endpoint, list(totals))
    query = str(payload.get("q") or "").strip().casefold()
    performers = []
    for box_id, (scenes, newest) in totals.items():
        profile = profiles.get(box_id)
        if profile is None:
            continue
        link = library.get(box_id)
        name = profile["name"]
        if query and query not in name.casefold():
            continue
        co_with = sorted(
            partners.get(box_id, []),
            key=lambda entry: (-entry["count"], entry["name"].casefold()),
        )
        performers.append(
            {
                "id": box_id,
                "local_id": (link or {}).get("local_id", ""),
                "name": name,
                "aliases": profile.get("aliases") or [],
                "image": fields.image_url(profile["image"], endpoint),
                "image_local": profile["image_local"],
                "favorite": bool((link or {}).get("favorite")),
                "gender": profile["gender"],
                "birth_date": profile["birth_date"],
                "country": profile["country"],
                # The number on this card is the scenes shared with a
                # subscribed performer.
                "scene_count": int(scenes),
                "newest": newest or "",
                "state": "subscribed" if box_id in names else None,
                "in_library": bool(link),
                "co_with": co_with,
            }
        )
    return performers


def _hot(conn, payload, plugin_dir, stash):
    """The stored ranking's performers, by how much of it they carry."""
    from ..store import trend
    from ..store.mirrors import performer_links
    from . import entities
    from . import links as link_ops

    endpoint = fields.part(payload, "endpoint")
    link_ops.refresh(conn, None, plugin_dir, stash=stash)
    # The card's subscribed/ignored mark reads this mirror, the way the
    # follow lists already do.
    entities.refresh(conn, {}, plugin_dir, stash=stash)
    library = performer_links.listing(conn, endpoint)
    release_states = criteria_filter.release_states(payload) or [
        "released",
        "upcoming",
    ]
    decision_states = criteria_filter.decision_states(payload)
    rows = trend.performers(
        conn,
        endpoint,
        5000,
        (),
        q=payload.get("q"),
        missing_only=False,
        # The same two lists the catalog read takes, as criteria.
        criteria={
            "released": {
                "value": release_states,
                "modifier": "INCLUDES",
            },
            "scene_state": {
                "value": decision_states,
                "modifier": "INCLUDES",
            },
        },
    )
    performers = []
    # The ranking row does not carry aliases; the aliases criterion reads
    # them from the same profiles table the other modes use.
    profiles = _profiles(conn, endpoint, [entry["id"] for entry in rows])
    # The rank is the performer's place in the ranking, taken before the
    # toolbar's sort and the page: a name order must not renumber the list.
    rank = 0
    for entry in rows:
        link = library.get(entry["id"])
        rank += 1
        performers.append(
            {
                "id": entry["id"],
                "local_id": (link or {}).get("local_id", ""),
                "name": entry["name"],
                "aliases": (profiles.get(entry["id"]) or {}).get("aliases") or [],
                "image": fields.image_url(entry["image"], endpoint),
                "image_local": entry.get("image_local", "") or "",
                "favorite": bool((link or {}).get("favorite")),
                "gender": entry["gender"] or None,
                "birth_date": entry["birth_date"] or None,
                "country": entry["country"] or None,
                "scene_count": int(entry["scene_count"]),
                "newest": entry.get("newest") or "",
                "state": None,
                "in_library": bool(link),
                "rank": rank,
            }
        )
    return performers


def _cached(conn, payload, plugin_dir, stash):
    """The performers the cached scenes carry, by cached scene count."""
    from ..store import catalog
    from ..store.mirrors import performer_links
    from . import entities
    from . import links as link_ops

    endpoint = fields.part(payload, "endpoint")
    link_ops.refresh(conn, None, plugin_dir, stash=stash)
    entities.refresh(conn, {}, plugin_dir, stash=stash)
    library = performer_links.listing(conn, endpoint)
    scene = _scene_payload(payload, endpoint, None)
    scene.pop("since", None)
    scene.update({"limit": 0, "q": payload.get("q")})
    rows = catalog.cached_performers(conn, scene, plugin_dir)
    performers = []
    for row in rows:
        link = library.get(row["id"])
        performers.append(
            {
                "id": row["id"],
                "local_id": (link or {}).get("local_id", ""),
                "name": row["name"],
                "aliases": row.get("aliases") or [],
                "image": row["image"],
                "image_local": row.get("image_local", "") or "",
                "favorite": bool((link or {}).get("favorite")),
                "gender": row["gender"] or None,
                "birth_date": row["birth_date"] or None,
                "country": row["country"] or None,
                "scene_count": int(row["scene_count"]),
                "newest": row.get("newest") or "",
                "state": None,
                "in_library": bool(link),
            }
        )
    return performers


def _profiles(conn, endpoint, ids):
    """The source's card fields for a set of performer ids."""
    if not ids:
        return {}
    clause, args = in_clause("bp.box_performer_id", ids)
    sql = f"""
        SELECT bp.box_performer_id,
               COALESCE(bp.name, ''),
               COALESCE(bp.image, ''),
               COALESCE(bp.gender, ''),
               COALESCE(bp.birth_date, ''),
               COALESCE(bp.country, ''),
               COALESCE(f.rel_path, ''),
               COALESCE(bp.aliases_json, '')
        FROM box_performers bp
        LEFT JOIN image_files f
          ON f.source_url = bp.image
        WHERE bp.endpoint = ?
          AND {clause}
    """
    rows = conn.execute(sql, [endpoint, *args]).fetchall()

    def aliases(text):
        try:
            parsed = json.loads(text or "[]")
        except ValueError:
            parsed = []
        if not isinstance(parsed, list):
            return []
        return [str(alias) for alias in parsed if alias]

    return {
        row[0]: {
            "name": row[1],
            "image": row[2],
            "gender": row[3] or None,
            "birth_date": row[4] or None,
            "country": row[5] or None,
            "image_local": row[6] or "",
            "aliases": aliases(row[7]),
        }
        for row in rows
    }


def _row(conn, payload, plugin_dir, stash):
    """One performer by source id, for a deep link.

    The page addresses a performer, not one of the lists, so this answers the
    same row shape whatever the reader follows; an id the store has never seen
    (never in a synced scene) answers nothing and the page falls back to its
    link lookup.
    """
    from ..store.mirrors import performer_links
    from . import entities
    from . import links as link_ops

    endpoint = fields.part(payload, "endpoint")
    box_id = str(payload.get("id") or "").strip().lower()
    if not box_id:
        return []
    profile = _profiles(conn, endpoint, [box_id]).get(box_id)
    if profile is None:
        return []
    link_ops.refresh(conn, None, plugin_dir, stash=stash)
    entities.refresh(conn, {}, plugin_dir, stash=stash)
    link = performer_links.listing(conn, endpoint).get(box_id)
    return [
        {
            "id": box_id,
            "local_id": (link or {}).get("local_id", ""),
            "name": profile["name"],
            "aliases": profile.get("aliases") or [],
            "image": fields.image_url(profile["image"], endpoint),
            "image_local": profile["image_local"],
            "favorite": bool((link or {}).get("favorite")),
            "gender": profile["gender"],
            "birth_date": profile["birth_date"],
            "country": profile["country"],
            "scene_count": 0,
            "newest": "",
            "state": None,
            "in_library": bool(link),
        }
    ]


def _boxes(payload, stash):
    """The configured boxes as `owned.refresh` wants them."""
    from ..services.source import sources

    try:
        boxes = sources.boxes_from(payload, stash)
    except Exception:  # noqa: BLE001 - no boxes only means no ownership read
        return []
    return [
        {"endpoint": endpoint, "api_key": box.get("api_key", "")}
        for endpoint, box in boxes.items()
    ]


def linked(conn, payload, plugin_dir=None, stash=None):
    """Every linked library performer, for the feed and the entity page.

    `payload.endpoints` narrows the links to those sources; absent means all.
    The subscription feed groups its scenes by followed performer, and the
    entity page resolves a source id to its local record, so this answers for
    every link, not only the subscribed rows.
    """
    if stash is None:
        raise ValueError("performers.linked needs a Stash connection")
    from ..services import subscriptions as subscriptions_service

    payload = payload if isinstance(payload, dict) else {}
    endpoints = payload.get("endpoints")
    if not isinstance(endpoints, list):
        endpoints = None
    return {
        "performers": subscriptions_service.linked_performers(stash, endpoints)
    }


def list_performers(conn, payload, plugin_dir=None, stash=None):
    """One page of one performer list.

    Answers `{endpoint, mode, performers, total, offset, limit}`; `mode=row`
    answers at most one row, looked up by `id`. The page's
    `genders`/`include_unknown` narrow the rows before the order and the
    window, so the total is the filtered list's. The rows are the list's
    natural rows and the page slices them after ordering, so the caller never
    sorts or filters.
    """
    payload = payload if isinstance(payload, dict) else {}
    mode = str(payload.get("mode") or "local").strip().lower()
    if mode not in ("local", "co", "hot", "cached", "row"):
        raise ValueError(
            "performers.list does not know mode {!r}".format(mode)
        )
    if stash is None:
        raise ValueError("performers.list needs a Stash connection")
    offset, limit = _window(payload)
    builders = {
        "local": _local,
        "co": _co,
        "hot": _hot,
        "cached": _cached,
        "row": _row,
    }
    rows = builders[mode](conn, payload, plugin_dir, stash)
    # The filter dialog's criteria: name, aliases, country, birth date, the
    # catalog's work count, the gender bucket, favourite, the Stash id, the
    # reader's state and the library. They narrow the list before the order
    # and the window, so the total and the pager describe the filtered set.
    criteria = payload.get("criteria")
    endpoint = fields.part(payload, "endpoint")
    # The card's subscribed/ignored mark. The follow lists know it by
    # construction; the ranking, the catalog and a deep link read the same
    # mirror the status criterion does. Every builder refreshes that mirror
    # before it aggregates, so this is one listing, not a Stash read.
    from ..store.mirrors import entity_states

    states = {
        entry["box_id"]: entry["state"]
        for entry in entity_states.listing(conn, "performer")
        if entry.get("endpoint") == endpoint
    }
    for row in rows:
        row["state"] = states.get(row["id"]) or row.get("state")
    works = None
    if isinstance(criteria, dict) and "scene_count" in criteria:
        works = _works_counts(
            conn,
            endpoint,
            [row["id"] for row in rows],
        )
    profiles_attached = False
    if isinstance(criteria, dict) and PROFILE_CRITERIA.intersection(criteria):
        _attach_profile_fields(conn, endpoint, rows)
        profiles_attached = True
    if isinstance(criteria, dict) and criteria:
        from ..store import performer_criteria

        rows = performer_criteria.filter_rows(rows, criteria, works)
    sort = str(payload.get("sort") or "").strip().lower()
    direction = str(payload.get("direction") or "").strip().lower()
    # A sort over the stored profile needs the same fields the criteria read.
    if sort in PROFILE_SORT_KEYS and not profiles_attached:
        _attach_profile_fields(conn, endpoint, rows)
        profiles_attached = True
    if mode == "hot" and sort in ("", "default"):
        # The ranking order is the list's own; an ascending ask reverses it.
        if direction == "asc":
            rows.reverse()
    else:
        rows = _ordered(rows, sort, direction, payload.get("seed"))
    total = len(rows)
    page_rows = rows[offset:offset + limit]
    # The local list is built from the library's own performers, so its rows
    # already carry the library portrait; asking Stash again would return the
    # same path. The source lists are the ones that need the lookup.
    if mode != "local":
        _attach_local_images(stash, page_rows)
    if profiles_attached:
        # The card answer stays the card shape; the extra fields are the
        # filter's and the sort's own.
        for row in page_rows:
            for key in PROFILE_ROW_KEYS:
                row.pop(key, None)
    answer = {
        "endpoint": fields.part(payload, "endpoint"),
        "mode": mode,
        "performers": page_rows,
        "total": total,
        "offset": offset,
        "limit": limit,
    }
    return answer


def performer_scenes(conn, payload, plugin_dir=None, stash=None):
    """The performer's missing scenes shared with a followed performer.

    The performer page's co-starred tab: the same scenes the co list counts
    for that performer, minus the ones the library already has (the page's
    other lists are missing-only too). The scene filters are `catalog.scenes`
    own, so released/decisions/ignored entities answer here as they do there.
    """
    from ..services import subscriptions as subscriptions_service
    from ..store import catalog
    from . import entities

    payload = payload if isinstance(payload, dict) else {}
    endpoint = fields.part(payload, "endpoint")
    target = str(payload.get("performer_id") or "").strip().lower()
    if not endpoint or not target or stash is None:
        return {"count": 0, "scenes": []}
    # The ignored-entity filters read this mirror; refresh it the way the
    # co list does before asking which scenes are in the list.
    entities.refresh(conn, {}, plugin_dir, stash=stash)
    followed = sorted(
        {
            row["stash_id"]
            for row in subscriptions_service.subscribed(stash, kind="performer")
            if row.get("endpoint") == endpoint and row.get("stash_id") != target
        }
    )
    # The scene window and the state are criteria, the same shape the lists
    # send; `catalog.scenes` reads the two lists and ignores the rest of the
    # criteria dict, which the film filters own.
    criteria = payload.get("criteria")
    criteria = criteria if isinstance(criteria, dict) else {}
    scene = {
        "endpoint": endpoint,
        "performer": target,
        "co_performer_ids": followed,
        "missing_only": True,
        "release_states": criteria_filter.release_states(payload)
        or ["released", "upcoming"],
        "decision_states": criteria_filter.decision_states(payload),
        "q": payload.get("q"),
        "criteria": criteria,
        "sort": payload.get("sort"),
        "direction": payload.get("direction"),
        "seed": payload.get("seed"),
        "limit": payload.get("limit", 0),
        "offset": payload.get("offset", 0),
    }
    result = catalog.scenes(conn, scene, plugin_dir)
    from . import local_covers

    local_covers.attach(stash, result.get("scenes") or [])
    return result
