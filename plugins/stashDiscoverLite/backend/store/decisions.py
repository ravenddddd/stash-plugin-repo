"""Decisions: ignored or wanted, one row per (kind, key).

A decision belongs to one source's row (`<endpoint>:<box scene id>`, lower
cased). There is no URL closure: the same release on another source is a
different row, and the store accepts that.

Reads filter with two correlated subqueries (`store/catalog/filters._where`); this
module only writes and lists.
"""

from . import db, fields

KINDS = ("wanted", "ignored")


def _kind(payload):
    kind = fields.text(payload, "kind").strip().lower()
    if kind not in KINDS:
        raise ValueError("kind must be wanted or ignored")
    return kind


def _key(payload):
    endpoint = fields.part(payload, "endpoint")
    scene_id = fields.text(payload, "scene_id").strip()
    return fields.stash_key(endpoint, scene_id)


def set_op(conn, payload, _plugin_dir=None):
    kind = _kind(payload)
    key = _key(payload)
    other = "wanted" if kind == "ignored" else "ignored"
    now = db.now_ms()
    with conn:
        # Wanted and ignored answer the same question: the later one wins.
        conn.execute("DELETE FROM decisions WHERE kind=? AND key=?", (other, key))
        conn.execute(
            "INSERT INTO decisions(kind, key, created_at) VALUES(?, ?, ?)"
            " ON CONFLICT(kind, key) DO UPDATE SET created_at=excluded.created_at",
            (kind, key, now),
        )
    return {"kind": kind, "key": key}


def clear_op(conn, payload, _plugin_dir=None):
    kind = _kind(payload)
    key = _key(payload)
    with conn:
        cursor = conn.execute(
            "DELETE FROM decisions WHERE kind=? AND key=?", (kind, key)
        )
    return {"kind": kind, "key": key, "removed": cursor.rowcount}


def list_op(conn, payload, _plugin_dir=None):
    kind = payload.get("kind")
    kind = kind.strip().lower() if isinstance(kind, str) else ""
    sql = "SELECT kind, key, created_at FROM decisions"
    params = []
    if kind:
        sql += " WHERE kind = ?"
        params.append(kind)
    return {
        "decisions": [
            {"kind": row[0], "key": row[1], "created_at": row[2]}
            for row in conn.execute(sql + " ORDER BY created_at, key", params)
        ]
    }
