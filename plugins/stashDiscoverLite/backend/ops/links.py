"""The library's performer links, mirrored from Stash's database.

A source performer is "in the library" when a local performer record carries
its stash-box id (the same link the performer page resolves); the favourite
flag is a column on that record. The performers lists ask both per row, so the
links are copied into `performer_links` by the reads that need them — the same
arrangement as `owned.py` and `entities.py`.

Only the rows that carry a source link matter: a local performer with no
stash-box id cannot match any row of any list.
"""

from ..adapters import stash_db
from ..store import sync_state
from ..store.mirrors import performer_links
from . import mirrors


def _rows(conn, path):
    out = []
    with stash_db.read_only(conn, path) as source:
        for local_id, favorite, endpoint, stash_id in conn.execute(
            """
            SELECT p.id,
                   p.favorite,
                   l.endpoint,
                   l.stash_id
            FROM {source}.performers p
            JOIN {source}.performer_stash_ids l
              ON l.performer_id = p.id
            """.format(source=source)
        ):
            endpoint = str(endpoint or "").strip().lower()
            box_id = str(stash_id or "").strip().lower()
            if not endpoint or not box_id:
                continue
            out.append(
                (endpoint, box_id, str(local_id or ""), 1 if favorite else 0)
            )
    return out


def refresh(conn, _payload=None, plugin_dir=None, stash=None):
    """Rebuild `performer_links` from Stash's database."""
    return mirrors.refresh_mirror(
        conn,
        stash,
        "performer link",
        sync_state.MIRROR_LINKS,
        lambda path: _rows(conn, path),
        lambda rows: performer_links.replace(conn, rows),
    )
