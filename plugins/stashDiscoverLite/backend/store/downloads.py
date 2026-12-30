"""The download ledger: one row per scene the reader pushed to a downloader.

A row is the scene's identity, the provider that took the torrent, the
torrent's own identity (hash or the provider's id), the folder it was given,
the release's quality and indexer (and the manager that answered the search),
and the last state seen. It is written by `push` and refreshed by the
heartbeat; the downloads view and the automatic import read it.

One row per scene, not per torrent: a scene is allowed one download at a time
(`active` is what the push path checks), so a retry overwrites the row. The
`status` column is the mapped state — `downloading`, `done`, `importing`,
`imported`, `error`, `untracked` or `unknown`; `state` keeps the provider's
raw word, which is what a bug report needs.
"""

from . import db

# The states a scene can be in. `untracked` means the push landed but its
# torrent identity could not be read (an old qB with only a .torrent link);
# the heartbeat still tries to claim it by save path or name.
STATUSES = (
    "downloading",
    "done",
    "importing",
    "imported",
    "upgrading",
    "error",
    "untracked",
    "unknown",
    # Whisparr rows: the *arr service leads, the plugin watches.
    "waiting_release",
    "requested",
    "searching",
    "import_pending",
    "blocked",
    "no_release",
    "cancelled",
)

# A row in one of these does not block a new push: the download failed or the
# torrent disappeared, and the reader is allowed to try again.
RETRYABLE = ("error", "unknown", "cancelled")

# The statuses whose background half is still moving: the page's "active"
# badge group, and the rows an import would forget.
ACTIVE = (
    "downloading",
    "importing",
    "upgrading",
    "untracked",
    "requested",
    "searching",
    "import_pending",
    "waiting_release",
)

_COLUMNS = (
    "scene_key, provider, source, title, save_path, torrent_hash, torrent_id,"
    " status, state, progress, dlspeed, eta, content_path, error, warnings,"
    " added_at, checked_at, completed_at, imported_at, local_id, profile,"
    " path_from, path_to, group_id, tag_ids, claim_tag,"
    " import_enabled, external_id, queue_id, command_id, track_upgrades,"
    " upgraded_at, quality, indexer, indexer_type, external_path,"
    " external_size, import_file, metadata_at, generate_at, scan_job_id"
)


_KEYS = tuple(name.strip() for name in _COLUMNS.split(","))

# The columns a poller or the importer may change; the identity columns
# (scene_key, provider, source, title, added_at) belong to the push.
_UPDATABLE = frozenset({
    "torrent_hash",
    "torrent_id",
    "status",
    "state",
    "progress",
    "dlspeed",
    "eta",
    "content_path",
    "save_path",
    "error",
    "warnings",
    "checked_at",
    "completed_at",
    "imported_at",
    "local_id",
    "profile",
    "path_from",
    "path_to",
    "group_id",
    "tag_ids",
    "claim_tag",
    "external_id",
    "queue_id",
    "command_id",
    "track_upgrades",
    "upgraded_at",
    "quality",
    "indexer",
    "external_path",
    "external_size",
    "import_file",
    "metadata_at",
    "generate_at",
    "scan_job_id",
})


def _row(row):
    if row is None:
        return None
    return dict(zip(_KEYS, row))


def get(conn, scene_key):
    """The scene's row, or None."""
    return _row(
        conn.execute(
            """
            SELECT {columns}
            FROM downloads
            WHERE scene_key = ?
            """.format(columns=_COLUMNS),
            (scene_key,),
        ).fetchone()
    )


def active(conn, scene_key):
    """The row that keeps this scene locked, or None.

    A failed or vanished download (`error`, `unknown`) does not lock: the
    reader may push again, which overwrites the row.
    """
    row = get(conn, scene_key)
    if row is None or row["status"] in RETRYABLE:
        return None
    return row


def record(
    conn,
    scene_key,
    provider,
    source,
    title,
    save_path,
    torrent_hash="",
    torrent_id="",
    status="untracked",
    policy=None,
    external_id="",
    track_upgrades=False,
    indexer="",
    indexer_type="",
):
    """Writes a fresh push: the new attempt's state, not the old row's.

    A retry is the same scene again, so the previous attempt's progress,
    error and timestamps are reset rather than merged. `policy` is the
    resolved download policy as it was at push time — profile name, path
    mapping, import actions and the claim tag — so a later edit to the
    profile cannot change what this download does.
    """
    if status not in STATUSES:
        status = "untracked"
    now = db.now_ms()
    policy = policy or {}
    values = {
        "scene_key": scene_key,
        "provider": provider,
        "source": source,
        "title": title,
        "save_path": save_path,
        "torrent_hash": torrent_hash,
        "torrent_id": torrent_id,
        "status": status,
        "added_at": now,
        "profile": str(policy.get("profile") or ""),
        "path_from": str(policy.get("pathFrom") or ""),
        "path_to": str(policy.get("pathTo") or ""),
        # A JSON array of group ids; a push from a previous build stored one
        # id as plain text, which the importer still reads.
        "group_id": str(policy.get("groupIds") or "[]"),
        "tag_ids": str(policy.get("tagIds") or "[]"),
        "claim_tag": str(policy.get("claimTag") or ""),
        # The poller reads this before queueing an import; a push from a
        # download-only policy records the zero.
        "import_enabled": 1 if policy.get("importEnabled", True) else 0,
        "external_id": str(external_id or ""),
        "track_upgrades": 1 if track_upgrades else 0,
        # The release's indexer, when the push names one; the Whisparr poll
        # writes its own from the queue later. `indexer_type` is the manager
        # that answered the search (jackett/prowlarr/torznab), which the
        # downloads page shows beside the name.
        "indexer": str(indexer or "").strip(),
        "indexer_type": str(indexer_type or "").strip().lower(),
    }
    columns = list(values)
    updates = [
        "{} = excluded.{}".format(column, column)
        for column in columns
        if column != "scene_key"
    ] + [
        "state = ''",
        "progress = 0",
        "dlspeed = 0",
        "eta = 0",
        "content_path = ''",
        "error = ''",
        "warnings = '[]'",
        "checked_at = 0",
        "completed_at = 0",
        "imported_at = 0",
        "local_id = ''",
        "queue_id = ''",
        "command_id = ''",
        "upgraded_at = 0",
        "quality = ''",
        "external_path = ''",
        "external_size = 0",
        "import_file = ''",
        "metadata_at = 0",
        "generate_at = 0",
        "scan_job_id = ''",
    ]
    with conn:
        conn.execute(
            "INSERT INTO downloads({}) VALUES({})"
            " ON CONFLICT(scene_key) DO UPDATE SET {}".format(
                ", ".join(columns),
                ", ".join("?" for _ in columns),
                ", ".join(updates),
            ),
            list(values.values()),
        )
    return get(conn, scene_key)


def update(conn, scene_key, values):
    """Applies the poller's answer to a row; the caller commits nothing extra."""
    allowed = {
        key: value
        for key, value in (values or {}).items()
        if key in _UPDATABLE
    }
    if not allowed:
        return get(conn, scene_key)
    assignments = ", ".join("{} = ?".format(key) for key in allowed)
    with conn:
        conn.execute(
            "UPDATE downloads SET {} WHERE scene_key=?".format(assignments),
            list(allowed.values()) + [scene_key],
        )
    return get(conn, scene_key)


def clear(conn, scene_key):
    """Removes the row (the reader's "stop tracking"); returns rows removed."""
    with conn:
        cursor = conn.execute(
            "DELETE FROM downloads WHERE scene_key=?", (scene_key,)
        )
    return cursor.rowcount


def listing(conn, scene_keys=None):
    """Rows newest first; `scene_keys` narrows the read.

    `None` is the whole ledger; a list names exactly its rows, and an
    empty list matches nothing.
    """
    sql = """
        SELECT {columns}
        FROM downloads
    """.format(columns=_COLUMNS)
    params = []
    if scene_keys is not None:
        keys = [str(key) for key in scene_keys if str(key)]
        if not keys:
            return []
        sql += " WHERE scene_key IN ({})".format(
            ",".join("?" for _ in keys)
        )
        params = keys
    sql += " ORDER BY added_at DESC, scene_key"
    return [_row(row) for row in conn.execute(sql, params)]
