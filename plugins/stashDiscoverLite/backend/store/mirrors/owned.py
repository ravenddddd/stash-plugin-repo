"""The ownership mirror: the library's stash-box links, as `owned_keys`.

Rebuilt by the missing-only reads; the write is a diff, so an unchanged
library does not journal.
"""

def is_owned(conn, key):
    """Whether the mirror has this scene key."""
    return (
        conn.execute(
            "SELECT 1 FROM owned_keys WHERE key=?", (key,)
        ).fetchone()
        is not None
    )


def refresh_owned(conn, links):
    """Make the library mirror match `links` (a key → local id mapping).

    A key is `<endpoint>:<box scene id>`; the library's own codes do not
    participate (owned means "this source's link is in the library").
    The write is a diff, not a rewrite: the mirror is rebuilt on every missing
    read, and deleting/reinserting tens of thousands of unchanged rows each
    time would be both slow and needlessly journaled. The local id rides along
    so a page can ask Stash for the library's own cover.
    """
    wanted = {}
    for key, local_id in links.items():
        value = str(key or "").strip().lower()
        if value and value not in wanted:
            wanted[value] = str(local_id or "").strip()
    current = {
        row[0]: row[1]
        for row in conn.execute("SELECT key, local_id FROM owned_keys")
    }
    removed = current.keys() - wanted.keys()
    changed = wanted.items() - current.items()
    if removed or changed:
        with conn:
            if removed:
                conn.executemany(
                    "DELETE FROM owned_keys WHERE key=?", [(k,) for k in removed]
                )
            if changed:
                conn.executemany(
                    "INSERT INTO owned_keys(key, local_id) VALUES(?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET local_id=excluded.local_id",
                    changed,
                )
    return {
        "count": len(wanted),
        "added": len(wanted.keys() - current.keys()),
        "removed": len(removed),
        # A changed local id rewrites a row without adding or removing a key;
        # that is still a moved mirror (a cover just became available).
        "changed": bool(removed or changed),
    }
