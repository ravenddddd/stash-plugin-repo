"""The catalog reads: cards, counts and the filter picker's aggregations.

Every read here is local. The caller (`ops/streams.py`) is what talks to a
source; these functions only read what a crawl already wrote.
"""

import json

from .. import criteria as criteria_filter
from .. import db, fields, search, shuffle
from ..sql import in_clause
from . import filters, projection
from .constants import BATCH


def states(conn, scenes):
    """Attach `state` to each card: owned, ignored, wanted or none.

    One query per fact for the whole page; the page is at most a few hundred
    keys and every lookup is a primary-key hit.
    """
    keys = [fields.stash_key(row["endpoint"], row["id"]) for row in scenes]
    states = {key: "none" for key in keys}
    owned = {}
    for start in range(0, len(keys), BATCH):
        chunk = keys[start:start + BATCH]
        marks = ",".join("?" for _ in chunk)
        for key, local_id in conn.execute(
            "SELECT key, local_id FROM owned_keys"
            " WHERE key IN ({})".format(marks),
            chunk,
        ):
            states[key] = "owned"
            owned[key] = local_id
        for key, kind in conn.execute(
            "SELECT key, kind FROM decisions WHERE key IN ({})"
            " ORDER BY created_at".format(marks),
            chunk,
        ):
            # Owned outranks an intention; wanted and ignored never coexist.
            if states.get(key) == "owned":
                continue
            states[key] = "ignored" if kind == "ignored" else "wanted"
    for row, key in zip(scenes, keys):
        row["state"] = states.get(key, "none")
        # The owning list's attach step reads this; a source-only row has none.
        row["local_scene_id"] = owned.get(key, "")
    return scenes


def count_entity(conn, endpoint, kind, target_ids):
    """Rows stored for one entity's id set, with no filter of any kind.

    The ids are the entity's links on one source: a local tag may carry
    several stash-box tags, and its list is their union. This is the number
    "the store holds the whole list" is judged by, so it must be comparable
    with the source's own count: a released/owned/decision filter would make
    it smaller for reasons that have nothing to do with coverage.
    """
    values = (
        target_ids if isinstance(target_ids, list) else [target_ids]
    )
    ids = [
        str(item or "").strip().lower()
        for item in values
        if str(item or "").strip()
    ]
    if not ids:
        return 0
    if kind == "performer":
        match, args = in_clause("sp.box_performer_id", ids)
        clause = (
            "EXISTS (SELECT 1 FROM scene_performers sp"
            " WHERE sp.endpoint = s.endpoint"
            " AND sp.box_scene_id = s.box_scene_id"
            " AND {match})".format(match=match)
        )
    elif kind == "studio":
        clause, args = in_clause("s.studio_id", ids)
    elif kind == "tag":
        match, args = in_clause("st.box_tag_id", ids)
        clause = (
            "EXISTS (SELECT 1 FROM scene_tags st"
            " WHERE st.endpoint = s.endpoint"
            " AND st.box_scene_id = s.box_scene_id"
            " AND {match})".format(match=match)
        )
    else:
        return 0
    row = conn.execute(
        "SELECT COUNT(*) FROM scenes s WHERE s.endpoint = ? AND " + clause,
        [str(endpoint or "").strip().lower(), *args],
    ).fetchone()
    return int(row[0] if row else 0)


def count_existing(conn, endpoint, scene_ids):
    """How many of `scene_ids` are already stored for this endpoint."""
    ids = [str(item) for item in scene_ids or [] if str(item or "").strip()]
    if not ids:
        return 0
    clause, args = in_clause("box_scene_id", ids)
    row = conn.execute(
        "SELECT COUNT(*) FROM scenes WHERE endpoint = ? AND " + clause,
        [str(endpoint or "").strip().lower(), *args],
    ).fetchone()
    return int(row[0] if row else 0)


def _rows_for_pairs(conn, pairs):
    """The `_SELECT` rows for `(endpoint, id)` pairs, keyed by pair.

    Queried `BATCH` pairs at a time: one statement can bind only so many
    variables, and a shuffled read may name every filtered key.
    """
    found = {}
    for start in range(0, len(pairs), BATCH):
        chunk = pairs[start:start + BATCH]
        conditions = " OR ".join(
            "(s.endpoint=? AND s.box_scene_id=?)" for _ in chunk
        )
        params = [value for row in chunk for value in row]
        for row in conn.execute(
            projection._SELECT + " WHERE " + conditions, params
        ):
            found[(row["endpoint"], row["box_scene_id"])] = row
    return found


def _shuffled_rows(
    conn, where, params, limit, offset, seed, direction, window=None
):
    """One page of the filtered rows in the seeded shuffle.

    The key set is read first (the filters have already narrowed it), ranked
    in Python and sliced; the page's rows are then fetched by key and put
    back in that order. The shuffle stays a list-wide one: paging never
    re-ranks a window.

    A list with a window ("newest" answers the stored pages) shuffles only
    the rows inside it, taken in their newest-first order. Ranking the whole
    filtered catalog made a page turn read and sort rows the pager could
    never reach: `page_limit` already stops at the window.
    """
    sql = "SELECT s.endpoint, s.box_scene_id FROM scenes s" + where
    args = list(params)
    if window is not None:
        sql += " ORDER BY s.release_date DESC, s.box_scene_id LIMIT ?"
        args.append(max(0, int(window)))
    keys = [(row[0], row[1]) for row in conn.execute(sql, args)]
    keys = shuffle.order_keys(keys, seed, direction == "DESC")
    page = (
        keys[offset:] if limit is None else keys[offset:offset + limit]
    )
    if not page:
        return []
    found = _rows_for_pairs(conn, page)
    return [found[key] for key in page if key in found]


def scenes(conn, payload, plugin_dir=None):
    """The local read every view shares: one card per row, newest first."""
    with db.read_snapshot(conn):
        return _scenes(conn, payload, plugin_dir)


def _scenes(conn, payload, plugin_dir=None):
    clauses, params = filters._where(payload)
    # The free-text search: every term must match one of the catalog's text
    # fields or an entity it carries (see `search.clause`).
    search.apply(clauses, params, payload.get("q"))
    # A "newest" view served from the store is the newest window the source
    # pages stored, not the whole catalog: `newest_rows` caps the list to the
    # first N rows of its own order (`catalog.stream` passes the stored pages
    # for a cache-only read). The cap applies after the filters, so a
    # released-only list still starts at its newest released row.
    newest_rows = payload.get("newest_rows")
    window = (
        newest_rows
        if isinstance(newest_rows, int) and newest_rows >= 0
        else None
    )
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

    limit = payload.get("limit", 100)
    if not isinstance(limit, int):
        limit = 100
    if limit <= 0:
        limit = None  # the whole result, for a fully scanned entity
    else:
        limit = min(limit, 5000)
    offset = payload.get("offset", 0)
    if not isinstance(offset, int) or offset < 0:
        offset = 0

    requested_states = criteria_filter.decision_states(payload)
    hidden_count = None
    if "ignored" not in requested_states:
        # One scan answers both numbers: the rows the state filter shows and
        # the ones it would show with ignored added back, so the ignore filter
        # is not paid for twice over the same joins.
        shown_sql, shown_args = criteria_filter.decision_clause(
            requested_states
        )
        widened_sql, widened_args = criteria_filter.decision_clause(
            [*requested_states, "ignored"]
        )
        # Adding ignored can complete the set, and a complete set names no
        # clause: every row counts.
        widened_sql = widened_sql or "1"
        base_criteria = dict(payload.get("criteria") or {})
        base_criteria.pop("scene_state", None)
        base_payload = dict(
            payload,
            criteria=base_criteria,
            decision_states=list(criteria_filter.DECISION_STATES),
        )
        base_clauses, base_params = filters._where(base_payload)
        # The count scan has to see the same rows as the page it describes:
        # `_where` does not know the free-text term, so apply it here too.
        search.apply(base_clauses, base_params, payload.get("q"))
        base_where = (
            " WHERE " + " AND ".join(base_clauses) if base_clauses else ""
        )
        shown, widened = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN (" + shown_sql + ") THEN 1"
            " ELSE 0 END), 0), COALESCE(SUM(CASE WHEN (" + widened_sql
            + ") THEN 1 ELSE 0 END), 0) FROM scenes s" + base_where,
            # The CASEs live in the SELECT list, so their placeholders bind
            # before the WHERE's.
            [*shown_args, *widened_args, *base_params],
        ).fetchone()
        count = int(shown or 0)
        # The tail subtracts the shown count from this one; store the widened
        # count, not the difference.
        hidden_count = int(widened or 0)
    else:
        count = int(
            conn.execute(
                "SELECT COUNT(*) FROM scenes s" + where, params
            ).fetchone()[0]
            or 0
        )
    # The window is the list's reach: `newest_rows` says how many rows the
    # stored pages cover. The page never reads past it, and the index stops
    # there too.
    page_limit = limit
    if window is not None:
        count = min(int(count), window)
        remaining = max(0, window - offset)
        page_limit = (
            remaining if page_limit is None else min(page_limit, remaining)
        )

    # The list's order. The key names a column (or the decision join); the
    # direction is applied to it alone. Unmarked rows and empty text values go
    # last either way. The default is the feed's newest-first date order.
    sort = str(payload.get("sort") or "date").strip().lower()
    direction = "ASC" if str(
        payload.get("direction") or "desc"
    ).strip().lower() == "asc" else "DESC"
    join = ""
    if sort == "marked":
        join = (
            " LEFT JOIN (SELECT key, MAX(created_at) AS marked_at"
            " FROM decisions GROUP BY key) dm ON dm.key = s.stash_key"
        )
        order = (
            " ORDER BY dm.marked_at IS NULL, dm.marked_at "
            + direction
            + ", s.release_date DESC, s.box_scene_id"
        )
    elif sort == "duration":
        order = (
            " ORDER BY s.duration "
            + direction
            + ", s.release_date DESC, s.box_scene_id"
        )
    elif sort in ("studio", "code", "title"):
        column = {
            "studio": "s.studio_name",
            "code": "s.code",
            "title": "s.title",
        }[sort]
        order = (
            " ORDER BY ({0} IS NULL OR {0} = '') ASC, {0} {1},"
            " s.release_date DESC, s.box_scene_id".format(column, direction)
        )
    elif sort in ("tag_count", "performer_count"):
        table = "scene_tags" if sort == "tag_count" else "scene_performers"
        order = (
            " ORDER BY (SELECT COUNT(*) FROM " + table + " x"
            " WHERE x.endpoint = s.endpoint"
            " AND x.box_scene_id = s.box_scene_id) "
            + direction
            + ", s.release_date DESC, s.box_scene_id"
        )
    elif sort == "random":
        # Handled below: the shuffle is ranked in Python (see `shuffle`).
        order = " ORDER BY s.box_scene_id"
    elif sort == "date":
        order = (
            " ORDER BY s.release_date " + direction + ", s.box_scene_id"
        )
    else:
        order = " ORDER BY s.release_date DESC, s.box_scene_id"
    if sort == "random":
        rows = _shuffled_rows(
            conn,
            where,
            params,
            page_limit,
            offset,
            payload.get("seed"),
            direction,
            window,
        )
    elif window is not None:
        # The window is the list's set, not a limit on the requested order:
        # take the newest N filtered keys first, then apply the caller's
        # order and slice inside them. Applying `newest_rows` after a
        # date-ascending or duration order walked the whole catalog and
        # served rows outside the stored newest window.
        cte = (
            "WITH windowed AS (SELECT s.endpoint AS endpoint,"
            " s.box_scene_id AS box_scene_id FROM scenes s"
            + where
            + " ORDER BY s.release_date DESC, s.box_scene_id LIMIT ?)"
        )
        sql = (
            cte
            + " "
            + projection._SELECT
            + " JOIN windowed w ON w.endpoint = s.endpoint"
            + " AND w.box_scene_id = s.box_scene_id"
            + join
            + order
        )
        rows = conn.execute(
            sql + " LIMIT ? OFFSET ?",
            params + [window, page_limit, offset],
        ).fetchall()
    else:
        sql = projection._SELECT + join + where + order
        rows = conn.execute(
            sql + " LIMIT ? OFFSET ?",
            params + [-1 if page_limit is None else page_limit, offset],
        ).fetchall()

    # How many rows the ignore filter took out of this view. It is a count,
    # not a list: the UI says "N hidden" and offers the toggle.
    hidden_ignored = 0
    if hidden_count is not None:
        if window is not None:
            hidden_count = min(hidden_count, window)
        hidden_ignored = max(0, hidden_count - count)

    return {
        "count": count,
        "hidden_ignored": hidden_ignored,
        "scenes": states(
            conn,
            projection._verify_images(
                plugin_dir, projection._list_rows(conn, rows)
            ),
        ),
    }


def scene(conn, payload, plugin_dir=None):
    """One scene with everything the modal shows, for a catalog-only open.

    The row carries its ownership state, the way a list row does: the dialog
    re-reads this row on refresh and must not lose the library's cover.
    """
    with db.read_snapshot(conn):
        return _scene(conn, payload, plugin_dir)


def _scene(conn, payload, plugin_dir=None):
    endpoint = fields.part(payload, "endpoint")
    scene_id = fields.text(payload, "scene_id").strip()
    row = conn.execute(
        projection._SELECT + " WHERE s.endpoint=? AND s.box_scene_id=?",
        (endpoint, scene_id),
    ).fetchone()
    if not row:
        return {"scene": None}
    detail = projection._verify_images(
        plugin_dir, projection._scene_rows(conn, [row])
    )[0]
    states(conn, [detail])
    return {"scene": detail}


def card(conn, endpoint, scene_id, plugin_dir=None):
    """The list projection for one stored row, or None."""
    with db.read_snapshot(conn):
        return _card(conn, endpoint, scene_id, plugin_dir)


def _card(conn, endpoint, scene_id, plugin_dir=None):
    endpoint = (endpoint or "").strip().lower()
    scene_id = (scene_id or "").strip()
    row = conn.execute(
        projection._SELECT + " WHERE s.endpoint=? AND s.box_scene_id=?",
        (endpoint, scene_id),
    ).fetchone()
    return (
        projection._verify_images(
            plugin_dir, projection._list_rows(conn, [row])
        )[0]
        if row
        else None
    )


def cards_for(conn, pairs, plugin_dir=None):
    """The card projection for `(endpoint, id)` pairs, keyed by pair."""
    with db.read_snapshot(conn):
        return _cards_for(conn, pairs, plugin_dir)


def _cards_for(conn, pairs, plugin_dir=None):
    found = _rows_for_pairs(conn, pairs)
    rows = [found[pair] for pair in pairs if pair in found]
    cards = projection._verify_images(
        plugin_dir, projection._list_rows(conn, rows)
    )
    return {
        (row["endpoint"], row["box_scene_id"]): card
        for row, card in zip(rows, cards)
    }


def performer(conn, payload, _plugin_dir=None):
    """One box performer's profile fields, as the sync stored them."""
    endpoint = fields.part(payload, "endpoint")
    performer_id = fields.text(payload, "performer_id").strip().lower()
    row = conn.execute(
        "SELECT box_performer_id, name, image, gender, birth_date, country,"
        " aliases_json FROM box_performers"
        " WHERE endpoint=? AND box_performer_id=?",
        (endpoint, performer_id),
    ).fetchone()
    if not row:
        return {"performer": None}
    try:
        aliases = json.loads(row[6] or "[]")
    except ValueError:
        aliases = []
    if not isinstance(aliases, list):
        aliases = []
    return {
        "performer": {
            "id": row[0],
            "name": row[1] or "",
            "image": row[2] or "",
            "gender": row[3] or "",
            "birth_date": row[4] or "",
            "country": row[5] or "",
            "aliases": [str(alias) for alias in aliases if alias],
        }
    }


def cached_performers(conn, payload, plugin_dir=None):
    """The performers the stored scenes carry, by how many scenes carry them.

    A cached read: no source request. The scene clauses are the cached films
    list's own (`_where`), so "which scenes are cached" and "who is in them"
    answer with the same rows. The search is over the performer's name and
    aliases; the gender and library switches are the page's.
    """
    endpoint = fields.part(payload, "endpoint").strip().lower()
    if not endpoint:
        raise ValueError("catalog.cached_performers needs an endpoint")
    payload = dict(payload, endpoint=endpoint)
    clauses, params = filters._where(payload)
    for term in search.terms(payload.get("q")):
        like = "%" + term + "%"
        clauses.append("(bp.name LIKE ? OR bp.aliases_json LIKE ?)")
        params.extend([like, like])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    limit = payload.get("limit", 2000)
    if not isinstance(limit, int):
        limit = 2000
    if limit <= 0:
        # A caller that wants the whole list (the paged performers read)
        # asks for 0; the wire default stays a bounded page.
        limit = None
    else:
        limit = min(limit, 5000)
    # The scene_performers PK and the unique bp/image_files rows make each
    # joined link one row, so COUNT(*) is the scene count and grouping by the
    # performer id keeps every selected column deterministic; SQLite can use
    # the covering link index without temp GROUP BY/count(DISTINCT) trees.
    sql = (
        "SELECT sp.box_performer_id, COALESCE(bp.name, ''),"
        " COALESCE(bp.image, ''), COALESCE(bp.gender, ''),"
        " COALESCE(bp.birth_date, ''), COALESCE(bp.country, ''),"
        " COALESCE(f.rel_path, ''),"
        " COUNT(*) AS scene_count,"
        " MAX(s.release_date),"
        " COALESCE(bp.aliases_json, '[]')"
        " FROM scenes s"
        " JOIN scene_performers sp"
        "   ON sp.endpoint = s.endpoint"
        "  AND sp.box_scene_id = s.box_scene_id"
        " LEFT JOIN box_performers bp"
        "   ON bp.endpoint = sp.endpoint"
        "  AND bp.box_performer_id = sp.box_performer_id"
        " LEFT JOIN image_files f ON f.source_url = bp.image"
        + where
        + " GROUP BY sp.box_performer_id"
        " ORDER BY scene_count DESC, bp.name COLLATE NOCASE ASC"
    )
    if limit is None:
        rows = conn.execute(sql, params).fetchall()
    else:
        rows = conn.execute(sql + " LIMIT ?", [*params, limit]).fetchall()

    def aliases(text):
        try:
            parsed = json.loads(text or "[]")
        except ValueError:
            return []
        if not isinstance(parsed, list):
            return []
        return [str(alias) for alias in parsed if alias]

    performers = [
        {
            "id": row[0],
            "name": row[1],
            "image": fields.image_url(row[2], endpoint),
            "gender": row[3],
            "birth_date": row[4],
            "country": row[5],
            "image_local": row[6],
            "scene_count": int(row[7]),
            "newest": row[8] or "",
            # The alias criterion reads this on the cached list; a row
            # without it matched nothing on INCLUDES and everything on
            # EXCLUDES.
            "aliases": aliases(row[9]),
        }
        for row in rows
    ]
    return projection.verify_performer_images(plugin_dir, performers)
