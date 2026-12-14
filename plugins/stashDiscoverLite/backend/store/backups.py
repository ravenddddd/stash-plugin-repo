"""Throw-away database snapshots under `assets/`.

The settings page downloads a copy of the plugin's SQLite file and asks for it
to be deleted as soon as the browser has started reading it. The files live in
`assets/` because that is the one directory Stash serves to a browser; the
name carries a random token so nothing can guess it. `sweep` removes what a
closed tab or a dead browser left behind, and is run by the backup operations
and by either resident worker so cleanup does not depend on the media tick.
"""

import os
import secrets
import time

# Marked out of the asset tree's own files: a `cache/` file never matches.
PREFIX = ".backup-"
SUFFIX = ".sqlite"
TOKEN_CHARS = 32
# How long an orphan may stay: long enough for a slow download to finish,
# short enough that a crashed page is not a permanent exposure.
SWEEP_MS = 10 * 60 * 1000


def _dir(plugin_dir):
    return os.path.join(plugin_dir, "assets")


def root(plugin_dir):
    path = _dir(plugin_dir)
    os.makedirs(path, exist_ok=True)
    return path


def new_token():
    return secrets.token_hex(TOKEN_CHARS // 2)


def is_token(value):
    text = str(value or "").strip().lower()
    return len(text) == TOKEN_CHARS and all(
        char in "0123456789abcdef" for char in text
    )


def path_for(plugin_dir, token):
    return os.path.join(root(plugin_dir), PREFIX + token + SUFFIX)


def sweep(plugin_dir, max_age_ms=SWEEP_MS, now_ms=None):
    """Delete snapshots older than `max_age_ms`; returns how many went."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    # Not `root()`: a sweep must not create `assets/`, or an uninstalled
    # plugin directory would be brought back by a worker still exiting.
    directory = _dir(plugin_dir)
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    removed = 0
    for name in names:
        if not (name.startswith(PREFIX) and name.endswith(SUFFIX)):
            continue
        path = os.path.join(directory, name)
        try:
            if now - int(os.path.getmtime(path) * 1000) < max_age_ms:
                continue
            os.remove(path)
            removed += 1
        except OSError:
            # A file being downloaded right now is the normal case here.
            continue
    return removed
