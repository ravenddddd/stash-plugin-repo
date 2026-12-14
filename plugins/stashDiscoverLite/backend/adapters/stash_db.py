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
import os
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


def stamp_of(path):
    """A cheap fingerprint of Stash's database and its WAL as they are now.

    `mtime_ns` and `size` notice any write; the header bytes cover a
    same-size commit within one filesystem timestamp tick — the database
    change counter (bytes 24-28) in rollback-journal mode, the WAL's header
    salts (bytes 16-24) when the WAL restarts. The WAL is read because in WAL
    mode a commit goes there and the main file moves only on checkpoint. An
    unreadable file is recorded as None; the caller decides whether a missing
    main file is an error.
    """
    out = []
    for suffix in ("", "-wal"):
        file = path + suffix
        try:
            info = os.stat(file)
        except OSError:
            out.append(None)
            continue
        head = b""
        try:
            with open(file, "rb") as handle:
                head = handle.read(32)
        except OSError:
            pass
        header = head[24:28] if not suffix else head[16:24]
        out.append([info.st_mtime_ns, info.st_size, header.hex()])
    return out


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
