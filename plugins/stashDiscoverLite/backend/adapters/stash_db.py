"""Read-only access to Stash's own SQLite file, shared by the mirrors.

Two facts come from Stash's database rather than its API: which scenes the
library owns (`owned_keys`) and which performers, studios and tags carry a
subscribed/ignored state (`entity_states`). Both are read the same way — one
read-only ATTACH, a few SELECTs, then the mirror is rebuilt in our own file.

The attach is read-only by construction (`mode=ro`) and only SELECTs run
against it. If the read cannot happen — no path, no permission, a Stash
upgrade that renames a table — the caller logs it and leaves the mirror as it
was: a page still answers from the last successful copy, and the next read
retries.
"""

import contextlib
import urllib.parse

# Attached under a name of our own so a call site cannot collide with `main`.
_ATTACHED = "stash_source"


def attach_uri(path):
    """The read-only SQLite URI for Stash's database.

    A SQLite URI wants forward slashes even on Windows, and its special
    characters (a space in "My Stash", a `#` or `?`) have to be escaped: an
    unescaped path is taken for the URI's own syntax and the attach fails.
    `mode=ro` is what makes "never write Stash's database" a property of the
    connection.
    """
    escaped = urllib.parse.quote(str(path).replace("\\", "/"), safe="/:")
    return "file:{}?mode=ro".format(escaped)


@contextlib.contextmanager
def read_only(conn, path):
    """Attach Stash's database read-only for the duration of the block."""
    conn.execute(
        "ATTACH DATABASE ? AS " + _ATTACHED, (attach_uri(path),)
    )
    try:
        yield _ATTACHED
    finally:
        try:
            conn.execute("DETACH DATABASE " + _ATTACHED)
        except Exception:  # noqa: BLE001 - the read already has its answer
            pass
