"""The mirror refreshes that share one shape.

`entities` and `links` copy a table of Stash's own database into their store
the same way: a path check, one read-only attach, a log when it cannot
happen, and a replace. `owned` answers a richer outcome (an owned count and
the failure's detail alongside the mirror), so it keeps its own function.
"""

import os

from ..core import log


def refresh_mirror(conn, stash, label, read, replace):
    """Rebuild one mirror from Stash's database.

    `read(path)` returns the rows; `replace(rows)` writes them and answers
    whether the table moved. A read that cannot happen — no path, no
    permission, a table an upgrade renamed — logs `label` and leaves the
    previous copy as it was: a page still answers, and the next read retries.
    """
    if stash is None:
        return {"refreshed": False, "changed": False, "count": 0}
    try:
        path = stash.database_path()
        if not path or not os.path.exists(path):
            raise RuntimeError(
                "Stash database is not reachable from the plugin: {!r}".format(
                    path
                )
            )
        rows = read(path)
    except Exception as error:  # noqa: BLE001 - a read must not fail on this
        log.warn("{} read failed: {}".format(label, error))
        return {"refreshed": False, "changed": False, "count": 0}
    changed = replace(rows)
    return {"refreshed": True, "changed": changed, "count": len(rows)}
