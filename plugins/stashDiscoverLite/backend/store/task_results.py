"""The one-request task's answer, handed back to its caller.

A caller that is not a Stash job (a plugin operation, the media daemon)
submits a `Request` task and waits. Stash's job result is not readable through
GraphQL, so the task writes the data or the error here, keyed by the request id
the caller generated. The caller reads and deletes the row; rows a caller never
collects are pruned after an hour.

The table keeps its name (`request_results`); the module is named for what the
row holds, so it is not confused with `requests`, the HTTP log.
"""

import json

from . import db

RETENTION_MS = 60 * 60 * 1000


def _text(value):
    return json.dumps(value, ensure_ascii=False) if value is not None else ""


def save(conn, request_id, data=None, error=None):
    """Write one answer; data and error are both JSON values."""
    request_id = str(request_id or "").strip()
    if not request_id:
        return
    now = db.now_ms()
    with conn:
        conn.execute(
            "INSERT INTO request_results(request_id, created_at, data, error)"
            " VALUES(?, ?, ?, ?)"
            " ON CONFLICT(request_id) DO UPDATE SET"
            " created_at=excluded.created_at, data=excluded.data,"
            " error=excluded.error",
            (request_id, now, _text(data), _text(error)),
        )
    prune(conn, now)


def get(conn, request_id):
    """The answer, or None while the task has not written one yet."""
    row = conn.execute(
        "SELECT data, error FROM request_results WHERE request_id=?",
        (str(request_id or "").strip(),),
    ).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row[0]) if row[0] else None
    except ValueError:
        data = None
    try:
        error = json.loads(row[1]) if row[1] else None
    except ValueError:
        error = {"kind": "request", "message": "unreadable request result"}
    return {"data": data, "error": error}


def delete(conn, request_id):
    with conn:
        conn.execute(
            "DELETE FROM request_results WHERE request_id=?",
            (str(request_id or "").strip(),),
        )


def prune(conn, now=None):
    """Drop answers no caller collected."""
    now = db.now_ms() if now is None else now
    with conn:
        conn.execute(
            "DELETE FROM request_results WHERE created_at < ?",
            (now - RETENTION_MS,),
        )
