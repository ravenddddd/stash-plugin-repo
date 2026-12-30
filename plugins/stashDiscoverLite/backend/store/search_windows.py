"""The window one source search answered, kept for the reads that follow.

A search asks the source once; its answer is a window of at most 100 rows. The
pane's filter dialog, sort and pager then read that window through the same
store reads as every other list, so the window's ids are remembered here (with
the source's count) and the rows themselves stay in the catalog, where the
search upserted them.

A window belongs to one `(endpoint, field:term)` key and is replaced on every
submitted term; an endpoint keeps the five most recent terms, so abandoned
searches do not accumulate. There is no clock: the store is a cache, and a
missing window simply makes the next search read the source again.
"""

from . import db, fields

KEEP_TERMS = 5
MAX_TERM = 300
SEARCH_BY = ("code", "title")
DEFAULT_SEARCH_BY = "code"


def normalize_term(value):
    """The search term, clamped to the length a window key stores."""
    return fields.optional_text(value, MAX_TERM).strip()


def normalize_by(value):
    """The search field a payload names, defaulting to ``code``."""
    field = str(value or "").strip().lower()
    return field if field in SEARCH_BY else DEFAULT_SEARCH_BY


def window_key(field, term):
    """The key one ``(field, term)`` window is stored under."""
    return "{}:{}".format(normalize_by(field), term)


def get(conn, endpoint, term):
    """The window's source count and its scene ids in the source's order."""
    row = conn.execute(
        "SELECT total, at FROM search_windows WHERE endpoint=? AND term=?",
        (endpoint, term),
    ).fetchone()
    if not row:
        return None
    ids = [
        entry[0]
        for entry in conn.execute(
            "SELECT box_scene_id FROM search_window_rows"
            " WHERE endpoint=? AND term=? ORDER BY rank",
            (endpoint, term),
        )
    ]
    return {"total": int(row[0] or 0), "at": int(row[1] or 0), "ids": ids}


def save(conn, endpoint, term, total, ids, now=None):
    """Replace one term's window; returns the stored window."""
    now = db.now_ms() if now is None else now
    conn.execute(
        "DELETE FROM search_window_rows WHERE endpoint=? AND term=?",
        (endpoint, term),
    )
    conn.execute(
        "INSERT INTO search_windows(endpoint, term, total, at)"
        " VALUES(?, ?, ?, ?)"
        " ON CONFLICT(endpoint, term) DO UPDATE SET"
        " total=excluded.total, at=excluded.at",
        (endpoint, term, int(total), now),
    )
    conn.executemany(
        "INSERT OR IGNORE INTO search_window_rows"
        "(endpoint, term, box_scene_id, rank) VALUES(?, ?, ?, ?)",
        [
            (endpoint, term, str(scene_id), rank)
            for rank, scene_id in enumerate(ids, 1)
            if str(scene_id)
        ],
    )
    conn.commit()
    return get(conn, endpoint, term)


def prune(conn, endpoint, keep=KEEP_TERMS):
    """Keep the endpoint's latest `keep` terms; drop the older windows."""
    conn.execute(
        """
        DELETE FROM search_windows
        WHERE endpoint = ?
          AND term NOT IN (
            SELECT term
            FROM search_windows
            WHERE endpoint = ?
            ORDER BY at DESC, term DESC
            LIMIT ?
          )
        """,
        (endpoint, endpoint, int(keep)),
    )
    conn.execute(
        """
        DELETE FROM search_window_rows
        WHERE endpoint = ?
          AND term NOT IN (
            SELECT term
            FROM search_windows
            WHERE endpoint = ?
          )
        """,
        (endpoint, endpoint),
    )
    conn.commit()
