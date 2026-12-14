"""Small persisted clocks and the records stored beside them.

`Sync` asks "was the subscription feed refreshed within the window?" and the
answer has to survive a restart, so it is a row rather than memory. Keys:
`recent:<endpoint>:<kind>` for a subscription group, `failed:<endpoint>:<kind>`
for its backoff, `mirror:<name>` for a library mirror's last refresh. The
heartbeats and pass clocks share the same key/value/clock row.
"""

import json

from ..core.daemon_files import HEARTBEATS, ROLE_MEDIA, ROLE_SYNC
from . import db

# The two resident workers mark their own liveness, so a settings page can tell
# which half of the background is alive: the sync scheduler and the media
# worker (download polling and imports). One key used to hold both answers.
HEARTBEAT_SYNC = HEARTBEATS[ROLE_SYNC]
HEARTBEAT_MEDIA = HEARTBEATS[ROLE_MEDIA]
# A group that just failed waits this long before a pass tries it again. The
# due clock stays where it was, so the group is still due afterwards; the
# backoff only keeps a page open (or a tick) from hammering a source that just
# broke.
FAILURE_BACKOFF_MS = 10 * 60 * 1000
# The pass's own clock, for an install with no group clocks to read: `last`
# is stamped by a pass that ran, `dispatch` by the resident scheduler when it
# started one.
LAST_PASS_KEY = "last"
DISPATCH_KEY = "dispatch"
# The library mirrors' last refresh records (see ops/mirrors.py).
MIRROR_OWNED = "mirror:owned"
MIRROR_ENTITIES = "mirror:entity-states"
MIRROR_LINKS = "mirror:performer-links"


def get(conn, key):
    row = conn.execute(
        "SELECT at FROM sync_state WHERE key=?", (key,)
    ).fetchone()
    return int(row[0]) if row else 0


def clocks(conn):
    """Every group clock in one read: `recent:` and `failed:` keys, by key."""
    return {
        row[0]: int(row[1] or 0)
        for row in conn.execute(
            "SELECT key, at FROM sync_state"
            " WHERE key LIKE 'recent:%' OR key LIKE 'failed:%'"
        )
    }


def _stale(at, now, interval_ms):
    return at <= 0 or now - at >= interval_ms


def _backing_off(at, now, backoff_ms=FAILURE_BACKOFF_MS):
    return at > 0 and now - at < backoff_ms


def any_due(conn, interval_ms, now=None, stamp_key=LAST_PASS_KEY):
    """Whether the subscription feed is due, by the rule every reader uses.

    `Sync`, the page's `sync.status` and the resident scheduler ask the same
    question: a group is due when its clock is older than the window and it
    is not backing off from a failure. With no group clocks at all, the
    pass's own stamp is the only clock — `last` for a pass that ran,
    `dispatch` for one the scheduler started.
    """
    now = db.now_ms() if now is None else now
    # Both clocks are read: a group whose first walk failed has a `failed:`
    # one and no `recent:` one, and the stamp fallback would otherwise hide
    # it until some other group fell due.
    groups = {}
    for key, at in clocks(conn).items():
        prefix, _, group = key.partition(":")
        groups.setdefault(group, {})[prefix] = at
    if not groups:
        at = get(conn, stamp_key)
        return at <= 0 or now - at >= interval_ms
    for group in groups.values():
        recent = group.get("recent", 0)
        failed_at = group.get("failed", 0)
        if recent > 0 and now - recent < interval_ms:
            continue
        if _backing_off(failed_at, now):
            continue
        return True
    return False


def value(conn, key):
    """The free-form value stored beside a key (a group's JSON, or "")."""
    row = conn.execute(
        "SELECT value FROM sync_state WHERE key=?", (key,)
    ).fetchone()
    return str(row[0] or "") if row else ""


def json_object(text):
    """Parse a stored JSON object, or `{}` when it is absent or malformed."""
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def object_value(conn, key):
    """The JSON object stored beside a key, or `{}` when absent or unreadable."""
    return json_object(value(conn, key))


def get_value(conn, key):
    """`(at, value)` for one key in one read, `(0, "")` when absent."""
    row = conn.execute(
        "SELECT at, value FROM sync_state WHERE key=?", (key,)
    ).fetchone()
    return (int(row[0]), str(row[1] or "")) if row else (0, "")


def fresh_value(conn, key, interval_ms, now=None):
    """`(at, value)` while a key's clock is inside `interval_ms`, else None."""
    now = db.now_ms() if now is None else now
    at, text = get_value(conn, key)
    if _stale(at, now, interval_ms):
        return None
    return at, text


def set_value(conn, key, text, now=None):
    """Record a group's JSON and stamp its clock in one write."""
    now = db.now_ms() if now is None else now
    conn.execute(
        "INSERT INTO sync_state(key, at, value) VALUES(?, ?, ?)"
        " ON CONFLICT(key) DO UPDATE SET at=excluded.at,"
        " value=excluded.value",
        (key, now, str(text or "")),
    )
    conn.commit()
    return now


def mark(conn, key, now=None):
    now = db.now_ms() if now is None else now
    conn.execute(
        "INSERT INTO sync_state(key, at) VALUES(?, ?)"
        " ON CONFLICT(key) DO UPDATE SET at=excluded.at",
        (key, now),
    )
    conn.commit()
    return now


def due(conn, key, interval_ms, now=None):
    now = db.now_ms() if now is None else now
    at = get(conn, key)
    return _stale(at, now, interval_ms), at


def failed(conn, key, backoff_ms, now=None):
    """Whether a group failed recently enough to stay backed off."""
    now = db.now_ms() if now is None else now
    return _backing_off(get(conn, key), now, backoff_ms)


def mark_failed(conn, key, now=None):
    """Record a failed walk so the next page open does not retry it at once."""
    return mark(conn, key, now)


def clear_failed(conn, key):
    conn.execute("DELETE FROM sync_state WHERE key=?", (key,))
    conn.commit()


def prune(conn, keep):
    """Drop `recent:` clocks whose group is gone; returns the keys removed.

    A subscription that is unsubscribed leaves its clock behind. Kept, it
    would hold "last sync" at the day it stopped, and make every pass look
    due — the daemon would dispatch a `Sync` every tick to do nothing.
    """
    wanted = set(keep)
    wanted.update({
        key.replace("recent:", "failed:", 1)
        for key in wanted
        if key.startswith("recent:")
    })
    rows = list(clocks(conn))
    removed = [key for key in rows if key not in wanted]
    for key in removed:
        conn.execute("DELETE FROM sync_state WHERE key=?", (key,))
    if removed:
        conn.commit()
    return removed


