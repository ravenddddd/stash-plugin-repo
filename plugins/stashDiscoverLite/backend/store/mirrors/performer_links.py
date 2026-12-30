"""The library's performer links, mirrored for the performers lists.

A source performer is "in the library" when a local performer record carries
its stash-box id; the favourite flag lives on that record too. The lists ask
that question for every row, so it is copied out of Stash's database into this
table by `ops/links.py`, the same arrangement as `entity_states` and
`owned_keys`.
"""

from .. import db


def replace(conn, rows):
    """Make the mirror match `rows` (`(endpoint, box_id, local_id, favorite)`).

    A diff, like `entity_states.replace`: the reads rebuild this often and a
    table that has not moved should not journal.
    """
    current = {
        (endpoint, box_id): (local_id, favorite)
        for endpoint, box_id, local_id, favorite in conn.execute(
            """
            SELECT endpoint,
                   box_performer_id,
                   local_id,
                   favorite
            FROM performer_links
            """
        )
    }
    wanted = {}
    for endpoint, box_id, local_id, favorite in rows:
        wanted.setdefault((endpoint, box_id), (local_id, favorite))
    if current == wanted:
        return False
    now = db.now_ms()
    removed = [key for key in current if key not in wanted]
    changed = [key for key, value in wanted.items() if current.get(key) != value]
    with conn:
        for endpoint, box_id in removed:
            conn.execute(
                "DELETE FROM performer_links"
                " WHERE endpoint=? AND box_performer_id=?",
                (endpoint, box_id),
            )
        for endpoint, box_id in changed:
            local_id, favorite = wanted[(endpoint, box_id)]
            conn.execute(
                "INSERT INTO performer_links"
                "(endpoint, box_performer_id, local_id, favorite, updated_at)"
                " VALUES(?, ?, ?, ?, ?)"
                " ON CONFLICT(endpoint, box_performer_id) DO UPDATE SET"
                " local_id=excluded.local_id, favorite=excluded.favorite,"
                " updated_at=excluded.updated_at",
                (endpoint, box_id, local_id, favorite, now),
            )
    return True


def listing(conn, endpoint=None):
    """The mirrored links as `{box_id: {"local_id", "favorite"}}` for a source."""
    sql = (
        "SELECT box_performer_id, local_id, favorite FROM performer_links"
    )
    params = ()
    if endpoint:
        sql += " WHERE endpoint=?"
        params = (endpoint,)
    return {
        box_id: {"local_id": local_id, "favorite": bool(favorite)}
        for box_id, local_id, favorite in conn.execute(sql, params)
    }
