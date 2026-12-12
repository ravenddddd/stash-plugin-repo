"""Free-text search over the catalog's stored scene fields.

The native scene search matches a handful of columns with a `LIKE %term%`
each, and every space-separated term must match one of them (AND across
terms, OR across fields). This module builds the same shape for the stored
catalog, over the fields the catalog has: the card text, the director, the
studio, and the performers and tags with their aliases.

Files (path, fingerprint) and marker titles are native-only: a catalog row
has no file and no Stash marker.
"""


def terms(q):
    """The search terms: whitespace-separated, each one required."""
    return [term for term in str(q or "").split() if term]


def clause(term):
    """The field match for one term, against the `scenes` alias `s`.

    Returns `(sql, params)`. Aliases live in a JSON column; the studios and
    tags keep them inside `profile_json`, so the extract is guarded by
    `json_valid` (an empty profile is not valid JSON).
    """
    like = "%" + term + "%"
    sql = (
        "(s.title LIKE ? OR s.code LIKE ? OR s.details LIKE ?"
        " OR s.director LIKE ? OR s.studio_name LIKE ?"
        " OR EXISTS (SELECT 1 FROM box_studios bs"
        "  WHERE bs.endpoint = s.endpoint AND bs.box_studio_id = s.studio_id"
        "  AND (bs.name LIKE ? OR"
        "   (CASE WHEN json_valid(bs.profile_json)"
        "     THEN json_extract(bs.profile_json, '$.aliases')"
        "     ELSE '' END) LIKE ?))"
        " OR EXISTS (SELECT 1 FROM scene_performers sp"
        "  JOIN box_performers bp ON bp.endpoint = sp.endpoint"
        "   AND bp.box_performer_id = sp.box_performer_id"
        "  WHERE sp.endpoint = s.endpoint AND sp.box_scene_id = s.box_scene_id"
        "  AND (bp.name LIKE ? OR bp.aliases_json LIKE ?))"
        " OR EXISTS (SELECT 1 FROM scene_tags st"
        "  JOIN box_tags bt ON bt.endpoint = st.endpoint"
        "   AND bt.box_tag_id = st.box_tag_id"
        "  WHERE st.endpoint = s.endpoint AND st.box_scene_id = s.box_scene_id"
        "  AND (bt.name LIKE ? OR"
        "   (CASE WHEN json_valid(bt.profile_json)"
        "     THEN json_extract(bt.profile_json, '$.aliases')"
        "     ELSE '' END) LIKE ?)))"
    )
    # One bind per placeholder; a change to the SQL cannot drift out of sync.
    return sql, [like] * sql.count("?")


def apply(clauses, params, q):
    """Append one clause per term to a catalog read's WHERE parts."""
    for term in terms(q):
        sql, values = clause(term)
        clauses.append(sql)
        params.extend(values)
