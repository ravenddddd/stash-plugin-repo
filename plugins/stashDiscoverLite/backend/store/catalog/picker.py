"""The filter dialog's entity picker, answered from the catalog.

A scene row's entities are box ids; the picker offers the ids the rows carry,
grouped by the library record they resolve to.
"""

from .. import fields, search, search_windows
from ..sql import in_clause, reset_temp
from . import filters

# Sparse searches and small merged groups are worth driving from their own box
# list; past these points the generic query does less total work.
PREFILTER_FLOOR = 50
PREFILTER_RATIO = 5
MERGED_BOX_LIMIT = 50

ENTITY_KINDS = {
    "performers": {
        "link": "scene_performers x",
        "link_on": "x.endpoint = s.endpoint AND x.box_scene_id = s.box_scene_id",
        "endpoint": "x.endpoint",
        "profile": "box_performers",
        "join": "JOIN",
        "profile_id": "box_performer_id",
        "id": "x.box_performer_id",
        "aliases": "b.aliases_json",
    },
    "studios": {
        "link": "",
        "link_on": "",
        "endpoint": "s.endpoint",
        "profile": "box_studios",
        "join": "JOIN",
        "profile_id": "box_studio_id",
        "id": "s.studio_id",
        "aliases": None,
    },
    "tags": {
        "link": "scene_tags x",
        "link_on": "x.endpoint = s.endpoint AND x.box_scene_id = s.box_scene_id",
        "endpoint": "x.endpoint",
        "profile": "box_tags",
        "join": "LEFT JOIN",
        "profile_id": "box_tag_id",
        "id": "x.box_tag_id",
        "aliases": None,
    },
}


def _profile_join(spec, endpoint_expr, id_expr):
    return (
        f"{spec['join']} {spec['profile']} b"
        f" ON b.endpoint = {endpoint_expr}"
        f" AND b.{spec['profile_id']} = {id_expr}"
    )


def _link_filters(spec):
    """The link join predicate and non-empty id guard for one entity kind."""
    link_on = spec["link_on"]
    id_column = spec["id"]
    return ([link_on] if link_on else []) + [
        f"{id_column} IS NOT NULL AND {id_column} <> ''"
    ]


def _where_sql(clauses):
    return " WHERE " + " AND ".join(clauses) if clauses else ""


def _group_expr(id_column):
    return (
        f"CASE WHEN lm.local_id IS NULL THEN {id_column}"
        " ELSE 'local:' || lm.local_id END"
    )


def _load_local_map(conn, local_pairs):
    reset_temp(
        conn,
        "picker_local",
        """
        CREATE TEMP TABLE IF NOT EXISTS picker_local (
            box_id TEXT PRIMARY KEY,
            local_id TEXT NOT NULL
        ) WITHOUT ROWID
        """,
    )
    conn.executemany(
        "INSERT OR REPLACE INTO temp.picker_local (box_id, local_id)"
        " VALUES (?, ?)",
        local_pairs,
    )


def _search_clauses(payload, local_ids, id_expr, aliases):
    """The name/alias search clauses, with the local-id OR arm."""
    local_clause, local_args = (
        in_clause(id_expr, local_ids) if local_ids else ("", [])
    )
    clauses = []
    params = []
    for term in search.terms(payload.get("q")):
        like = "%" + term + "%"
        parts = ["b.name LIKE ?"]
        args = [like]
        if aliases:
            parts.append(aliases + " LIKE ?")
            args.append(like)
        if local_clause:
            parts.append(local_clause)
            args.extend(local_args)
        clauses.append("(" + " OR ".join(parts) + ")")
        params.extend(args)
    return clauses, params


def _pick_rows(rows, local_by_box=None):
    out = []
    for row in rows:
        row_id = row[0]
        if local_by_box:
            local = local_by_box.get(str(row_id))
            if local:
                row_id = "local:" + local
        out.append({"id": row_id, "name": row[1], "count": int(row[2])})
    return out


def _ascii_lower(value):
    """SQLite NOCASE folds ASCII letters only."""
    return "".join(
        char.lower() if "A" <= char <= "Z" else char for char in value
    )


def _per_box_rows(
    conn,
    spec,
    endpoint,
    filtered_cte,
    scene_params,
    search_sql,
    search_params,
    limit=None,
):
    """Per-box counts and profile names; SQL orders and limits when asked."""
    link = spec["link"]
    id_column = spec["id"]
    link_from = f" CROSS JOIN {link}" if link else ""
    where = _where_sql(_link_filters(spec))
    search_where = _where_sql(search_sql)
    tail = ""
    args = [*scene_params]
    if endpoint:
        per_id = f"""
            SELECT {id_column} AS box_id,
                   COUNT(*) AS scene_count
            FROM filtered s{link_from}
            {where}
            GROUP BY {id_column}
        """
        select = f"""
            SELECT t.box_id,
                   COALESCE(b.name, '') AS name,
                   t.scene_count,
                   ? AS box_endpoint
            FROM per_id t
            {_profile_join(spec, "?", "t.box_id")}
            {search_where}
        """
        args.extend([endpoint, endpoint, *search_params])
    else:
        per_id = f"""
            SELECT {spec["endpoint"]} AS box_endpoint,
                   {id_column} AS box_id,
                   COUNT(*) AS scene_count
            FROM filtered s{link_from}
            {where}
            GROUP BY box_endpoint, box_id
        """
        select = f"""
            SELECT t.box_id,
                   COALESCE(b.name, '') AS name,
                   t.scene_count,
                   t.box_endpoint
            FROM per_id t
            {_profile_join(spec, "t.box_endpoint", "t.box_id")}
            {search_where}
        """
        args.extend(search_params)
    if limit is not None:
        tail = """
            ORDER BY scene_count DESC,
                     name COLLATE NOCASE ASC
            LIMIT ?
        """
        args.append(limit)
    sql = f"""
        {filtered_cte},
        per_id AS ({per_id})
        {select}
        {tail}
    """
    return conn.execute(sql, args).fetchall()


def _merged_union_counts(
    conn, spec, merged_pairs, scene_clauses, scene_params
):
    """Distinct scene counts per local group for the present merged boxes."""
    reset_temp(
        conn,
        "picker_merged",
        """
        CREATE TEMP TABLE IF NOT EXISTS picker_merged (
            endpoint TEXT NOT NULL,
            box_id TEXT NOT NULL,
            local_id TEXT NOT NULL,
            PRIMARY KEY (endpoint, box_id)
        ) WITHOUT ROWID
        """,
    )
    conn.executemany(
        "INSERT OR REPLACE INTO temp.picker_merged"
        "(endpoint, box_id, local_id) VALUES (?, ?, ?)",
        merged_pairs,
    )
    link = spec["link"]
    id_column = spec["id"]
    extra = f" AND {' AND '.join(scene_clauses)}" if scene_clauses else ""
    if link:
        from_sql = (
            f"temp.picker_merged m CROSS JOIN {link} CROSS JOIN scenes s"
        )
        link_clause = f"x.endpoint = m.endpoint AND {id_column} = m.box_id"
    else:
        from_sql = "temp.picker_merged m CROSS JOIN scenes s"
        link_clause = f"s.endpoint = m.endpoint AND {id_column} = m.box_id"
    where = " AND ".join([link_clause, *_link_filters(spec)])
    sql = f"""
        SELECT m.local_id,
               COUNT(DISTINCT s.box_scene_id)
        FROM {from_sql}
        WHERE {where}{extra}
        GROUP BY m.local_id
    """
    return {
        row[0]: int(row[1] or 0)
        for row in conn.execute(sql, scene_params)
    }


def _group_fast_rows(rows, local_by_box, merged_counts, limit):
    """Group per-box rows by local record, then order and slice the page."""
    groups = {}
    group_locals = {}
    for box_id, name, scene_count, _box_endpoint in rows:
        box_key = str(box_id)
        local = local_by_box.get(box_key)
        group_id = "local:" + local if local else box_key
        current = groups.get(group_id)
        if current is None:
            groups[group_id] = {
                "id": group_id,
                "name": name,
                "count": int(scene_count),
            }
            group_locals[group_id] = local
        else:
            if name < current["name"]:
                current["name"] = name
            current["count"] += int(scene_count)
    for group_id, local in group_locals.items():
        if local and local in merged_counts:
            groups[group_id]["count"] = merged_counts[local]
    ordered = sorted(
        groups.values(),
        key=lambda item: (-item["count"], _ascii_lower(item["name"])),
    )
    return ordered[:limit]


def _matched_entity_rows(
    conn,
    spec,
    grouped,
    merged,
    local_by_box,
    scene_clauses,
    scene_params,
    limit,
):
    """One picker page driven by the temp `picker_match` boxes."""
    link = spec["link"]
    id_column = spec["id"]
    if link:
        from_sql = (
            f"temp.picker_match m CROSS JOIN {link} CROSS JOIN scenes s"
        )
        join_clause = (
            f"x.endpoint = m.endpoint AND {id_column} = m.box_id"
        )
    else:
        from_sql = "temp.picker_match m CROSS JOIN scenes s"
        join_clause = f"s.endpoint = m.endpoint AND {id_column} = m.box_id"
    clauses = [join_clause, *_link_filters(spec), *scene_clauses]
    where = _where_sql(clauses)
    renames = None
    if grouped and merged:
        from_sql += (
            f" LEFT JOIN temp.picker_local lm ON lm.box_id = {id_column}"
        )
        group_expr = _group_expr(id_column)
        select = (
            f"{group_expr} AS id,"
            " MIN(m.name) AS name,"
            " COUNT(DISTINCT s.box_scene_id) AS scene_count"
        )
        group_by = group_expr
    elif grouped:
        select = (
            f"{id_column} AS id,"
            " MIN(m.name) AS name,"
            " COUNT(DISTINCT s.box_scene_id) AS scene_count"
        )
        group_by = id_column
        renames = local_by_box
    else:
        select = (
            f"{id_column} AS id,"
            " m.name AS name,"
            " COUNT(*) AS scene_count"
        )
        group_by = f"{id_column}, m.name"
    sql = f"""
        SELECT {select}
        FROM {from_sql}
        {where}
        GROUP BY {group_by}
        ORDER BY scene_count DESC,
                 name COLLATE NOCASE ASC
        LIMIT ?
    """
    rows = conn.execute(sql, [*scene_params, limit]).fetchall()
    return _pick_rows(rows, renames)


def entities(conn, payload, _plugin_dir=None, local_map=None):
    """The stored performers, studios or tags a filter picker offers.

    Stash's own picker queries its library. This one answers from the catalog,
    because a scene row's link is a box id: the ids the filter compares must
    be the ids the row carries, and a local performer id would match nothing.

    Ordered by how many stored scenes carry the entity, which is what makes
    the top of an unfiltered list useful; a search narrows by name and aliases
    first. `count` is the whole endpoint's stored scenes, not the filtered
    list's — the picker is a chooser, not a result count.
    """
    kind = str(payload.get("kind") or "performers").strip().lower()
    spec = ENTITY_KINDS.get(kind)
    if spec is None:
        raise ValueError("catalog.entities got an unknown kind: " + kind)
    link = spec["link"]
    id_column = spec["id"]
    aliases = spec["aliases"]
    profile_join = _profile_join(spec, spec["endpoint"], id_column)

    # An absent endpoint is "every source", not an error: the films views hold
    # no source until the reader picks one.
    endpoint = fields.text(payload, "endpoint", required=False).strip().lower()
    limit = payload.get("limit", 200)
    if not isinstance(limit, int) or limit <= 0:
        limit = 200
    limit = min(limit, 1000)
    # The box ids whose *library* name matches the search term, resolved by
    # the caller's library read. The picker shows the local name, so the
    # search has to find it too; the ids join the source-name test below.
    local_ids = [
        str(item).strip().lower()
        for item in (payload.get("local_ids") or [])
        if str(item).strip()
    ]
    # A merged local record (one library tag linked to two box tags, say) is
    # one row of the picker, not one per link: `local_map` says which box ids
    # belong together, the group's id becomes `local:<id>`, and the caller
    # turns that back into the box ids the criterion has to match.
    local_pairs = [
        (str(box).strip().lower(), str(local).strip())
        for box, local in (local_map or {}).items()
        if str(box).strip() and str(local).strip()
    ]
    local_by_box = dict(local_pairs)
    counts = {}
    for local_id in local_by_box.values():
        counts[local_id] = counts.get(local_id, 0) + 1
    merged_locals = {
        local_id for local_id, count in counts.items() if count > 1
    }
    merged_boxes = {
        box_id
        for box_id, local_id in local_by_box.items()
        if local_id in merged_locals
    }
    grouped = bool(local_pairs)
    merged = bool(merged_boxes)
    fast_grouped = grouped and not merged
    fast_merged = (
        grouped and merged and len(merged_boxes) <= MERGED_BOX_LIMIT
    )
    q_terms = search.terms(payload.get("q"))

    # The scene filters the list is showing, so the picker offers the
    # entities of *these* rows — Stash's own picker queries the filtered list
    # the same way. Without this the section lists the whole catalog.
    scene_clauses, scene_params = filters._where(payload)

    # The list's own window. A feed is not the whole catalog: "latest" lists
    # the stored pages of the newest window and "trend" the ranking's rows, so
    # a picker over a feed offers the entities of those rows — a performer
    # cached by some filmography elsewhere is not on this page.
    stream = str(payload.get("stream") or "").strip().lower()
    if stream == "trend":
        scene_clauses.append(
            """
            EXISTS (
                SELECT 1
                FROM trend t
                WHERE t.endpoint = s.endpoint
                  AND t.scene_id = s.box_scene_id
            )
            """
        )
    elif stream in ("latest", "newest"):
        row = conn.execute(
            "SELECT pages FROM stream_state WHERE endpoint = ? AND stream = ?",
            (endpoint, "latest"),
        ).fetchone()
        pages = int(row[0]) if row and row[0] else 0
        if pages:
            scene_clauses.append(
                """
                s.box_scene_id IN (
                    SELECT x.box_scene_id
                    FROM scenes x
                    WHERE x.endpoint = s.endpoint
                    ORDER BY x.release_date DESC, x.box_scene_id
                    LIMIT ?
                )
                """
            )
            scene_params.append(pages * 100)

    # A search's window is the list a picker belongs to. The term matched a
    # window of at most 100 rows through the code or title criterion; the
    # sections offer the entities of *those* rows, not the whole catalog —
    # the same rule a feed's window follows above.
    search_term = search_windows.normalize_term(payload.get("search_term"))
    if search_term:
        scene_clauses.append(
            """
            s.box_scene_id IN (
                SELECT r.box_scene_id
                FROM search_window_rows r
                WHERE r.endpoint = s.endpoint
                  AND r.term = ?
            )
            """
        )
        scene_params.append(
            search_windows.window_key(payload.get("search_by"), search_term)
        )

    if q_terms:
        match_clauses, match_params = _search_clauses(
            payload, local_ids, "b." + spec["profile_id"], aliases
        )
        match_where = _where_sql(match_clauses)
        matched_count = int(
            conn.execute(
                f"SELECT COUNT(*) FROM {spec['profile']} b {match_where}",
                match_params,
            ).fetchone()[0] or 0
        )
        if matched_count == 0:
            return []
        sparse = matched_count <= PREFILTER_FLOOR
        if not sparse:
            threshold = matched_count * PREFILTER_RATIO
            total = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM (
                        SELECT 1
                        FROM {spec["profile"]}
                        LIMIT ?
                    )
                    """,
                    (threshold,),
                ).fetchone()[0] or 0
            )
            sparse = total >= threshold
        if sparse:
            reset_temp(
                conn,
                "picker_match",
                """
                CREATE TEMP TABLE IF NOT EXISTS picker_match (
                    endpoint TEXT NOT NULL,
                    box_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    PRIMARY KEY (endpoint, box_id)
                ) WITHOUT ROWID
                """,
            )
            conn.execute(
                f"""
                INSERT INTO picker_match(endpoint, box_id, name)
                SELECT b.endpoint,
                       b.{spec["profile_id"]},
                       COALESCE(b.name, '')
                FROM {spec["profile"]} b
                {match_where}
                """,
                match_params,
            )
            if grouped and merged:
                _load_local_map(conn, local_pairs)
            return _matched_entity_rows(
                conn,
                spec,
                grouped,
                merged,
                local_by_box,
                scene_clauses,
                scene_params,
                limit,
            )

    scene_where = " WHERE " + " AND ".join(scene_clauses)
    filtered_cte = f"""
        WITH filtered AS MATERIALIZED (
            SELECT s.endpoint,
                   s.box_scene_id,
                   s.studio_id
            FROM scenes s
            {scene_where}
        )
    """

    link_filters = _link_filters(spec)
    if fast_grouped or fast_merged:
        search_sql, search_params = _search_clauses(
            payload, local_ids, "t.box_id", aliases
        )
        if fast_grouped:
            # No merged local record: aggregate per box id first, then join
            # the profile once per row. The local id is a one-to-one rename.
            rows = _per_box_rows(
                conn,
                spec,
                endpoint,
                filtered_cte,
                scene_params,
                search_sql,
                search_params,
                limit,
            )
            return _pick_rows(rows, local_by_box)
        rows = _per_box_rows(
            conn,
            spec,
            endpoint,
            filtered_cte,
            scene_params,
            search_sql,
            search_params,
        )
        merged_pairs = []
        for box_id, _name, _scene_count, box_endpoint in rows:
            box_key = str(box_id)
            if box_key in merged_boxes:
                merged_pairs.append(
                    (box_endpoint, box_key, local_by_box[box_key])
                )
        merged_counts = (
            _merged_union_counts(
                conn, spec, merged_pairs, scene_clauses, scene_params
            )
            if merged_pairs
            else {}
        )
        return _group_fast_rows(
            rows, local_by_box, merged_counts, limit
        )

    if grouped:
        _load_local_map(conn, local_pairs)
    clauses = list(link_filters)
    search_sql, search_params = _search_clauses(
        payload, local_ids, id_column, aliases
    )
    clauses.extend(search_sql)
    where = _where_sql(clauses)
    from_sql = (
        f"filtered s CROSS JOIN {link} {profile_join}"
        if link
        else f"filtered s {profile_join}"
    )
    if grouped:
        from_sql += " LEFT JOIN temp.picker_local lm ON lm.box_id = " + id_column
        group_key = _group_expr(id_column)
        sql = f"""
            {filtered_cte}
            SELECT {group_key} AS id,
                   MIN(COALESCE(b.name, '')) AS name,
                   COUNT(DISTINCT s.box_scene_id) AS scene_count
            FROM {from_sql}
            {where}
            GROUP BY {group_key}
            ORDER BY scene_count DESC,
                     name COLLATE NOCASE ASC
            LIMIT ?
        """
    else:
        sql = f"""
            {filtered_cte}
            SELECT {id_column},
                   COALESCE(b.name, ''),
                   COUNT(*) AS scene_count
            FROM {from_sql}
            {where}
            GROUP BY {id_column}, b.name
            ORDER BY scene_count DESC,
                     b.name COLLATE NOCASE ASC
            LIMIT ?
        """
    rows = conn.execute(
        sql, [*scene_params, *search_params, limit]
    ).fetchall()
    return _pick_rows(rows)
