"""What the last `Sync` pass that refreshed anything actually did.

The settings page shows the pass's age from `sync_state`; this row answers the
next question — did it write anything? Groups, pages and rows are the numbers
the task already logs, kept so the page can show them without parsing logs.
The group counts also say what went wrong: how many groups the pass attempted,
how many failed, and how many of those had already written rows.

One row, replaced by each pass that runs; a pass with nothing due leaves it
alone, exactly like the `last` clock.
"""

from . import db


def record(conn, groups, pages, rows, failed=0, partial=0, now=None):
    """Replace the summary with this pass's counts.

    A pass attempts the groups it succeeds with plus the ones that fail, so
    that count is derived here rather than passed beside them.
    """
    now = db.now_ms() if now is None else now
    attempted = groups + failed
    conn.execute(
        "INSERT INTO sync_summary"
        "(id, at, groups_count, attempted_count, failed_count,"
        " partial_count, pages_count, rows_count)"
        " VALUES(1, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(id) DO UPDATE SET"
        " at=excluded.at, groups_count=excluded.groups_count,"
        " attempted_count=excluded.attempted_count,"
        " failed_count=excluded.failed_count,"
        " partial_count=excluded.partial_count,"
        " pages_count=excluded.pages_count, rows_count=excluded.rows_count",
        (now, groups, attempted, failed, partial, pages, rows),
    )
    conn.commit()
    return now


def read(conn):
    """The stored summary, zeros when no pass has recorded one yet."""
    row = conn.execute(
        """
        SELECT at,
               groups_count,
               attempted_count,
               failed_count,
               partial_count,
               pages_count,
               rows_count
        FROM sync_summary
        """
    ).fetchone()
    if not row:
        return {
            "at": 0,
            "groups": 0,
            "attempted": 0,
            "failed": 0,
            "partial": 0,
            "pages": 0,
            "rows": 0,
        }
    return {
        "at": int(row[0] or 0),
        "groups": int(row[1] or 0),
        "attempted": int(row[2] or 0),
        "failed": int(row[3] or 0),
        "partial": int(row[4] or 0),
        "pages": int(row[5] or 0),
        "rows": int(row[6] or 0),
    }
