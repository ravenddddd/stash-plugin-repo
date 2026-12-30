"""The catalog reads: cards, counts and the filter picker's aggregations.

Every read here is local. The caller (`ops/streams.py`) is what talks to a
source; these functions only read what a crawl already wrote.
"""

import json

from .. import criteria as criteria_filter
from .. import db, fields, search, shuffle
from ..sql import in_clause, reset_temp
from . import filters, projection
from .constants import BATCH

# A free-text match covering more than one in this many scenes is paged
# through the date index's short circuit instead of the materialized keys.
_BROAD_MATCH_RATIO = 10
_RANKED_SORT_TABLES = {
    "tag_count": "scene_tags",
    "performer_count": "scene_performers",
}
_MARKED_AT_SQL = """
    SELECT key,
           MAX(created_at) AS marked_at
    FROM decisions
    GROUP BY key
"""
_UNMARKED_SQL = """
    NOT EXISTS (
        SELECT 1
        FROM decisions d
        WHERE d.key = s.stash_key
    )
"""


def states(conn, scenes):
    """Attach `state` to each card: owned, hidden, wanted or none.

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
            # Owned outranks an intention; wanted and hidden never coexist.
            if states.get(key) == "owned":
                continue
            states[key] = "hidden" if kind == "hidden" else "wanted"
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
        clause = f"""
            EXISTS (
                SELECT 1
                FROM scene_performers sp
                WHERE sp.endpoint = s.endpoint
                  AND sp.box_scene_id = s.box_scene_id
                  AND {match}
            )
        """
    elif kind == "studio":
        clause, args = in_clause("s.studio_id", ids)
    elif kind == "tag":
        match, args = in_clause("st.box_tag_id", ids)
        clause = f"""
            EXISTS (
                SELECT 1
                FROM scene_tags st
                WHERE st.endpoint = s.endpoint
                  AND st.box_scene_id = s.box_scene_id
                  AND {match}
            )
        """
    else:
        return 0
    sql = f"""
        SELECT COUNT(*)
        FROM scenes s
        WHERE s.endpoint = ? AND {clause}
    """
    row = conn.execute(
        sql,
        [str(endpoint or "").strip().lower(), *args],
    ).fetchone()
    return int(row[0] if row else 0)


def count_existing(conn, endpoint, scene_ids):
    """How many of `scene_ids` are already stored for this endpoint."""
    ids = [str(item) for item in scene_ids or [] if str(item or "").strip()]
    if not ids:
        return 0
    clause, args = in_clause("box_scene_id", ids)
    sql = f"SELECT COUNT(*) FROM scenes WHERE endpoint = ? AND {clause}"
    row = conn.execute(
        sql,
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
        sql = f"""
            {projection._SELECT}
            WHERE {conditions}
        """
        for row in conn.execute(sql, params):
            found[(row["endpoint"], row["box_scene_id"])] = row
    return found


def _rows_in_order(conn, page):
    """The `_SELECT` rows for page keys, back in that order."""
    if not page:
        return []
    found = _rows_for_pairs(conn, page)
    return [found[key] for key in page if key in found]


def _shuffled_rows(conn, key_sql, key_args, limit, offset, seed, direction):
    """One page of the filtered rows in the seeded shuffle.

    `key_sql` selects the `(endpoint, box_scene_id)` keys to rank; they are
    ranked in Python and sliced, then the page's rows are fetched by key and
    put back in that order. The shuffle stays a list-wide one: paging never
    re-ranks a window, and the caller narrows a windowed list or reads the
    materialized key set before handing the query in.
    """
    keys = [(row[0], row[1]) for row in conn.execute(key_sql, key_args)]
    keys = shuffle.order_keys(keys, seed, direction == "DESC")
    page = (
        keys[offset:] if limit is None else keys[offset:offset + limit]
    )
    return _rows_in_order(conn, page)


def scenes(conn, payload, plugin_dir=None):
    """The local read every view shares: one card per row, newest first."""
    with db.read_snapshot(conn):
        return _scenes(conn, payload, plugin_dir)


def _state_filter(sql, prefix):
    """The page's state condition with the caller's WHERE/AND prefix."""
    return f"{prefix} ({sql})" if sql else ""


def _state_counts(
    conn, from_sql, from_args, requested_states, key="s.stash_key"
):
    """The shown and hidden-included counts in one scan.

    `from_sql` is the FROM clause, table alias and WHERE included. The two
    CASEs live in the SELECT list, so their placeholders bind before the
    FROM's. `shown_sql`/`shown_args` are the state filter for the page.
    """
    shown_sql, shown_args = criteria_filter.decision_clause(
        requested_states, key=key
    )
    widened_sql, widened_args = criteria_filter.decision_clause(
        [*requested_states, "hidden"], key=key
    )
    # Adding hidden can complete the set, and a complete set names no
    # clause: every row counts.
    widened_sql = widened_sql or "1"
    sql = f"""
        SELECT COALESCE(SUM(CASE WHEN ({shown_sql}) THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN ({widened_sql}) THEN 1 ELSE 0 END), 0)
        FROM {from_sql}
    """
    shown, widened = conn.execute(
        sql, [*shown_args, *widened_args, *from_args]
    ).fetchone()
    return shown_sql, shown_args, int(shown or 0), int(widened or 0)


def _keyed_page_sql(table, alias, filters_sql, tail_sql, join_sql=""):
    """The card projection driven by a temp key table joined to `scenes`."""
    return f"""
        {projection._SELECT_COLUMNS}
        FROM {table} {alias}
        CROSS JOIN scenes s
        {projection._SELECT_JOINS}
        {join_sql}
        WHERE s.endpoint = {alias}.endpoint
          AND s.box_scene_id = {alias}.box_scene_id{filters_sql}
        {tail_sql}
        LIMIT ? OFFSET ?
    """


def _is_dense_match(conn, count, endpoint):
    """Whether a match covers enough of the endpoint to rank or split it.

    Ranking and marked paging scan or build across the endpoint; when the
    filters leave only a small slice, the indexed filtered scan is cheaper.
    """
    if not count:
        return False
    threshold = count * _BROAD_MATCH_RATIO
    scene_where = " WHERE s.endpoint = ?" if endpoint else ""
    args = [endpoint, threshold] if endpoint else [threshold]
    sql = f"""
        SELECT COUNT(*)
        FROM (
            SELECT 1
            FROM scenes s
            {scene_where}
            LIMIT ?
        )
    """
    total = int(conn.execute(sql, args).fetchone()[0] or 0)
    return threshold > total


def _ranked_scene_rows(
    conn, table, endpoint, direction, clauses, params, limit, offset
):
    """One page sorted by link count, driven by an ordered temp table.

    Link counts are materialized for the stored scenes once (a scene without
    links stays at zero); the page then walks that order and applies the
    filters until `LIMIT` is filled, instead of sorting the whole catalog.
    """
    reset_temp(
        conn,
        "sdl_ranked",
        """
        CREATE TEMP TABLE IF NOT EXISTS sdl_ranked (
            endpoint TEXT NOT NULL,
            box_scene_id TEXT NOT NULL,
            sort_key INTEGER NOT NULL,
            no_date INTEGER NOT NULL,
            release_date TEXT NOT NULL,
            PRIMARY KEY (
                sort_key,
                no_date,
                release_date DESC,
                box_scene_id,
                endpoint
            )
        ) WITHOUT ROWID
        """,
    )
    count_where = " WHERE endpoint = ?" if endpoint else ""
    scene_where = " WHERE s.endpoint = ?" if endpoint else ""
    endpoint_args = [endpoint, endpoint] if endpoint else []
    # A smaller key sorts first; descending counts use the negated count.
    sign = "-" if direction == "DESC" else ""
    key_sql = f"{sign}COALESCE(c.n, 0)"
    conn.execute(
        f"""
        INSERT INTO sdl_ranked(
            endpoint,
            box_scene_id,
            sort_key,
            no_date,
            release_date
        )
        SELECT s.endpoint,
               s.box_scene_id,
               {key_sql},
               s.release_date IS NULL,
               COALESCE(s.release_date, '')
        FROM scenes s
        LEFT JOIN (
            SELECT endpoint,
                   box_scene_id,
                   COUNT(*) AS n
            FROM {table}
            {count_where}
            GROUP BY endpoint, box_scene_id
        ) c
          ON c.endpoint = s.endpoint
         AND c.box_scene_id = s.box_scene_id
        {scene_where}
        """,
        endpoint_args,
    )
    filters_sql = f" AND ({' AND '.join(clauses)})" if clauses else ""
    order_sql = """
        ORDER BY r.sort_key,
                 r.no_date,
                 r.release_date DESC,
                 r.box_scene_id
    """
    sql = _keyed_page_sql(
        "temp.sdl_ranked", "r", filters_sql, order_sql
    )
    limit_arg = -1 if limit is None else limit
    return conn.execute(sql, [*params, limit_arg, offset]).fetchall()


def _marked_scene_rows(conn, clauses, params, limit, offset, direction):
    """One page ordered by decision mark time, then date.

    Marked rows are few and come from `decisions`; the rest keep the date
    index order, so neither query sorts the whole catalog.
    """
    inner = " AND ".join(clauses)
    filters_sql = f" AND {inner}" if inner else ""
    marked_sql = f"""
        SELECT s.endpoint,
               s.box_scene_id
        FROM ({_MARKED_AT_SQL}) dm
        CROSS JOIN scenes s
        WHERE s.stash_key = dm.key{filters_sql}
        ORDER BY dm.marked_at {direction},
                 s.release_date DESC,
                 s.box_scene_id
    """
    marked_args = list(params)
    if limit is not None:
        marked_sql += " LIMIT ?"
        marked_args.append(offset + limit)
    marked = [
        (row[0], row[1])
        for row in conn.execute(marked_sql, marked_args)
    ]
    page = (
        marked[offset:]
        if limit is None
        else marked[offset:offset + limit]
    )
    remaining = None if limit is None else limit - len(page)
    if remaining is None or remaining > 0:
        unmarked_where = (
            f" WHERE {inner} AND {_UNMARKED_SQL}"
            if inner
            else f" WHERE {_UNMARKED_SQL}"
        )
        unmarked_sql = f"""
            SELECT s.endpoint,
                   s.box_scene_id
            FROM scenes s
            {unmarked_where}
            ORDER BY s.release_date DESC,
                     s.box_scene_id
            LIMIT ? OFFSET ?
        """
        unmarked_limit = -1 if remaining is None else remaining
        unmarked_offset = max(0, offset - len(marked))
        page.extend(
            (row[0], row[1])
            for row in conn.execute(
                unmarked_sql,
                [*params, unmarked_limit, unmarked_offset],
            )
        )
    return _rows_in_order(conn, page)


def _scenes(conn, payload, plugin_dir=None):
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
    sort = str(payload.get("sort") or "date").strip().lower()
    direction = "ASC" if str(
        payload.get("direction") or "desc"
    ).strip().lower() == "asc" else "DESC"
    endpoint = filters.endpoint(payload)
    terms = search.terms(payload.get("q"))
    base_criteria = dict(payload.get("criteria") or {})
    base_criteria.pop("scene_state", None)
    base_payload = dict(
        payload,
        criteria=base_criteria,
        decision_states=list(criteria_filter.DECISION_STATES),
    )
    base_clauses, base_params = filters._where(base_payload)
    # The free-text search: every term must match one of the catalog's text
    # fields or an entity it carries (see `search.clause`).
    search.apply(base_clauses, base_params, terms)
    base_where = (
        " WHERE " + " AND ".join(base_clauses) if base_clauses else ""
    )
    # The full filter set is the base set plus the requested states; one
    # `_where` call serves both the base scan and the page queries.
    state_sql, state_args = criteria_filter.decision_clause(requested_states)
    clauses = list(base_clauses)
    params = list(base_params)
    if state_sql:
        clauses.append(state_sql)
        params.extend(state_args)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    matched_keys = (bool(terms) or sort == "random") and window is None
    hidden_count = None
    page_state_sql = ""
    page_state_args = []
    if matched_keys:
        reset_temp(
            conn,
            "sdl_matched",
            """
            CREATE TEMP TABLE IF NOT EXISTS sdl_matched (
                endpoint TEXT NOT NULL,
                box_scene_id TEXT NOT NULL,
                stash_key TEXT NOT NULL,
                PRIMARY KEY (endpoint, box_scene_id)
            ) WITHOUT ROWID
            """,
        )
        conn.execute(
            f"""
            INSERT INTO sdl_matched(endpoint, box_scene_id, stash_key)
            SELECT s.endpoint,
                   s.box_scene_id,
                   s.stash_key
            FROM scenes s
            {base_where}
            """,
            base_params,
        )
        if "hidden" not in requested_states:
            page_state_sql, page_state_args, count, hidden_count = (
                _state_counts(
                    conn,
                    "temp.sdl_matched m",
                    [],
                    requested_states,
                    key="m.stash_key",
                )
            )
        else:
            page_state_sql, page_state_args = criteria_filter.decision_clause(
                requested_states, key="m.stash_key"
            )
            state_where = _state_filter(page_state_sql, " WHERE")
            count_sql = (
                f"SELECT COUNT(*) FROM temp.sdl_matched m{state_where}"
            )
            count = int(
                conn.execute(count_sql, page_state_args).fetchone()[0] or 0
            )
    elif "hidden" not in requested_states:
        # One scan answers both numbers: the rows the state filter shows and
        # the ones it would show with hidden added back, so the state filter
        # is not paid for twice over the same joins. The tail subtracts the
        # shown count from the widened one; store the widened count.
        _, _, count, hidden_count = _state_counts(
            conn,
            f"scenes s\n{base_where}",
            base_params,
            requested_states,
        )
    else:
        count_sql = f"""
            SELECT COUNT(*)
            FROM scenes s
            {where}
        """
        count = int(
            conn.execute(count_sql, params).fetchone()[0] or 0
        )
    matched_page = matched_keys and sort != "random"
    if matched_page and count:
        threshold = count * _BROAD_MATCH_RATIO
        total_rows = int(
            conn.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM scenes LIMIT ?)",
                (threshold,),
            ).fetchone()[0] or 0
        )
        # A broad search is faster through the date index's short circuit
        # than by sorting every matched key.
        if threshold > total_rows:
            matched_page = False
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
    limit_arg = -1 if page_limit is None else page_limit

    ranked_table = _RANKED_SORT_TABLES.get(sort)
    direct_page = window is None and not matched_keys
    dense_page = (
        direct_page
        and (ranked_table is not None or sort == "marked")
        and _is_dense_match(conn, count, endpoint)
    )
    ranked_page = ranked_table is not None and dense_page
    marked_page = sort == "marked" and dense_page

    # The list's order. The key names a column (or the decision join); the
    # direction is applied to it alone. Unmarked rows and empty text values go
    # last either way. The default is the feed's newest-first date order.
    join = ""
    if sort == "marked":
        join = f"""
            LEFT JOIN ({_MARKED_AT_SQL}) dm
              ON dm.key = s.stash_key
        """
        order = f"""
            ORDER BY dm.marked_at IS NULL,
                     dm.marked_at {direction},
                     s.release_date DESC,
                     s.box_scene_id
        """
    elif sort == "duration":
        order = f"""
            ORDER BY s.duration {direction},
                     s.release_date DESC,
                     s.box_scene_id
        """
    elif sort in ("studio", "code", "title"):
        column = {
            "studio": "s.studio_name",
            "code": "s.code",
            "title": "s.title",
        }[sort]
        order = f"""
            ORDER BY ({column} IS NULL OR {column} = '') ASC,
                     {column} {direction},
                     s.release_date DESC,
                     s.box_scene_id
        """
    elif ranked_table is not None:
        order = f"""
            ORDER BY (
                SELECT COUNT(*)
                FROM {ranked_table} x
                WHERE x.endpoint = s.endpoint
                  AND x.box_scene_id = s.box_scene_id
            ) {direction},
            s.release_date DESC,
            s.box_scene_id
        """
    elif sort == "random":
        # Handled below: the shuffle is ranked in Python (see `shuffle`).
        order = " ORDER BY s.box_scene_id"
    elif sort == "date":
        order = f"""
            ORDER BY s.release_date {direction},
                     s.box_scene_id
        """
    else:
        order = " ORDER BY s.release_date DESC, s.box_scene_id"
    if count == 0 or offset >= count:
        rows = []
    elif sort == "random":
        if matched_keys:
            key_sql = f"""
                SELECT m.endpoint,
                       m.box_scene_id
                FROM temp.sdl_matched m
                {_state_filter(page_state_sql, " WHERE")}
            """
            key_args = page_state_args
        else:
            window_sql = ""
            key_args = list(params)
            if window is not None:
                window_sql = (
                    "ORDER BY s.release_date DESC, s.box_scene_id LIMIT ?"
                )
                key_args.append(max(0, int(window)))
            key_sql = f"""
                SELECT s.endpoint,
                       s.box_scene_id
                FROM scenes s
                {where}
                {window_sql}
            """
        rows = _shuffled_rows(
            conn,
            key_sql,
            key_args,
            page_limit,
            offset,
            payload.get("seed"),
            direction,
        )
    elif matched_page:
        state_and = _state_filter(page_state_sql, " AND")
        sql = _keyed_page_sql(
            "temp.sdl_matched", "m", state_and, order, join
        )
        page_args = page_state_args + [limit_arg, offset]
        rows = conn.execute(sql, page_args).fetchall()
    elif marked_page:
        rows = _marked_scene_rows(
            conn, clauses, params, page_limit, offset, direction
        )
    elif ranked_page:
        rows = _ranked_scene_rows(
            conn,
            ranked_table,
            endpoint,
            direction,
            clauses,
            params,
            page_limit,
            offset,
        )
    elif window is not None:
        # The window is the list's set, not a limit on the requested order:
        # take the newest N filtered keys first, then apply the caller's
        # order and slice inside them. Applying `newest_rows` after a
        # date-ascending or duration order walked the whole catalog and
        # served rows outside the stored newest window.
        cte = f"""
            WITH windowed AS (
                SELECT s.endpoint AS endpoint,
                       s.box_scene_id AS box_scene_id
                FROM scenes s
                {where}
                ORDER BY s.release_date DESC, s.box_scene_id
                LIMIT ?
            )
        """
        sql = f"""
            {cte}
            {projection._SELECT}
            JOIN windowed w
              ON w.endpoint = s.endpoint
             AND w.box_scene_id = s.box_scene_id
            {join}
            {order}
            LIMIT ? OFFSET ?
        """
        page_args = params + [window, limit_arg, offset]
        rows = conn.execute(sql, page_args).fetchall()
    else:
        sql = f"""
            {projection._SELECT}
            {join}
            {where}
            {order}
            LIMIT ? OFFSET ?
        """
        page_args = params + [limit_arg, offset]
        rows = conn.execute(sql, page_args).fetchall()

    # How many rows the state filter took out of this view. It is a count,
    # not a list: the UI says "N excluded" and offers the toggle.
    excluded_by_state = 0
    if hidden_count is not None:
        if window is not None:
            hidden_count = min(hidden_count, window)
        excluded_by_state = max(0, hidden_count - count)

    return {
        "count": count,
        "excluded_by_state": excluded_by_state,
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
    sql = f"""
        {projection._SELECT}
        WHERE s.endpoint = ? AND s.box_scene_id = ?
    """
    row = conn.execute(sql, (endpoint, scene_id)).fetchone()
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
    sql = f"""
        {projection._SELECT}
        WHERE s.endpoint = ? AND s.box_scene_id = ?
    """
    row = conn.execute(sql, (endpoint, scene_id)).fetchone()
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
    sql = """
        SELECT box_performer_id,
               name,
               image,
               gender,
               birth_date,
               country,
               aliases_json
        FROM box_performers
        WHERE endpoint = ? AND box_performer_id = ?
    """
    row = conn.execute(sql, (endpoint, performer_id)).fetchone()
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
    scene_clauses, scene_params = filters.scene_filter(payload)
    search_clauses = []
    search_params = []
    for term in search.terms(payload.get("q")):
        clause, values = search.performer_clause(term)
        search_clauses.append(clause)
        search_params.extend(values)
    scene_where = " WHERE " + " AND ".join(scene_clauses)
    search_where = (
        (" WHERE " + " AND ".join(search_clauses))
        if search_clauses
        else ""
    )
    limit = payload.get("limit", 2000)
    if not isinstance(limit, int):
        limit = 2000
    if limit <= 0:
        # A caller that wants the whole list (the paged performers read)
        # asks for 0; the wire default stays a bounded page.
        limit = None
    else:
        limit = min(limit, 5000)
    # The scene-level checks (ignored entities, the release window, the
    # decision state) belong to the scene, so a materialized CTE evaluates
    # them once per scene instead of once per performer link. The links are
    # then counted per performer, and the profile and cached image are joined
    # once per performer row. The scene_performers PK and the unique
    # bp/image_files rows make each link one row, so COUNT(*) is the scene
    # count.
    sql = f"""
        WITH filtered AS MATERIALIZED (
            SELECT s.box_scene_id,
                   s.release_date
            FROM scenes s
            {scene_where}
        ),
        counts AS (
            SELECT sp.box_performer_id AS performer_id,
                   COUNT(*) AS scene_count,
                   MAX(s.release_date) AS newest
            FROM filtered s
            JOIN scene_performers sp
              ON sp.endpoint = ?
             AND sp.box_scene_id = s.box_scene_id
            GROUP BY sp.box_performer_id
        )
        SELECT c.performer_id,
               COALESCE(bp.name, ''),
               COALESCE(bp.image, ''),
               COALESCE(bp.gender, ''),
               COALESCE(bp.birth_date, ''),
               COALESCE(bp.country, ''),
               COALESCE(f.rel_path, ''),
               c.scene_count,
               c.newest,
               COALESCE(bp.aliases_json, '[]')
        FROM counts c
        LEFT JOIN box_performers bp
          ON bp.endpoint = ?
         AND bp.box_performer_id = c.performer_id
        LEFT JOIN image_files f ON f.source_url = bp.image
        {search_where}
        ORDER BY c.scene_count DESC, bp.name COLLATE NOCASE ASC
    """
    params = scene_params + [endpoint, endpoint] + search_params
    if limit is not None:
        sql += "\n        LIMIT ?"
        params.append(limit)
    rows = conn.execute(sql, params).fetchall()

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
