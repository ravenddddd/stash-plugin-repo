"""The ranking: what a source says is hot, and in what order.

One row per (endpoint, scene id) with its absolute rank. The card fields live
in `scenes`; this table only carries the order, so a view joins the two. A
refresh of page one replaces the previous ordering, because a rank is an
observation of one moment, not a property of the row.
"""

import datetime

from . import criteria as criteria_filter
from . import db, search, shuffle


def _scene_exists(condition=""):
    """The scene row a rank refers to, with an extra condition on `s`."""
    return (
        "EXISTS (SELECT 1 FROM scenes s"
        " WHERE s.endpoint = t.endpoint AND s.box_scene_id = t.scene_id"
        + condition
        + ")"
    )


def replace(conn, endpoint, rows, now=None):
    """Store one page of a ranking; `rows` are `(scene_id, rank)` pairs."""
    now = db.now_ms() if now is None else now
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO trend(endpoint, scene_id, rank, fetched_at)"
        " VALUES(?, ?, ?, ?)"
        " ON CONFLICT(endpoint, scene_id) DO UPDATE SET"
        " rank=excluded.rank, fetched_at=excluded.fetched_at",
        [(endpoint, scene_id, rank, now) for scene_id, rank in rows],
    )
    conn.commit()
    return len(rows)


def clear(conn, endpoint):
    conn.execute("DELETE FROM trend WHERE endpoint=?", (endpoint,))
    conn.commit()


_SCOPE_COLUMNS = {
    "performer": ("scene_performers", "box_performer_id"),
    "studio": ("scenes", "studio_id"),
    "tag": ("scene_tags", "box_tag_id"),
}


def _scope_clause(scope):
    """The WHERE continuation that leaves one entity's rows.

    An entity page's ranking tab is the same stored ranking, narrowed to the
    entity's credits: a performer's pair rows, a studio's scenes, a tag's tag
    rows. `scope` is the read's `owned_entity` (`{"kind": ..., "box_ids": [...]}`);
    anything else adds nothing.
    """
    if not isinstance(scope, dict):
        return "", []
    spec = _SCOPE_COLUMNS.get(str(scope.get("kind") or "").strip().lower())
    ids = [
        str(item)
        for item in scope.get("box_ids") or []
        if str(item).strip()
    ]
    if not spec or not ids:
        return "", []
    table, column = spec
    marks = ",".join("?" for _ in ids)
    return (
        f"""
        AND EXISTS (
            SELECT 1
            FROM {table} x
            WHERE x.endpoint = t.endpoint
              AND x.box_scene_id = t.scene_id
              AND x.{column} IN ({marks})
        )
        """,
        list(ids),
    )


def _filter_clause(missing_only=False, q=None, criteria=None):
    """The WHERE continuation `page` and `filtered_count` share.

    `missing_only` leaves out the rows the library owns, by the same
    ownership key the catalog read uses (`owned_keys.key`, the lowercased
    `<endpoint>:<scene id>`). Everything else is the list's criteria: the
    release window and the scene state (the entries `store/catalog/filters._where` reads
    too), then the dialog's own row criteria through
    `criteria_filter.clauses`. The ranking's states use the same keys from
    the `decisions` table; a row with no date is not a release.

    Returns `(sql, params)` — the params are the clause's own, in order.
    """
    payload = {"criteria": criteria if isinstance(criteria, dict) else {}}
    decision_states = criteria_filter.decision_states(payload)
    release_states = criteria_filter.release_states(payload)
    clause = ""
    # A rank is only an order: a row whose scene is missing (the upsert
    # rejected it, or the row was removed later) has no card to render, so it
    # is not part of the list or its count. Release, search and criteria
    # clauses each check the scene row themselves; the guard is added below
    # only when none of them ran.
    scene_checked = False
    if missing_only:
        clause += (
            " AND NOT EXISTS (SELECT 1 FROM owned_keys o"
            " WHERE o.key = lower(t.endpoint || ':' || t.scene_id))"
        )
    # The reader's ignores, before LIMIT/OFFSET like the decision filter: a
    # ranking is a slice of what is left, and its order does not move.
    clause += """
        AND NOT EXISTS (
            SELECT 1 FROM scene_performers sp
            JOIN entity_states i
              ON i.endpoint = sp.endpoint
             AND i.kind = 'performer'
             AND i.box_id = sp.box_performer_id
            WHERE sp.endpoint = t.endpoint
              AND sp.box_scene_id = t.scene_id
              AND i.state = 'ignored'
        )
        AND NOT EXISTS (
            SELECT 1 FROM scenes s
            JOIN entity_states i
              ON i.endpoint = s.endpoint
             AND i.kind = 'studio'
             AND i.box_id = s.studio_id
            WHERE s.endpoint = t.endpoint
              AND s.box_scene_id = t.scene_id
              AND i.state = 'ignored'
        )
        AND NOT EXISTS (
            SELECT 1 FROM scene_tags st
            JOIN entity_states i
              ON i.endpoint = st.endpoint
             AND i.kind = 'tag'
             AND i.box_id = st.box_tag_id
            WHERE st.endpoint = t.endpoint
              AND st.box_scene_id = t.scene_id
              AND i.state = 'ignored'
        )
    """
    params = []
    decision_sql, decision_args = criteria_filter.decision_clause(
        decision_states, key="lower(t.endpoint || ':' || t.scene_id)"
    )
    if decision_sql:
        clause += " AND " + decision_sql
        params.extend(decision_args)
    if release_states and set(release_states) != {"released", "upcoming"}:
        marks = ",".join("?" for _ in release_states)
        clause += " AND " + _scene_exists(
            f"""
            AND CASE
                WHEN s.release_date IS NULL
                  OR s.release_date = ''
                  OR s.release_date > ?
                THEN 'upcoming'
                ELSE 'released'
            END IN ({marks})
            """
        )
        params.append(datetime.date.today().isoformat())
        params.extend(release_states)
        scene_checked = True
    # The free-text search runs over the ranking's own scenes, with the same
    # fields the catalog read uses.
    for term in search.terms(q):
        field_sql, values = search.clause(term)
        clause += " AND " + _scene_exists(" AND " + field_sql)
        params.extend(values)
        scene_checked = True
    # The filter dialog's criteria, against the ranking's own rows: the same
    # expressions the catalog read uses, correlated to this rank's scene.
    if criteria:
        parts, values = criteria_filter.clauses(criteria)
        if parts:
            clause += " AND " + _scene_exists(
                " AND " + " AND ".join(parts)
            )
            params.extend(values)
            scene_checked = True
    if not scene_checked:
        clause += " AND " + _scene_exists()
    return clause, params


def _order(sort, direction):
    """The JOIN and ORDER BY a ranking read uses for `sort` and `direction`.

    The ranking's own order is `hot` with `desc` — hottest first, which is
    `rank` ascending. Every other key orders the same rows by the catalog
    column of that name, which needs the `scenes` join. Empty text and date
    values stay last; decision time is the same join the catalog read uses.
    """
    key = str(sort or "hot").strip().lower()
    ascending = str(direction or "desc").strip().lower() == "asc"
    if key == "hot":
        return "", " ORDER BY t.rank" if not ascending else " ORDER BY t.rank DESC"
    turn = "ASC" if ascending else "DESC"
    if key == "marked":
        join = """
            LEFT JOIN (
                SELECT key, MAX(created_at) AS marked_at
                FROM decisions
                GROUP BY key
            ) dm
              ON dm.key = lower(t.endpoint || ':' || t.scene_id)
        """
        return join, (
            " ORDER BY dm.marked_at IS NULL, dm.marked_at "
            + turn
            + ", t.rank"
        )
    if key in ("duration", "studio", "code", "title", "date"):
        join = (
            " JOIN scenes s ON s.endpoint = t.endpoint"
            " AND s.box_scene_id = t.scene_id"
        )
        if key == "duration":
            return join, " ORDER BY s.duration " + turn + ", t.rank"
        column = {
            "studio": "s.studio_name",
            "code": "s.code",
            "title": "s.title",
            "date": "s.release_date",
        }[key]
        return join, (
            " ORDER BY ({0} IS NULL OR {0} = '') ASC, {0} {1},"
            " t.rank".format(column, turn)
        )
    if key in ("tag_count", "performer_count"):
        table = "scene_tags" if key == "tag_count" else "scene_performers"
        return "", f"""
            ORDER BY (
                SELECT COUNT(*) FROM {table} x
                WHERE x.endpoint = t.endpoint
                  AND x.box_scene_id = t.scene_id
            ) {turn}, t.rank
        """
    return "", " ORDER BY t.rank"


def page(conn, endpoint, limit, offset, missing_only=False, sort=None,
         direction=None, seed=None, q=None, criteria=None, scope=None):
    """`(scene_id, rank)` in the requested order, under the shared filters.

    Both clauses run before LIMIT/OFFSET, so the page is a slice of the
    filtered ranking and its order is stable across page turns. `scope` keeps
    one entity's rows (an entity page's ranking tab).
    """
    clause, params = _filter_clause(missing_only, q, criteria)
    scoped, scoped_params = _scope_clause(scope)
    clause += scoped
    params += scoped_params
    if str(sort or "").strip().lower() == "random":
        # Ranked here: SQLite has no seedable hash (see `shuffle`).
        pairs = [
            (row[0], int(row[1]))
            for row in conn.execute(
                f"""
                SELECT t.scene_id, t.rank
                FROM trend t
                WHERE t.endpoint = ?
                {clause}
                """,
                [endpoint, *params],
            )
        ]
        descending = str(direction or "desc").strip().lower() == "desc"
        pairs.sort(
            key=lambda pair: shuffle.rank(endpoint, pair[0], seed),
            reverse=descending,
        )
        return pairs[offset:offset + limit]
    join, order = _order(sort, direction)
    return [
        (row[0], int(row[1]))
        for row in conn.execute(
            f"""
            SELECT t.scene_id, t.rank
            FROM trend t
            {join}
            WHERE t.endpoint = ?
            {clause}
            {order}
            LIMIT ? OFFSET ?
            """,
            [endpoint, *params, limit, offset],
        )
    ]


def filtered_count(conn, endpoint, missing_only=False, q=None,
                   criteria=None, scope=None):
    """How many stored ranking rows the same filters and scope leave.

    The page's `count` is its own length; this is the list's size, which the
    pager needs — "wanted" on a 200-row ranking may hold four rows, and the
    index must say four, not two hundred. `scope` is the entity page's entity.
    """
    clause, params = _filter_clause(missing_only, q, criteria)
    scoped, scoped_params = _scope_clause(scope)
    clause += scoped
    params += scoped_params
    return int(
        conn.execute(
            f"""
            SELECT COUNT(*)
            FROM trend t
            WHERE t.endpoint = ?
            {clause}
            """,
            [endpoint, *params],
        ).fetchone()[0]
    )


def count(conn, endpoint):
    """The ranking's size: its rows that have a scene row to render."""
    return int(
        conn.execute(
            f"""
            SELECT COUNT(*)
            FROM trend t
            WHERE t.endpoint = ?
              AND {_scene_exists()}
            """,
            (endpoint,),
        ).fetchone()[0]
    )


def performers(conn, endpoint, limit, genders=(), q=None, missing_only=False,
               criteria=None):
    """The performers in the ranking, by how much of it they carry.

    A performer's place is the number of trending scenes they appear in; the
    best rank among those scenes breaks ties. Appearing in several of the
    hottest scenes is a stronger signal than appearing once at the top, which
    is what the old first-seen order got wrong.

    The scene conditions are the ranking read's own (`missing_only`, the
    decision and release filters, and the criteria), so "which scenes are
    trending" and "which performers are in them" always answer with the same
    rows. The
    ranking's ignored performers, studios and tags are excluded by the same
    clause the scene list uses.
    """
    allowed = None
    if genders:
        allowed = {str(gender).strip().upper() for gender in genders if gender}
    # The name search is answered here, not by filtering the whole list in the
    # browser: the name and the source aliases, one LIKE per term. The scene
    # clause gets no query — its q searches scene fields, not performer names.
    scene_clause, params = _filter_clause(missing_only, None, criteria)
    performer_clause = ""
    for term in search.terms(q):
        clause, values = search.performer_clause(term)
        performer_clause += " AND " + clause
        params.extend(values)
    sql = f"""
        SELECT sp.box_performer_id,
               COALESCE(bp.name, ''),
               COALESCE(bp.image, ''),
               COALESCE(bp.gender, ''),
               COALESCE(bp.birth_date, ''),
               COALESCE(bp.country, ''),
               COALESCE(f.rel_path, ''),
               t.rank,
               COALESCE(s.release_date, '')
        FROM trend t
        JOIN scene_performers sp
          ON sp.box_scene_id = t.scene_id AND sp.endpoint = t.endpoint
        LEFT JOIN scenes s
          ON s.endpoint = t.endpoint AND s.box_scene_id = t.scene_id
        LEFT JOIN box_performers bp
          ON bp.endpoint = sp.endpoint
         AND bp.box_performer_id = sp.box_performer_id
        LEFT JOIN image_files f ON f.source_url = bp.image
        WHERE t.endpoint = ?
        {scene_clause}
        {performer_clause}
        ORDER BY t.rank, sp.box_performer_id
    """
    rows = conn.execute(sql, [endpoint, *params]).fetchall()

    order = []
    found = {}
    for (
        performer_id,
        name,
        image,
        gender,
        birth_date,
        country,
        image_local,
        rank,
        release_date,
    ) in rows:
        if allowed is not None and (gender or "").upper() not in allowed:
            continue
        entry = found.get(performer_id)
        if entry is None:
            entry = {
                "id": performer_id,
                "name": name,
                "image": image,
                "image_local": image_local,
                "gender": gender,
                "birth_date": birth_date,
                "country": country,
                "scene_count": 0,
                "best_rank": rank,
                "newest": release_date or "",
            }
            found[performer_id] = entry
            order.append(performer_id)
        entry["scene_count"] += 1
        if rank < entry["best_rank"]:
            entry["best_rank"] = rank
        if release_date and release_date > entry["newest"]:
            entry["newest"] = release_date

    ranked = [found[performer_id] for performer_id in order]
    ranked.sort(
        key=lambda item: (
            -item["scene_count"],
            item["best_rank"],
            item["name"],
        )
    )
    return ranked[:limit]
