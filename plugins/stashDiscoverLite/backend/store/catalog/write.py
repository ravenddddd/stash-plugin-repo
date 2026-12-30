"""Writing a source page into the catalog.

One row per (source, box scene): the card fields, the performer and tag links
the filters read, and the studio row. A page is written scene by scene, each
inside its own savepoint, so a malformed row is dropped without losing the
rest. Link rows are written as a diff against the page's existing links: a
re-read that changes nothing touches neither link table.
"""

import json

from ...core import log
from ...core.errors import PluginError
from ...services import scrapers
from .. import criteria, db, fields, profiles
from ..sql import in_clause
from .constants import BATCH

DETAIL_CLIP_CHARS = 4000


MAX_PAGE_SCENES = 500
# The box lists a cover followed by community uploads; only the first is a
# cover, and the modal's gallery is the r18 shots, so one is all we keep.


MAX_IMAGES = 1

_MISSING = object()
_SCENE_FIELDS = """
    stash_key,
    code,
    title,
    release_date,
    duration,
    studio_id,
    studio_name,
    details,
    production_date,
    director,
    images_json,
    urls_json,
    tags_json,
    cover_url,
    updated_at,
    shots_status
"""
_STUDIO_FIELDS = "name, image"


def _changed(stored, merged):
    """Whether the row a merge would write differs from what is stored."""
    return stored is None or any(
        stored[key] != value for key, value in merged.items()
    )


def _link_table(kind):
    """The `(table, column)` one link kind is stored in, or None."""
    return criteria.LINK_FIELDS.get("{}s".format(kind))


def _scene_row(conn, endpoint, scene_id):
    sql = f"""
        SELECT {_SCENE_FIELDS}
        FROM scenes
        WHERE endpoint = ? AND box_scene_id = ?
    """
    return conn.execute(sql, (endpoint, scene_id)).fetchone()


def _studio_row(conn, endpoint, studio_id):
    sql = (
        f"SELECT {_STUDIO_FIELDS} FROM box_studios"
        " WHERE endpoint = ? AND box_studio_id = ?"
    )
    return conn.execute(sql, (endpoint, studio_id)).fetchone()


def _preload_rows(conn, endpoint, table, key_column, fields, ids):
    """The stored rows for one page, keyed by `key_column` (None when absent)."""
    wanted = sorted({str(item) for item in ids if str(item)})
    rows = {value: None for value in wanted}
    if not wanted:
        return rows
    clause, args = in_clause(key_column, wanted)
    sql = f"""
        SELECT {key_column},
               {fields}
        FROM {table}
        WHERE endpoint = ? AND {clause}
    """
    for row in conn.execute(sql, [endpoint, *args]):
        rows[str(row[key_column])] = row
    return rows


def _upsert_box_performer(conn, endpoint, performer, now):
    if not isinstance(performer, dict):
        return
    performer_id = fields.entity_key(
        fields.id_text(performer.get("id"), "performer id")
    )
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
    # An unchanged profile is not rewritten: the merge below would leave every
    # value where it was and only dirty the row. The cache clock still has to
    # move on, or a quiet catalog would push the performer page back to the
    # source once the profile's week runs out.
    stored = conn.execute(
        """
        SELECT name,
               image,
               gender,
               birth_date,
               country,
               aliases_json,
               profile_json,
               profile_at
        FROM box_performers
        WHERE endpoint = ? AND box_performer_id = ?
        """,
        (endpoint, performer_id),
    ).fetchone()
    if stored is not None:
        # A field present in the crawl row is authoritative even when empty
        # (`catalog_rows` fills every key); a hand-built row may omit keys,
        # which keep their stored value.
        if "name" not in performer:
            name = stored["name"]
        if "image" not in performer:
            image = stored["image"]
        if "gender" not in performer:
            gender = stored["gender"]
        if "birth_date" not in performer:
            birth_date = stored["birth_date"]
        if "country" not in performer:
            country = stored["country"]
        if "aliases" not in performer:
            aliases_json = stored["aliases_json"]
        merged = {
            "name": name,
            "image": image,
            "gender": gender,
            "birth_date": birth_date,
            "country": country,
            "aliases_json": aliases_json,
            "profile_json": profile_json if seen else stored["profile_json"],
        }
        if not _changed(stored, merged):
            if seen and now - int(stored["profile_at"] or 0) >= profiles.TTL_MS:
                conn.execute(
                    "UPDATE box_performers SET profile_at=?, updated_at=?"
                    " WHERE endpoint=? AND box_performer_id=?",
                    (now, now, endpoint, performer_id),
                )
            elif not int(stored["profile_at"] or 0):
                # Backfill warms the never-profiled rows in `updated_at`
                # order. Those rows are the only ones whose clock has to keep
                # moving; a profiled row is not a backfill candidate, so its
                # unchanged fast path stays a no-op.
                conn.execute(
                    "UPDATE box_performers SET updated_at=?"
                    " WHERE endpoint=? AND box_performer_id=?",
                    (now, endpoint, performer_id),
                )
            return
    conn.execute(
        """
        INSERT INTO box_performers (
            endpoint,
            box_performer_id,
            name,
            image,
            gender,
            birth_date,
            country,
            aliases_json,
            updated_at,
            profile_json,
            profile_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(endpoint, box_performer_id) DO UPDATE SET
            name = excluded.name,
            image = excluded.image,
            gender = excluded.gender,
            birth_date = excluded.birth_date,
            country = excluded.country,
            aliases_json = excluded.aliases_json,
            updated_at = excluded.updated_at,
            profile_json = CASE WHEN ?
                THEN excluded.profile_json
                ELSE box_performers.profile_json
            END,
            profile_at = CASE WHEN ?
                THEN excluded.profile_at
                ELSE box_performers.profile_at
            END
        """,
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


def _scene_studio(scene):
    return scene.get("studio") if isinstance(scene.get("studio"), dict) else {}


def _scene_studio_id(studio):
    return fields.entity_key(fields.optional_text(studio.get("id"), 100))


def _upsert_scene(conn, endpoint, scene, now, plugin_dir="",
                  *, performer_seen, old_performers, old_tags,
                  scene_row, studio_rows):
    if not isinstance(scene, dict):
        raise ValueError("scene must be an object")
    scene_id = fields.id_text(scene.get("id"), "scene id")
    code = fields.optional_text(scene.get("code"), 40).strip()
    studio = _scene_studio(scene)
    studio_id = _scene_studio_id(studio)
    studio_name = fields.optional_text(studio.get("name"), 200)
    studio_image = fields.optional_text(studio.get("image"), 500)
    details = fields.optional_text(scene.get("details"), DETAIL_CLIP_CHARS)
    production_date = fields.optional_text(scene.get("production_date"), 20)
    director = fields.optional_text(scene.get("director"), 200)
    duration = scene.get("duration")
    if not isinstance(duration, (int, float)) or duration <= 0:
        duration = 0
    images = fields.string_list(scene.get("images"), MAX_IMAGES)
    all_urls = fields.url_list(scene.get("urls"))
    all_tags = fields.tag_list(scene.get("tags"))
    performers = scene.get("performers")
    performers = performers if isinstance(performers, list) else []

    row = _scene_row(conn, endpoint, scene_id) if scene_row is _MISSING else scene_row
    existed = row is not None

    title = fields.optional_text(scene.get("title"), 500)
    release_date = fields.optional_text(scene.get("release_date"), 20)
    updated_at = fields.optional_text(scene.get("updated"), 40)
    stash_key = fields.stash_key(endpoint, scene_id)
    images_json = json.dumps(images, ensure_ascii=False)
    urls_json = json.dumps(all_urls, ensure_ascii=False)
    tags_json = json.dumps(all_tags, ensure_ascii=False)
    cover_url = images[0] if images else ""
    # A row whose values did not move is not rewritten: the UPDATE would
    # dirty the same pages and grow the WAL for nothing, and a re-scan of an
    # unchanged page has no reason to touch the file at all.
    incoming = {
        "stash_key": stash_key,
        "code": code,
        "title": title,
        "release_date": release_date,
        "duration": int(duration),
        "studio_id": studio_id,
        "studio_name": studio_name,
        "details": details,
        "production_date": production_date,
        "director": director,
        "images_json": images_json,
        "urls_json": urls_json,
        "tags_json": tags_json,
        "cover_url": cover_url,
        "updated_at": updated_at
        or (row["updated_at"] if row is not None else ""),
    }
    if _changed(row, incoming):
        conn.execute(
            """
            INSERT INTO scenes (
                endpoint,
                box_scene_id,
                code,
                stash_key,
                title,
                release_date,
                duration,
                studio_id,
                studio_name,
                details,
                production_date,
                director,
                images_json,
                urls_json,
                tags_json,
                cover_url,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(endpoint, box_scene_id) DO UPDATE SET
                code = excluded.code,
                stash_key = excluded.stash_key,
                title = excluded.title,
                release_date = excluded.release_date,
                duration = excluded.duration,
                studio_id = excluded.studio_id,
                studio_name = excluded.studio_name,
                details = excluded.details,
                production_date = excluded.production_date,
                director = excluded.director,
                images_json = excluded.images_json,
                urls_json = excluded.urls_json,
                tags_json = excluded.tags_json,
                cover_url = excluded.cover_url,
                updated_at = CASE WHEN excluded.updated_at != ''
                    THEN excluded.updated_at
                    ELSE scenes.updated_at
                END
            """,
            (
                endpoint,
                scene_id,
                code,
                stash_key,
                title,
                release_date,
                int(duration),
                studio_id,
                studio_name,
                details,
                production_date,
                director,
                images_json,
                urls_json,
                tags_json,
                cover_url,
                updated_at,
            ),
        )

    # Only two transitions matter: a rule that now matches clears
    # 'nosource', and a row with no verdict yet gets 'nosource'. A row
    # already marked 'ok' or 'none' needs neither the rule walk nor the
    # UPDATE, so an unchanged page skips both.
    status = row["shots_status"] if row is not None else ""
    if status in ("", "nosource"):
        has_source = scrapers.has_shots_source(plugin_dir or "", all_urls)
        if has_source:
            conn.execute(
                """
                UPDATE scenes
                SET shots_status = ''
                WHERE endpoint = ? AND box_scene_id = ?
                  AND shots_status = 'nosource'
                """,
                (endpoint, scene_id),
            )
        else:
            conn.execute(
                """
                UPDATE scenes
                SET shots_status = 'nosource'
                WHERE endpoint = ? AND box_scene_id = ?
                  AND shots_status = ''
                """,
                (endpoint, scene_id),
            )

    # The links are rebuilt like the source's: a performer it dropped must
    # stop answering the filter, and one it added must answer it. Only the
    # difference is written; a re-read with the same cast would otherwise
    # delete and re-insert every link row (and its indexes) on every crawl.
    wanted_performers = []
    performers_by_id = {}
    for performer in performers:
        if not isinstance(performer, dict):
            continue
        try:
            performer_id = fields.entity_key(
                fields.id_text(performer.get("id"), "performer id")
            )
        except ValueError:
            continue
        if performer_id in performers_by_id:
            continue
        performers_by_id[performer_id] = performer
        wanted_performers.append(performer_id)
    _diff_links(
        conn, "performer", endpoint, scene_id, wanted_performers,
        old_performers,
    )
    for performer_id in wanted_performers:
        # The same performer rides on many scenes in one page with the same
        # profile. Writing the wide profile row once per page is enough; the
        # link above is what differs per scene. The id joins the shared set
        # only after this row's savepoint releases.
        if performer_id not in performer_seen:
            _upsert_box_performer(
                conn, endpoint, performers_by_id[performer_id], now
            )

    # Tags keep their JSON on the row (the card shows them) and an indexed
    # link here, so a subscribed tag can be read like a performer. They are
    # diffed for the same reason as the performers'.
    wanted_tags = []
    seen_tags = set()
    for tag in all_tags:
        tag_id = tag["id"]
        if tag_id and tag_id not in seen_tags:
            seen_tags.add(tag_id)
            wanted_tags.append(tag_id)
    _diff_links(conn, "tag", endpoint, scene_id, wanted_tags, old_tags)

    if studio_id:
        stored_studio = studio_rows.get(studio_id, _MISSING)
        if stored_studio is _MISSING:
            stored_studio = _studio_row(conn, endpoint, studio_id)
        # Same presence rule as box_performers: source rows carry every key,
        # hand-built rows may omit one and keep what is stored.
        if "name" not in studio:
            studio_name = stored_studio["name"] if stored_studio else ""
        if "image" not in studio:
            studio_image = stored_studio["image"] if stored_studio else ""
        merged = {"name": studio_name, "image": studio_image}
        if _changed(stored_studio, merged):
            conn.execute(
                """
                INSERT INTO box_studios (
                    endpoint,
                    box_studio_id,
                    name,
                    image
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT(endpoint, box_studio_id) DO UPDATE SET
                    name = excluded.name,
                    image = excluded.image
                """,
                (endpoint, studio_id, studio_name, studio_image),
            )
        studio_rows[studio_id] = merged

    # Only a row that wrote every part updates the page's baseline; a
    # duplicate scene row later in the page diffs against what this row wrote,
    # while a row that failed stays diffed against the page's first read.
    old_performers.clear()
    old_performers.update(wanted_performers)
    old_tags.clear()
    old_tags.update(wanted_tags)
    return existed, wanted_performers


def _ids(values, lower=False):
    """Non-empty id strings, stripped, without duplicates, in order.

    Entity ids are stored lowercased (`fields.entity_key`); scene ids keep
    their case, so the caller says which form it passes with `lower`.
    """
    cleaned = {
        fields.entity_key(item) if lower else str(item).strip()
        for item in values or []
    }
    cleaned.discard("")
    return sorted(cleaned)


def linked_scene_ids(conn, endpoint, kind, target_ids):
    """The stored scene ids linked to an entity on one source.

    Performers and tags live in their link tables; a studio is
    `scenes.studio_id`, so its rows come from the scene table.
    """
    ids = _ids(target_ids, lower=True)
    if not ids:
        return set()
    if kind == "studio":
        table, column = "scenes", "studio_id"
    else:
        pair = _link_table(kind)
        if pair is None:
            return set()
        table, column = pair
    clause, args = in_clause(column, ids)
    sql = (
        f"SELECT box_scene_id FROM {table}"
        f" WHERE endpoint = ? AND {clause}"
    )
    rows = conn.execute(sql, [endpoint, *args]).fetchall()
    return {str(row[0]) for row in rows}


def prune_links(conn, endpoint, kind, target_ids, stale_ids):
    """Drop the entity's links to the scene ids a complete walk no longer lists.

    Callers pass only links that existed before the walk started (see
    `linked_scene_ids`): a link another process added while the pages were
    read is not the walk's to judge. Only the link goes — the scene row is
    shared with other entities and other streams — and the caller owns the
    transaction that commits or rolls back the delete.

    Studios have no link table: the relationship is `scenes.studio_id`, so a
    stale studio row has its attribution cleared instead.
    """
    ids = _ids(target_ids, lower=True)
    stale_ids = _ids(stale_ids)
    if not ids or not stale_ids:
        return 0
    if kind == "studio":
        statement = "UPDATE scenes SET studio_id='', studio_name=''"
        column = "studio_id"
    else:
        pair = _link_table(kind)
        if pair is None:
            return 0
        table, column = pair
        statement = "DELETE FROM " + table
    targets, target_args = in_clause(column, ids)
    stale, scene_args = in_clause("box_scene_id", stale_ids)
    sql = f"""
        {statement}
        WHERE endpoint = ? AND {targets} AND {stale}
    """
    cursor = conn.execute(sql, [endpoint, *target_args, *scene_args])
    return cursor.rowcount


def _link_sets(conn, kind, endpoint, scene_ids):
    """The links one page's scenes already have, keyed by scene id.

    Read inside the page's write transaction: the sets it returns are the
    baseline each scene's diff writes against.
    """
    table, column = _link_table(kind)
    found = {}
    ids = [str(item) for item in scene_ids if str(item or "").strip()]
    for start in range(0, len(ids), BATCH):
        chunk = ids[start:start + BATCH]
        marks = ",".join("?" for _ in chunk)
        sql = (
            f"SELECT box_scene_id, {column} FROM {table}"
            f" WHERE endpoint = ? AND box_scene_id IN ({marks})"
        )
        rows = conn.execute(sql, [endpoint, *chunk]).fetchall()
        for scene_id, link_id in rows:
            found.setdefault(str(scene_id), set()).add(str(link_id))
    return found


def _diff_links(conn, kind, endpoint, scene_id, wanted, old):
    """Write the links a row gained or lost; unchanged links are untouched."""
    table, column = _link_table(kind)
    for link_id in old - set(wanted):
        sql = (
            f"DELETE FROM {table}"
            " WHERE endpoint = ? AND box_scene_id = ?"
            f" AND {column} = ?"
        )
        conn.execute(sql, (endpoint, scene_id, link_id))
    for link_id in wanted:
        if link_id not in old:
            sql = (
                f"INSERT OR IGNORE INTO {table} (endpoint, box_scene_id, {column})"
                " VALUES (?, ?, ?)"
            )
            conn.execute(sql, (endpoint, scene_id, link_id))


def _page_tags(scenes):
    """The tag names a page carries, keyed by the normalized tag id."""
    names = {}
    for scene in scenes:
        if not isinstance(scene, dict):
            continue
        for tag in fields.tag_list(scene.get("tags")):
            tag_id = tag["id"]
            if not tag_id:
                continue
            name = fields.optional_text(tag["name"], 200)
            if name:
                names[tag_id] = name
    return names


def _upsert_box_tag_names(conn, endpoint, names):
    if not names:
        return
    stored = _preload_rows(
        conn, endpoint, "box_tags", "box_tag_id", "name", names
    )
    changed = [
        (endpoint, tag_id, name)
        for tag_id, name in names.items()
        if stored.get(tag_id) is None or stored[tag_id]["name"] != name
    ]
    if not changed:
        return
    conn.executemany(
        """
        INSERT INTO box_tags (endpoint, box_tag_id, name)
        VALUES (?, ?, ?)
        ON CONFLICT(endpoint, box_tag_id) DO UPDATE SET
            name = excluded.name
        """,
        changed,
    )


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
    # One write transaction per page, opened immediately. The write lock is
    # taken before the first row's existence SELECT, so no row can read on a
    # snapshot another process invalidates before its INSERT. A deferred
    # transaction fails that read-to-write upgrade with SQLITE_BUSY_SNAPSHOT
    # ("database is locked") without calling the busy handler, and the row
    # was dropped while a read or a sync ran beside the scan. One commit per
    # page also replaces one fsync per row; the per-row savepoints still keep
    # a bad row from taking the page down.
    # The page owns its transaction boundary: one immediate transaction is
    # what keeps a concurrent writer from invalidating the snapshot between a
    # row's read and its write. A connection that arrives with an implicit
    # transaction open (a store helper that wrote without committing) is
    # committed here; otherwise the BEGIN would raise and drop the page.
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        page = scenes[:MAX_PAGE_SCENES]
        scene_ids = [
            str(scene.get("id"))
            if isinstance(scene, dict) and scene.get("id") is not None
            else ""
            for scene in page
        ]
        existing_performers = _link_sets(conn, "performer", endpoint, scene_ids)
        existing_tags = _link_sets(conn, "tag", endpoint, scene_ids)
        existing_scenes = _preload_rows(
            conn, endpoint, "scenes", "box_scene_id", _SCENE_FIELDS, scene_ids
        )
        studio_ids = [
            _scene_studio_id(_scene_studio(scene))
            for scene in page
            if isinstance(scene, dict)
        ]
        existing_studios = _preload_rows(
            conn, endpoint, "box_studios", "box_studio_id",
            _STUDIO_FIELDS, studio_ids
        )
        # The tag picker aggregates `scene_tags` and reads names from
        # `box_tags`; a page writes each tag's name once and only when it moved.
        _upsert_box_tag_names(conn, endpoint, _page_tags(page))
        for index, scene in enumerate(page):
            scene_id = scene_ids[index]
            # One bad row must not lose the page, and must not leave half of
            # itself behind either: a scene row written before its performers
            # failed would be a card with a missing cast until its next walk.
            conn.execute("SAVEPOINT scene_upsert")
            try:
                existed, written = _upsert_scene(
                    conn,
                    endpoint,
                    scene,
                    now,
                    _plugin_dir or "",
                    performer_seen=performer_seen,
                    old_performers=existing_performers.setdefault(
                        scene_id, set()
                    ),
                    old_tags=existing_tags.setdefault(scene_id, set()),
                    scene_row=existing_scenes.pop(scene_id, _MISSING),
                    studio_rows=existing_studios,
                )
                if existed:
                    known += 1
                upserted += 1
            except Exception as exc:  # one bad row must not lose the page
                conn.execute("ROLLBACK TO scene_upsert")
                conn.execute("RELEASE scene_upsert")
                errors.append("scene {}: {}".format(scene_id or index, exc))
            else:
                conn.execute("RELEASE scene_upsert")
                performer_seen.update(written)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    if len(scenes) > MAX_PAGE_SCENES:
        errors.append("page truncated to {} scenes".format(MAX_PAGE_SCENES))
    return {"upserted": upserted, "known": known, "errors": errors}


def upsert_page(conn, endpoint, rows, plugin_dir="", code="catalog.pageNotStored"):
    """Write one source page and require that it was stored.

    A page the store could not take must not be recorded as read: a caller
    that keeps a cursor or a watermark uses this rather than `upsert`, so a
    fully failed page leaves the position where it was and the next pass
    retries. A partially stored page keeps what it wrote and logs the rest —
    the per-row savepoint's contract; retrying the whole page forever over
    one bad row would stall the stream.
    """
    outcome = upsert(conn, {"endpoint": endpoint, "scenes": rows}, plugin_dir)
    stored = int(outcome.get("upserted") or 0)
    errors = outcome.get("errors") or []
    if errors:
        log.warn(
            "catalog page: {} of {} rows not stored: {}".format(
                len(errors), len(rows), errors[0]
            )
        )
    if rows and not stored:
        raise PluginError(code)
    return stored
