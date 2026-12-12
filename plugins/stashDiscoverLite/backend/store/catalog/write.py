"""Writing a source page into the catalog.

One row per (source, box scene): the card fields, the performer and tag links
the filters read, and the studio row. A page is written scene by scene, each
inside its own savepoint, so a malformed row is dropped without losing the
rest.
"""

import json

from ...services import scrapers
from .. import db, fields, profiles
from .constants import MAX_URLS

DETAIL_CLIP_CHARS = 4000


MAX_PAGE_SCENES = 500
# The box lists a cover followed by community uploads; only the first is a
# cover, and the modal's gallery is the r18 shots, so one is all we keep.


MAX_IMAGES = 1


MAX_TAGS = 40


def _upsert_box_performer(conn, endpoint, performer, now):
    if not isinstance(performer, dict):
        return
    performer_id = fields.id_text(performer.get("id"), "performer id")
    name = fields.optional_text(performer.get("name"), 200)
    image = fields.optional_text(performer.get("image"), 500)
    gender = fields.optional_text(performer.get("gender"), 40)
    birth_date = fields.optional_text(performer.get("birth_date"), 20)
    country = fields.optional_text(performer.get("country"), 8)
    aliases = fields.string_list(performer.get("aliases"), 20)
    aliases_json = json.dumps(aliases, ensure_ascii=False)
    # A scene query asks for the performer page's fields too, so every crawl
    # leaves a full profile behind (see services/source/queries.catalog_rows). The
    # marker keeps a hand-built row from claiming an empty profile is fresh.
    seen = performer.get("profile_seen") is True
    extra = profiles.extras_of(performer) if seen else {}
    profile_json = json.dumps(extra, ensure_ascii=False) if extra else ""
    profile_at = now if seen else 0
    conn.execute(
        "INSERT INTO box_performers"
        "(endpoint, box_performer_id, name, image, gender, birth_date,"
        " country, aliases_json, updated_at, profile_json, profile_at)"
        " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(endpoint, box_performer_id) DO UPDATE SET"
        " name=CASE WHEN excluded.name!='' THEN excluded.name"
        "      ELSE box_performers.name END,"
        " image=CASE WHEN excluded.image!='' THEN excluded.image"
        "      ELSE box_performers.image END,"
        " gender=CASE WHEN excluded.gender!='' THEN excluded.gender"
        "      ELSE box_performers.gender END,"
        " birth_date=CASE WHEN excluded.birth_date!='' THEN excluded.birth_date"
        "      ELSE box_performers.birth_date END,"
        " country=CASE WHEN excluded.country!='' THEN excluded.country"
        "      ELSE box_performers.country END,"
        " aliases_json=CASE WHEN excluded.aliases_json!='[]'"
        "      THEN excluded.aliases_json ELSE box_performers.aliases_json END,"
        " updated_at=excluded.updated_at,"
        " profile_json=CASE WHEN ? THEN excluded.profile_json"
        "      ELSE box_performers.profile_json END,"
        " profile_at=CASE WHEN ? THEN excluded.profile_at"
        "      ELSE box_performers.profile_at END",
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
            profile_json,
            profile_at,
            1 if seen else 0,
            1 if seen else 0,
        ),
    )


def _upsert_scene(conn, endpoint, scene, now, plugin_dir="",
                  performer_seen=None):
    if not isinstance(scene, dict):
        raise ValueError("scene must be an object")
    scene_id = fields.id_text(scene.get("id"), "scene id")
    code = fields.optional_text(scene.get("code"), 40).strip()
    studio = scene.get("studio") if isinstance(scene.get("studio"), dict) else {}
    studio_id = fields.optional_text(studio.get("id"), 100)
    studio_name = fields.optional_text(studio.get("name"), 200)
    studio_image = fields.optional_text(studio.get("image"), 500)
    details = fields.optional_text(scene.get("details"), DETAIL_CLIP_CHARS)
    production_date = fields.optional_text(scene.get("production_date"), 20)
    director = fields.optional_text(scene.get("director"), 200)
    duration = scene.get("duration")
    if not isinstance(duration, (int, float)) or duration <= 0:
        duration = 0
    images = fields.string_list(scene.get("images"), MAX_IMAGES)
    urls = fields.url_list(scene.get("urls"), MAX_URLS)
    tags = fields.tag_list(scene.get("tags"), MAX_TAGS)
    performers = scene.get("performers")
    performers = performers if isinstance(performers, list) else []

    row = conn.execute(
        "SELECT box_scene_id FROM scenes WHERE endpoint=? AND box_scene_id=?",
        (endpoint, scene_id),
    ).fetchone()
    existed = row is not None

    conn.execute(
        "INSERT INTO scenes"
        "(endpoint, box_scene_id, code, stash_key, title, release_date,"
        " duration, studio_id, studio_name, details, production_date,"
        " director, images_json, urls_json, tags_json, cover_url, updated_at)"
        " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(endpoint, box_scene_id) DO UPDATE SET"
        " code=excluded.code, stash_key=excluded.stash_key,"
        " title=excluded.title, release_date=excluded.release_date,"
        " duration=excluded.duration,"
        " studio_id=excluded.studio_id, studio_name=excluded.studio_name,"
        " details=excluded.details,"
        " production_date=excluded.production_date,"
        " director=excluded.director,"
        " images_json=excluded.images_json,"
        " urls_json=excluded.urls_json, tags_json=excluded.tags_json,"
        " cover_url=excluded.cover_url,"
        " updated_at=CASE WHEN excluded.updated_at != ''"
        " THEN excluded.updated_at ELSE scenes.updated_at END",
        (
            endpoint,
            scene_id,
            code,
            fields.stash_key(endpoint, scene_id),
            fields.optional_text(scene.get("title"), 500),
            fields.optional_text(scene.get("release_date"), 20),
            int(duration),
            studio_id,
            studio_name,
            details,
            production_date,
            director,
            json.dumps(images, ensure_ascii=False),
            json.dumps(urls, ensure_ascii=False),
            json.dumps(tags, ensure_ascii=False),
            images[0] if images else "",
            fields.optional_text(scene.get("updated"), 40),
        ),
    )

    # No shots rule matches means no gallery, ever: record that on the row so
    # the UI knows before asking. A scene that gains a matching link goes back
    # to "unknown".
    has_source = scrapers.has_shots_source(plugin_dir or "", urls)
    if has_source:
        conn.execute(
            "UPDATE scenes SET shots_status = ''"
            " WHERE endpoint = ? AND box_scene_id = ?"
            " AND shots_status = 'nosource'",
            (endpoint, scene_id),
        )
    else:
        conn.execute(
            "UPDATE scenes SET shots_status = 'nosource'"
            " WHERE endpoint = ? AND box_scene_id = ?"
            " AND shots_status = ''",
            (endpoint, scene_id),
        )

    conn.execute(
        "DELETE FROM scene_performers WHERE endpoint=? AND box_scene_id=?",
        (endpoint, scene_id),
    )
    for performer in performers:
        if not isinstance(performer, dict):
            continue
        try:
            performer_id = fields.id_text(performer.get("id"), "performer id")
        except ValueError:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO scene_performers"
            "(endpoint, box_scene_id, box_performer_id) VALUES(?, ?, ?)",
            (endpoint, scene_id, performer_id),
        )
        # The same performer rides on many scenes in one page with the same
        # profile. Writing the wide profile row once per page is enough; the
        # link above is what differs per scene.
        if performer_seen is None or performer_id not in performer_seen:
            _upsert_box_performer(conn, endpoint, performer, now)
            if performer_seen is not None:
                performer_seen.add(performer_id)

    # Tags keep their JSON on the row (the card shows them) and an indexed
    # link here, so a subscribed tag can be read like a performer. The links
    # are rebuilt like the performers': a tag the source has dropped must stop
    # answering the tag filter, the tag counts and the tag pages.
    conn.execute(
        "DELETE FROM scene_tags WHERE endpoint=? AND box_scene_id=?",
        (endpoint, scene_id),
    )
    for tag in tags:
        tag_id = str(tag.get("id") or "").strip()
        if not tag_id:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO scene_tags"
            "(endpoint, box_scene_id, box_tag_id) VALUES(?, ?, ?)",
            (endpoint, scene_id, tag_id),
        )

    if studio_id:
        conn.execute(
            "INSERT INTO box_studios(endpoint, box_studio_id, name, image)"
            " VALUES(?, ?, ?, ?)"
            " ON CONFLICT(endpoint, box_studio_id) DO UPDATE SET"
            " name=CASE WHEN excluded.name!='' THEN excluded.name"
            "      ELSE box_studios.name END,"
            " image=CASE WHEN excluded.image!='' THEN excluded.image"
            "      ELSE box_studios.image END",
            (endpoint, studio_id, studio_name, studio_image),
        )

    return existed


def prune_links(conn, endpoint, kind, target_ids, keep_ids):
    """Drop links to scenes a complete entity walk did not return.

    A full pass is the only read that sees the entity's whole list, so it is
    the one place a deleted scene or a removed association can be noticed:
    both simply vanish from the source's answer. Only the link goes — the
    scene row is shared with other entities and other streams.

    Studios have no link table: the relationship is `scenes.studio_id`, which
    the walk's upsert already replaced, so there is nothing to prune.
    """
    table = {"performer": "scene_performers", "tag": "scene_tags"}.get(kind)
    column = {"performer": "box_performer_id", "tag": "box_tag_id"}.get(kind)
    ids = sorted({
        str(item).strip() for item in target_ids or [] if str(item).strip()
    })
    if table is None or column is None or not ids:
        return 0
    keep = [str(item).strip() for item in keep_ids or [] if str(item).strip()]
    conn.execute(
        "CREATE TEMP TABLE IF NOT EXISTS prune_keep"
        " (id TEXT PRIMARY KEY) WITHOUT ROWID"
    )
    removed = 0
    try:
        conn.execute("DELETE FROM temp.prune_keep")
        conn.executemany(
            "INSERT OR IGNORE INTO temp.prune_keep(id) VALUES(?)",
            ((item,) for item in keep),
        )
        # The id list rides in the SQL, so it is chunked; the keep set stays a
        # temp table, because "not in this chunk" is not "not in the list".
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            marks = ",".join("?" for _ in chunk)
            cursor = conn.execute(
                "DELETE FROM {}"
                " WHERE endpoint=?"
                " AND {} IN ({})"
                " AND box_scene_id NOT IN (SELECT id FROM temp.prune_keep)"
                .format(table, column, marks),
                [endpoint, *chunk],
            )
            removed += cursor.rowcount
    finally:
        conn.execute("DROP TABLE IF EXISTS temp.prune_keep")
    conn.commit()
    return removed


def upsert(conn, payload, _plugin_dir=None, stash=None):
    endpoint = fields.part(payload, "endpoint")
    scenes = payload.get("scenes")
    if not isinstance(scenes, list):
        raise ValueError("catalog.upsert needs a scenes list")
    now = db.now_ms()
    upserted = 0
    known = 0
    errors = []
    performer_seen = set()
    with conn:
        for index, scene in enumerate(scenes[:MAX_PAGE_SCENES]):
            # One bad row must not lose the page, and must not leave half of
            # itself behind either: a scene row written before its performers
            # failed would be a card with a missing cast until its next walk.
            conn.execute("SAVEPOINT scene_upsert")
            try:
                if _upsert_scene(
                    conn,
                    endpoint,
                    scene,
                    now,
                    _plugin_dir or "",
                    performer_seen,
                ):
                    known += 1
                upserted += 1
            except Exception as exc:  # one bad row must not lose the page
                conn.execute("ROLLBACK TO scene_upsert")
                conn.execute("RELEASE scene_upsert")
                errors.append("scene {}: {}".format(index, exc))
            else:
                conn.execute("RELEASE scene_upsert")
    if len(scenes) > MAX_PAGE_SCENES:
        errors.append("page truncated to {} scenes".format(MAX_PAGE_SCENES))
    # Query-planner statistics follow the writes instead of a settings button:
    # `optimize` is a cheap check and only runs ANALYZE where it pays.
    if upserted:
        try:
            conn.execute("PRAGMA optimize")
        except Exception:
            pass
    return {"upserted": upserted, "known": known, "errors": errors}
