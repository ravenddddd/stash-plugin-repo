"""The mirror refreshes that share one shape.

`entities`, `links` and `owned` copy tables of Stash's own database into the
store the same way: a path check, one read-only attach, a log when it cannot
happen, and a replace. The gate in `refresh_gated` skips the read when
Stash's database carries the same fingerprint as the last successful refresh,
so the several reads a page opens do not each rescan an unchanged library.
Every commit to Stash's database changes a file's stat or one of the header
bytes the stamp records — the WAL grows or resets, the main file's change
counter moves — and `MAX_AGE_MS` is the backstop for a filesystem whose
timestamps and sizes happen to repeat.

`owned` answers a richer outcome (an owned count and the failure's detail
alongside the mirror), so it keeps its own function on top of the gate.
"""

import json

from ..adapters import stash_db
from ..core import log
from ..store import db, sync_state

# Even with an unchanged stamp, re-read after this long.
MAX_AGE_MS = 5 * 60 * 1000


def _cached(conn, key, fingerprint, now):
    """`(count, at)` of the last refresh when its fingerprint still matches."""
    loaded = sync_state.fresh_value(conn, key, MAX_AGE_MS, now)
    if loaded is None:
        return None
    at, text = loaded
    saved = sync_state.json_object(text)
    if saved.get("fingerprint") != fingerprint:
        return None
    return int(saved.get("count") or 0), at


def _remember(conn, key, fingerprint, count, now):
    """Record a successful refresh so the next read can skip it."""
    payload = {"fingerprint": fingerprint, "count": int(count or 0)}
    sync_state.set_value(conn, key, json.dumps(payload), now=now)


def refresh_gated(conn, stash, label, key, read, replace, sources=None):
    """Rebuild one mirror unless Stash's database carries the recorded stamp.

    `read(path)` returns the rows; `replace(rows)` writes them and answers
    whether the table moved. `sources` is the sorted list of configured
    endpoints the mirror depends on: a different list refreshes even while
    the database itself has not moved.

    Returns `{refreshed, changed, count, detail, at, path}`. A read that
    cannot happen — no path, no permission, a table an upgrade renamed — logs
    `label`, leaves the previous copy as it was, and is not stamped so the
    next call retries. A skipped refresh answers as refreshed (the mirror
    matches the database) with `changed` false, the mirror's own `count`, and
    `at` as the time the refresh it skipped actually ran.
    """
    now = db.now_ms()
    if stash is None:
        return {
            "refreshed": False,
            "changed": False,
            "count": 0,
            "detail": "no Stash connection",
            "at": now,
            "path": "",
        }
    try:
        path = stash.database_path()
        stamp = stash_db.stamp_of(path) if path else []
        if not path or not stamp or stamp[0] is None:
            raise RuntimeError(
                "Stash database is not reachable from the plugin: {!r}".format(
                    path
                )
            )
        fingerprint = [stamp, list(sources or ())]
        saved = _cached(conn, key, fingerprint, now)
        if saved is not None:
            count, at = saved
            return {
                "refreshed": True,
                "changed": False,
                "count": count,
                "detail": "",
                "at": at,
                "path": path,
            }
        rows = read(path)
    except Exception as error:  # noqa: BLE001 - a read must not fail on this
        log.warn("{} read failed: {}".format(label, error))
        return {
            "refreshed": False,
            "changed": False,
            "count": 0,
            "detail": str(error),
            "at": now,
            "path": "",
        }
    changed = replace(rows)
    _remember(conn, key, fingerprint, len(rows), now)
    return {
        "refreshed": True,
        "changed": bool(changed),
        "count": len(rows),
        "detail": "",
        "at": now,
        "path": path,
    }


def refresh_mirror(conn, stash, label, key, read, replace):
    """Rebuild one mirror and answer `{refreshed, changed, count}`."""
    outcome = refresh_gated(conn, stash, label, key, read, replace)
    return {
        "refreshed": outcome["refreshed"],
        "changed": outcome["changed"],
        "count": outcome["count"],
    }


def refresh_read(
    conn, payload, plugin_dir=None, stash=None, quick=False, owned_payload=None
):
    """Refresh the mirrors a scene read filters through.

    The ownership mirror is needed when a library half is asked (the payload
    flags or the criteria); the entity mirror backs the always-on ignored
    filter and is refreshed on every non-quick read. Returns the ownership
    outcome, or None when it was skipped.
    """
    from ..store import criteria as criteria_filter
    from . import entities, owned

    payload = payload if isinstance(payload, dict) else {}
    owned_state = None
    if not quick and (
        payload.get("missing_only") is True
        or payload.get("include_owned") is True
        or criteria_filter.owned_requested(payload.get("criteria"))
    ):
        owned_state = owned.refresh(
            conn,
            owned_payload if owned_payload is not None else payload,
            plugin_dir,
            stash=stash,
        )
    if not quick:
        entities.refresh(conn, {}, plugin_dir, stash=stash)
    return owned_state
