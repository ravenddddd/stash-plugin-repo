"""The cross-process request pacer: each source's next allowed moment.

A plugin process answers one operation and exits, so an in-process clock
cannot space requests made by different processes — a page read, an import
thread and the one-request task it submits would each start from zero. The
slot is reserved in the store instead: a caller takes the write lock, reads
the endpoint's next moment, writes the moment after its own slot, and sleeps
until it comes.
"""

from . import db

MINUTE_MS = 60 * 1000


def gap_ms(per_minute):
    """The spacing between two requests to one source, in milliseconds."""
    return max(1, int(round(MINUTE_MS / float(max(1, int(per_minute))))))


def reserve(conn, endpoint, per_minute):
    """`(wait_ms)` for one request to `endpoint`; reserves its slot.

    A reservation is taken even when the wait is zero, so the next caller in
    any process sees this request's moment.
    """
    key = str(endpoint or "").strip().lower()
    if not key:
        return 0
    gap = gap_ms(per_minute)
    now = db.now_ms()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT next_at FROM request_pacer WHERE endpoint=?", (key,)
        ).fetchone()
        due = max(now, row[0] if row else 0)
        conn.execute(
            "INSERT INTO request_pacer(endpoint, next_at) VALUES(?, ?)"
            " ON CONFLICT(endpoint) DO UPDATE SET next_at=excluded.next_at",
            (key, due + gap),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return due - now
