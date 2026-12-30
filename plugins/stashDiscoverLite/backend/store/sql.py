"""Bounded SQL value lists for `IN` conditions.

SQLite's bound-parameter limit is per statement (32766 on current builds, 999
on builds before 3.32): a filter carrying thousands of ids built into
`?, ?, …` can exceed it. A short list keeps the plain placeholder form; a
longer one rides as one JSON parameter through `json_each` (JSON1 is already
part of the catalog's own queries).
"""

import json

# Lists longer than this bind as one JSON parameter instead of one per id
# (the same 400-parameter budget the catalog reads chunk by).
INLINE_LIMIT = 400


def escape_like(value):
    """Escape a literal SQL LIKE/ILIKE term's wildcard characters."""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def reset_temp(conn, name, ddl):
    """Create a temp table if needed and clear a prior read's rows."""
    conn.execute(ddl)
    conn.execute("DELETE FROM temp." + name)


def in_clause(column, values, negate=False):
    """`(sql, params)` for `column IN values` (`NOT IN` when `negate`).

    `column` is an expression the caller owns. An empty list binds no
    parameter and matches nothing (`0`), or everything when negated.
    """
    ids = values if isinstance(values, list) else list(values)
    if not ids:
        return ("1" if negate else "0"), []
    func = "NOT IN" if negate else "IN"
    if len(ids) <= INLINE_LIMIT:
        return "{} {} ({})".format(
            column, func, ",".join("?" for _ in ids)
        ), ids
    return "{} {} (SELECT value FROM json_each(?))".format(column, func), [
        json.dumps(ids)
    ]
