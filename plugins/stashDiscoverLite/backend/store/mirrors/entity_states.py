"""The mirror of the subscribed/ignored state, as the list reads need it.

The state itself is a custom field on the library's performers, studios and
tags (`plugin.stashDiscoverLite.state`), read from Stash's database by
`ops/entities.py` and copied here. A list read filters against this table, so
it never has to join Stash's database, parse its custom-field rows or map
`stash_ids` itself — the same reason `owned_keys` exists.
"""

from .. import db


def replace(conn, rows):
    """Make the mirror match `rows` (`(endpoint, kind, box_id, state, name, local_id)`).

    The write is a diff: the mirror is rebuilt on every read that needs it,
    and rewriting a table that has not moved would journal for nothing.
    Returns whether anything changed.
    """
    current = {
        (endpoint, kind, box_id): (state, name, local_id)
        for endpoint, kind, box_id, state, name, local_id in conn.execute(
            """
            SELECT endpoint,
                   kind,
                   box_id,
                   state,
                   name,
                   local_id
            FROM entity_states
            """
        )
    }
    wanted = {}
    for endpoint, kind, box_id, state, name, local_id in rows:
        key = (endpoint, kind, box_id)
        if key in wanted:
            continue
        wanted[key] = (state, name, local_id)
    removed = [key for key in current if key not in wanted]
    changed = [
        (key, value)
        for key, value in wanted.items()
        if current.get(key) != value
    ]
    if removed or changed:
        now = db.now_ms()
        with conn:
            if removed:
                conn.executemany(
                    "DELETE FROM entity_states"
                    " WHERE endpoint=? AND kind=? AND box_id=?",
                    removed,
                )
            for (endpoint, kind, box_id), (state, name, local_id) in changed:
                conn.execute(
                    "INSERT INTO entity_states"
                    "(endpoint, kind, box_id, state, name, local_id, updated_at)"
                    " VALUES(?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(endpoint, kind, box_id) DO UPDATE SET"
                    " state=excluded.state, name=excluded.name,"
                    " local_id=excluded.local_id,"
                    " updated_at=excluded.updated_at",
                    (endpoint, kind, box_id, state, name, local_id, now),
                )
    return bool(removed or changed)


def listing(conn, kind=None):
    """Every mirrored entity by kind and name, optionally one kind."""
    if kind:
        rows = conn.execute(
            """
            SELECT endpoint,
                   kind,
                   box_id,
                   state,
                   name,
                   local_id
            FROM entity_states
            WHERE kind = ?
            ORDER BY name, box_id
            """,
            (kind,),
        )
    else:
        rows = conn.execute(
            """
            SELECT endpoint,
                   kind,
                   box_id,
                   state,
                   name,
                   local_id
            FROM entity_states
            ORDER BY kind, name, box_id
            """
        )
    return [
        {"endpoint": endpoint, "kind": kind, "box_id": box_id,
         "state": state, "name": name, "local_id": local_id}
        for endpoint, kind, box_id, state, name, local_id in rows
    ]
