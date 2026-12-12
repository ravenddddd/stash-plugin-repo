"""The card projection both catalog reads share.

One SQL shape per row kind; the helpers turn a row into the dict the page
reads, and attach the performers, the ranking and the cached image paths.
"""

import json
import os

from ...services import images as image_service
from .. import fields
from .constants import BATCH, MAX_URLS

LIST_DETAIL_CHARS = 400
# One IN list per query; keeps below SQLite's bound-parameter limit on old
# builds (999 by default before 3.32).


_SELECT = (
    "SELECT s.endpoint, s.box_scene_id, s.code, s.title,"
    " s.release_date, s.duration, s.studio_id, s.studio_name, s.details,"
    " s.production_date, s.director,"
    " s.images_json, s.urls_json, s.tags_json,"
    " s.shots_status,"
    " COALESCE(f.rel_path, '') AS cover_local,"
    " COALESCE(bs.image, '') AS studio_image,"
    " COALESCE(fs.rel_path, '') AS studio_image_local"
    " FROM scenes s"
    " LEFT JOIN image_files f ON f.source_url = s.cover_url"
    " LEFT JOIN box_studios bs ON bs.endpoint = s.endpoint"
    "  AND bs.box_studio_id = s.studio_id"
    " LEFT JOIN image_files fs ON fs.source_url = bs.image"
)


_SELECT_PERFORMERS = (
    "SELECT sp.endpoint, sp.box_scene_id, sp.box_performer_id,"
    " COALESCE(bp.name, ''), COALESCE(bp.image, ''), COALESCE(bp.gender, ''),"
    " COALESCE(bp.birth_date, ''), COALESCE(bp.country, ''),"
    " COALESCE(f.rel_path, '')"
    " FROM scene_performers sp"
    " LEFT JOIN box_performers bp"
    "   ON bp.endpoint=sp.endpoint"
    "  AND bp.box_performer_id=sp.box_performer_id"
    " LEFT JOIN image_files f ON f.source_url = bp.image"
)


def _tags(row):
    return [
        tag if isinstance(tag, dict) else {"id": "", "name": str(tag)}
        for tag in json.loads(row["tags_json"] or "[]")
    ]


def _cover_local(row):
    return row["cover_local"] or ""


def _studio(row):
    return {
        "id": row["studio_id"] or "",
        "name": row["studio_name"] or "",
        "image": row["studio_image"] or "",
        "image_local": row["studio_image_local"] or "",
    }


def _scene_base(row):
    return {
        "endpoint": row["endpoint"],
        "id": row["box_scene_id"],
        "key": fields.stash_key(row["endpoint"], row["box_scene_id"]),
        "code": row["code"],
        "title": row["title"],
        "release_date": row["release_date"],
        "duration": row["duration"] or 0,
        "studio": _studio(row),
        "details": row["details"],
        "production_date": row["production_date"] or "",
        "director": row["director"] or "",
        "images": json.loads(row["images_json"] or "[]"),
        "urls": fields.url_list(json.loads(row["urls_json"] or "[]"), MAX_URLS),
        "tags": _tags(row),
        "shots_status": row["shots_status"] or "",
        "cover_local": _cover_local(row),
        "performers": [],
    }


def _list_base(row):
    """The card's fields only; the modal reads the rest from catalog.scene."""
    details = row["details"]
    if not isinstance(details, str):
        details = "" if details is None else str(details)
    return {
        "endpoint": row["endpoint"],
        "id": row["box_scene_id"],
        "key": fields.stash_key(row["endpoint"], row["box_scene_id"]),
        "code": row["code"],
        "title": row["title"],
        "release_date": row["release_date"],
        "duration": row["duration"] or 0,
        "studio": _studio(row),
        "details": details[:LIST_DETAIL_CHARS],
        "images": json.loads(row["images_json"] or "[]"),
        "tags": _tags(row),
        "shots_status": row["shots_status"] or "",
        "cover_local": _cover_local(row),
        "performers": [],
    }


def _attach_performers(conn, scenes, endpoints):
    """All performers for the page in a handful of queries, not one per row.

    `endpoints` runs parallel to `scenes` (the list projection does not carry
    the endpoint). One query per endpoint — a page usually has one — each keyed
    by scene id so the `scene_performers` primary key does the work.

    The card projection keeps `gender` and `country` too: the Discover page's
    co-star cards draw the gender icon and the country flag from the same
    scene rows, and they are a few bytes each.
    """
    by_endpoint = {}
    for scene, endpoint in zip(scenes, endpoints):
        by_endpoint.setdefault(endpoint, []).append(scene["id"])
    buckets = {}
    for endpoint, ids in by_endpoint.items():
        for start in range(0, len(ids), BATCH):
            chunk = ids[start:start + BATCH]
            marks = ",".join("?" for _ in chunk)
            for item in conn.execute(
                _SELECT_PERFORMERS
                + " WHERE sp.endpoint=? AND sp.box_scene_id IN ({})".format(marks)
                + " ORDER BY sp.box_scene_id, sp.box_performer_id",
                [endpoint] + chunk,
            ):
                performer = {
                    "id": item[2],
                    "name": item[3],
                    "image": item[4],
                    "gender": item[5],
                    "birth_date": item[6],
                    "country": item[7],
                    "image_local": item[8] or "",
                }
                buckets.setdefault((item[0], item[1]), []).append(performer)
    for scene, endpoint in zip(scenes, endpoints):
        scene["performers"] = buckets.get((endpoint, scene["id"]), [])


def _scene_rows(conn, rows):
    scenes = [_scene_base(row) for row in rows]
    if not scenes:
        return scenes

    # Site icons: one lookup for the whole page, then assigned per URL.
    icons = [
        url.get("icon")
        for scene in scenes
        for url in scene["urls"]
        if url.get("icon")
    ]
    local = _icon_files(conn, icons)
    for scene in scenes:
        urls = scene["urls"]
        if not any(url.get("icon") for url in urls):
            continue
        for url in urls:
            url["icon_local"] = local.get(url.get("icon", ""), "")

    _attach_performers(conn, scenes, [row["endpoint"] for row in rows])
    return scenes


def _attach_trend(conn, scenes):
    """Each card's place in the stored ranking, and that ranking's size.

    One read per endpoint for the page (the ranking table is small and keyed
    by `(endpoint, scene id)`); a scene outside the ranking gets neither
    field. The total is the stored ranking's row count — the list keeps what
    its row setting says — not the filtered list's length.
    """
    by_endpoint = {}
    for scene in scenes:
        by_endpoint.setdefault(scene["endpoint"], []).append(scene)
    for endpoint, group in by_endpoint.items():
        total = int(
            conn.execute(
                "SELECT COUNT(*) FROM trend WHERE endpoint = ?", (endpoint,)
            ).fetchone()[0]
            or 0
        )
        ids = [scene["id"] for scene in group]
        ranks = {}
        for start in range(0, len(ids), BATCH):
            chunk = ids[start:start + BATCH]
            marks = ",".join("?" for _ in chunk)
            for scene_id, rank in conn.execute(
                "SELECT scene_id, rank FROM trend"
                " WHERE endpoint = ? AND scene_id IN (" + marks + ")",
                [endpoint, *chunk],
            ):
                ranks[scene_id] = int(rank)
        for scene in group:
            rank = ranks.get(scene["id"])
            if rank is not None:
                scene["trend_rank"] = rank
                scene["trend_total"] = total
    return scenes


def _list_rows(conn, rows):
    """The list projection: the card's fields, batched like the full read."""
    scenes = [_list_base(row) for row in rows]
    if scenes:
        _attach_trend(conn, scenes)
        _attach_performers(
            conn, scenes, [row["endpoint"] for row in rows]
        )
    return scenes


def _icon_files(conn, urls):
    """The cached file for each of these source URLs, where one exists."""
    wanted = [url for url in dict.fromkeys(urls) if url]
    found = {}
    for start in range(0, len(wanted), BATCH):
        chunk = wanted[start:start + BATCH]
        marks = ",".join("?" for _ in chunk)
        for source, rel_path in conn.execute(
            "SELECT source_url, rel_path FROM image_files"
            " WHERE source_url IN ({})".format(marks),
            chunk,
        ):
            if rel_path:
                found[source] = rel_path
    return found


def _live_local(conn, root, rel_paths):
    """The cached-file paths whose file is really there.

    A ledger row can outlive its file — a cleared cache directory, a database
    restored without one. A read that is about to hand such a path to the
    browser drops the row instead, so the card falls back to the source URL
    and the prefetch asks for the image again. This is where that gets fixed:
    a read is the one moment the lie matters.
    """
    live = set()
    dead = []
    for rel_path in rel_paths:
        if not rel_path or rel_path in live or rel_path in dead:
            continue
        if os.path.exists(os.path.join(root, rel_path)):
            live.add(rel_path)
        else:
            dead.append(rel_path)
    if dead:
        conn.executemany(
            "DELETE FROM image_files WHERE rel_path=?",
            [(path,) for path in dead],
        )
        conn.commit()
    return live


def _image_fields(scene):
    """The (owner, key) pairs on one scene that may hold a cached path."""
    yield scene, "cover_local"
    studio = scene.get("studio")
    if isinstance(studio, dict):
        yield studio, "image_local"
    for performer in scene.get("performers") or []:
        if isinstance(performer, dict):
            yield performer, "image_local"
    for url in scene.get("urls") or []:
        if isinstance(url, dict):
            yield url, "icon_local"


def _verify_images(conn, plugin_dir, scenes):
    """Blank the cached paths this read cannot serve, and drop their rows."""
    if not plugin_dir or not scenes:
        return scenes
    holders = [pair for scene in scenes for pair in _image_fields(scene)]
    root = image_service.asset_root(plugin_dir)
    live = _live_local(conn, root, [holder.get(key) for holder, key in holders])
    for holder, key in holders:
        value = holder.get(key)
        if value and value not in live:
            holder[key] = ""
    return scenes


def verify_performer_images(conn, plugin_dir, performers):
    """The same check for a performer list (the ranking's cards)."""
    if not plugin_dir or not performers:
        return performers
    rows = [item for item in performers if isinstance(item, dict)]
    if not rows:
        return performers
    root = image_service.asset_root(plugin_dir)
    live = _live_local(conn, root, [item.get("image_local") for item in rows])
    for item in rows:
        value = item.get("image_local")
        if value and value not in live:
            item["image_local"] = ""
    return performers
