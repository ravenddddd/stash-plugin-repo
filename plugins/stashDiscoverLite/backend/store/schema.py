"""The database schema.

`_SCHEMA` is the schema as it is, not a history of it, so `ensure_schema`
builds a fresh file from it, adds the objects an existing file is missing,
and refuses a file whose version this build does not know. Creating the
schema is additive: a table added by a newer build is created in an existing
file without dropping a row, so `SCHEMA_VERSION` need not move when the DDL
only grows.

After 1.0.0 the schema changes at most once per public release, folded in
before it. Rebuildable data (the catalog, stream state, the media ledgers) is
not promised compatibility; user data — decisions, the custom fields in Stash,
the settings — moves forward and is never dropped. A change that reshapes an
existing table is not additive and needs an explicit upgrade path in the
release, not a rebuild here.

Version 2 renames the hidden scene decision value from `ignored` to `hidden`
and backfills `box_tags` names from each scene's `tags_json`, so the tag picker
can read names without expanding every scene's JSON. Both changes are folded
into the version 1 upgrade.

Only the two link tables carry foreign keys. Every other table either outlives
the catalog row it names (decisions, downloads, the media ledgers) or is
written before that row exists (the entity caches, a search window), so a
cascade would delete data that must survive a catalog clear.
"""

import re

from ..core.errors import PluginError

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scenes (
  endpoint TEXT NOT NULL,
  box_scene_id TEXT NOT NULL,
  code TEXT,
  title TEXT,
  release_date TEXT,
  duration INTEGER NOT NULL DEFAULT 0,
  studio_id TEXT,
  studio_name TEXT,
  details TEXT,
  production_date TEXT,
  director TEXT,
  images_json TEXT NOT NULL DEFAULT '[]',
  urls_json TEXT NOT NULL DEFAULT '[]',
  tags_json TEXT NOT NULL DEFAULT '[]',
  cover_url TEXT NOT NULL DEFAULT '',
  stash_key TEXT NOT NULL DEFAULT '',
  shots_json TEXT NOT NULL DEFAULT '[]',
  shots_at INTEGER NOT NULL DEFAULT 0,
  shots_status TEXT NOT NULL DEFAULT '',
  trailer_url TEXT NOT NULL DEFAULT '',
  shots_cache TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (endpoint, box_scene_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS scenes_date ON scenes(endpoint, release_date DESC);
CREATE INDEX IF NOT EXISTS scenes_stash_key ON scenes(stash_key);
-- The image cache's prefetch backlog counts cover URLs without reading each
-- scene's wide row. The partial index keeps only rows that carry one.
CREATE INDEX IF NOT EXISTS scenes_cover_url
  ON scenes(cover_url) WHERE cover_url != '';
-- Studio filters, counts and studio walks reach scenes by studio_id. Without
-- this they scan the whole endpoint (the list-cover index ends in studio_id).
CREATE INDEX IF NOT EXISTS scenes_studio
  ON scenes(endpoint, studio_id, release_date DESC);
-- The list aggregations (the performers page, the co-stars list) reach a scene
-- by its id and read `release_date` and `studio_id` only. Covering those
-- columns keeps the join on small index pages instead of taking the whole row
-- (details, JSON lists) per link.
CREATE INDEX IF NOT EXISTS scenes_list_cover
  ON scenes(endpoint, box_scene_id, release_date, studio_id);

CREATE TABLE IF NOT EXISTS trend (
  endpoint TEXT NOT NULL,
  scene_id TEXT NOT NULL,
  rank INTEGER NOT NULL,
  fetched_at INTEGER NOT NULL,
  PRIMARY KEY (endpoint, scene_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS trend_rank ON trend(endpoint, rank);

CREATE TABLE IF NOT EXISTS owned_keys (
  key TEXT PRIMARY KEY,
  local_id TEXT NOT NULL DEFAULT ''
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS decisions (
  kind TEXT NOT NULL,
  key TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY (kind, key)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS decisions_by_key ON decisions(key);

CREATE TABLE IF NOT EXISTS sync_state (
  key TEXT PRIMARY KEY,
  at INTEGER NOT NULL,
  value TEXT NOT NULL DEFAULT ''
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS sync_summary (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  at INTEGER NOT NULL DEFAULT 0,
  groups_count INTEGER NOT NULL DEFAULT 0,
  attempted_count INTEGER NOT NULL DEFAULT 0,
  failed_count INTEGER NOT NULL DEFAULT 0,
  partial_count INTEGER NOT NULL DEFAULT 0,
  pages_count INTEGER NOT NULL DEFAULT 0,
  rows_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS source_caps (
  endpoint TEXT PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'unknown',
  version TEXT NOT NULL DEFAULT '',
  build_type TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  probed_at INTEGER NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0,
  retry_at INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS stream_state (
  endpoint TEXT NOT NULL,
  stream TEXT NOT NULL,
  pages INTEGER NOT NULL DEFAULT 0,
  total INTEGER NOT NULL DEFAULT 0,
  fetched_at INTEGER NOT NULL DEFAULT 0,
  lock_at INTEGER NOT NULL DEFAULT 0,
  head_id TEXT NOT NULL DEFAULT '',
  baseline_at TEXT NOT NULL DEFAULT '',
  watermark TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (endpoint, stream)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS entity_states (
  endpoint TEXT NOT NULL,
  kind TEXT NOT NULL,
  box_id TEXT NOT NULL,
  state TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  local_id TEXT NOT NULL DEFAULT '',
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (endpoint, kind, box_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS performer_links (
  endpoint TEXT NOT NULL,
  box_performer_id TEXT NOT NULL,
  local_id TEXT NOT NULL,
  favorite INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (endpoint, box_performer_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS scene_performers (
  endpoint TEXT NOT NULL,
  box_scene_id TEXT NOT NULL,
  box_performer_id TEXT NOT NULL,
  PRIMARY KEY (endpoint, box_scene_id, box_performer_id),
  FOREIGN KEY (endpoint, box_scene_id)
    REFERENCES scenes(endpoint, box_scene_id) ON DELETE CASCADE
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS scene_performers_by_performer
  ON scene_performers(endpoint, box_performer_id);

CREATE TABLE IF NOT EXISTS scene_tags (
  endpoint TEXT NOT NULL,
  box_scene_id TEXT NOT NULL,
  box_tag_id TEXT NOT NULL,
  PRIMARY KEY (endpoint, box_scene_id, box_tag_id),
  FOREIGN KEY (endpoint, box_scene_id)
    REFERENCES scenes(endpoint, box_scene_id) ON DELETE CASCADE
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS scene_tags_by_tag
  ON scene_tags(endpoint, box_tag_id);

CREATE TABLE IF NOT EXISTS box_performers (
  endpoint TEXT NOT NULL,
  box_performer_id TEXT NOT NULL,
  name TEXT,
  image TEXT,
  gender TEXT,
  birth_date TEXT,
  country TEXT,
  aliases_json TEXT,
  updated_at INTEGER,
  -- The performer page's extra fields, as the source returned them.
  profile_json TEXT NOT NULL DEFAULT '',
  profile_at INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (endpoint, box_performer_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS box_studios (
  endpoint TEXT NOT NULL,
  box_studio_id TEXT NOT NULL,
  name TEXT,
  image TEXT,
  -- The studio page's extra fields, as the source returned them.
  profile_json TEXT NOT NULL DEFAULT '',
  profile_at INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (endpoint, box_studio_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS box_tags (
  endpoint TEXT NOT NULL,
  box_tag_id TEXT NOT NULL,
  name TEXT,
  -- The tag page's extra fields, as the source returned them.
  profile_json TEXT NOT NULL DEFAULT '',
  profile_at INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (endpoint, box_tag_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS box_requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at INTEGER NOT NULL,
  endpoint TEXT NOT NULL,
  op TEXT NOT NULL DEFAULT '',
  caller TEXT NOT NULL DEFAULT '',
  attempt INTEGER NOT NULL DEFAULT 1,
  wait_ms INTEGER NOT NULL DEFAULT 0,
  retry_wait_ms INTEGER NOT NULL DEFAULT 0,
  duration_ms INTEGER NOT NULL DEFAULT 0,
  status INTEGER NOT NULL DEFAULT 0,
  outcome TEXT NOT NULL DEFAULT 'ok',
  bytes INTEGER NOT NULL DEFAULT 0,
  page INTEGER,
  per_page INTEGER,
  returned INTEGER,
  total INTEGER,
  error TEXT NOT NULL DEFAULT '',
  vars TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS box_requests_at ON box_requests(at);
CREATE INDEX IF NOT EXISTS box_requests_by_endpoint
  ON box_requests(endpoint, at);
CREATE INDEX IF NOT EXISTS box_requests_by_op ON box_requests(op, at);

CREATE TABLE IF NOT EXISTS image_files (
  source_url TEXT PRIMARY KEY,
  rel_path TEXT NOT NULL DEFAULT '',
  content_type TEXT NOT NULL DEFAULT '',
  bytes INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ok',
  fetched_at INTEGER NOT NULL DEFAULT 0,
  accessed_at INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS shot_files (
  source_url TEXT PRIMARY KEY,
  rel_path TEXT NOT NULL DEFAULT '',
  content_type TEXT NOT NULL DEFAULT '',
  bytes INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ok',
  fetched_at INTEGER NOT NULL DEFAULT 0,
  accessed_at INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS trailer_files (
  source_url TEXT PRIMARY KEY,
  rel_path TEXT NOT NULL DEFAULT '',
  bytes INTEGER NOT NULL DEFAULT 0,
  total_bytes INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ok',
  error TEXT NOT NULL DEFAULT '',
  fetched_at INTEGER NOT NULL DEFAULT 0,
  accessed_at INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;

-- One row per scene the reader pushed to a downloader. `scene_key` is the
-- catalog's own key (`<endpoint>:<box scene id>`), so the row is found by the
-- same identity the rest of the store uses. `status` is the mapped state
-- (`downloading`, `done`, `importing`, `imported`, `error`, `untracked`,
-- `unknown`), and `state` keeps the provider's raw word for diagnosis.
-- The hand-off from a caller outside a Stash job to the one-request task it
-- submits. `data`/`error` are JSON, and the caller reads and deletes the row.
CREATE TABLE IF NOT EXISTS request_results (
  request_id TEXT PRIMARY KEY,
  created_at INTEGER NOT NULL,
  data TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT ''
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS request_results_at ON request_results(created_at);

-- The next moment a request may go to a source. A routed request is executed
-- by a fresh task process, so the in-process clock cannot space it. The
-- caller reserves its slot here first.
CREATE TABLE IF NOT EXISTS request_pacer (
  endpoint TEXT PRIMARY KEY,
  next_at INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS search_windows (
  endpoint TEXT NOT NULL,
  term TEXT NOT NULL,
  total INTEGER NOT NULL DEFAULT 0,
  at INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (endpoint, term)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS search_window_rows (
  endpoint TEXT NOT NULL,
  term TEXT NOT NULL,
  box_scene_id TEXT NOT NULL,
  rank INTEGER NOT NULL,
  PRIMARY KEY (endpoint, term, box_scene_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS search_window_rows_rank
  ON search_window_rows(endpoint, term, rank);

CREATE TABLE IF NOT EXISTS downloads (
  scene_key TEXT PRIMARY KEY,
  provider TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  save_path TEXT NOT NULL DEFAULT '',
  torrent_hash TEXT NOT NULL DEFAULT '',
  torrent_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'untracked',
  state TEXT NOT NULL DEFAULT '',
  progress REAL NOT NULL DEFAULT 0,
  dlspeed INTEGER NOT NULL DEFAULT 0,
  eta INTEGER NOT NULL DEFAULT 0,
  content_path TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  warnings TEXT NOT NULL DEFAULT '[]',
  added_at INTEGER NOT NULL DEFAULT 0,
  checked_at INTEGER NOT NULL DEFAULT 0,
  completed_at INTEGER NOT NULL DEFAULT 0,
  imported_at INTEGER NOT NULL DEFAULT 0,
  local_id TEXT NOT NULL DEFAULT '',
  profile TEXT NOT NULL DEFAULT '',
  path_from TEXT NOT NULL DEFAULT '',
  path_to TEXT NOT NULL DEFAULT '',
  group_id TEXT NOT NULL DEFAULT '',
  group_name TEXT NOT NULL DEFAULT '',
  tag_ids TEXT NOT NULL DEFAULT '[]',
  claim_tag TEXT NOT NULL DEFAULT '',
  import_enabled INTEGER NOT NULL DEFAULT 1,
  external_id TEXT NOT NULL DEFAULT '',
  queue_id TEXT NOT NULL DEFAULT '',
  command_id TEXT NOT NULL DEFAULT '',
  track_upgrades INTEGER NOT NULL DEFAULT 0,
  upgraded_at INTEGER NOT NULL DEFAULT 0,
  quality TEXT NOT NULL DEFAULT '',
  indexer TEXT NOT NULL DEFAULT '',
  indexer_type TEXT NOT NULL DEFAULT '',
  external_path TEXT NOT NULL DEFAULT '',
  external_size INTEGER NOT NULL DEFAULT 0,
  import_file TEXT NOT NULL DEFAULT '',
  metadata_at INTEGER NOT NULL DEFAULT 0,
  generate_at INTEGER NOT NULL DEFAULT 0,
  scan_job_id TEXT NOT NULL DEFAULT ''
) WITHOUT ROWID;
"""


# The repair gate reads its expected object names from the DDL, so a table or
# index added to `_SCHEMA` is the only edit it takes. `_create` makes both
# kinds; checking only tables would leave a missing index behind the
# lock-free fast path forever.
_TABLES = tuple(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", _SCHEMA))
_INDEXES = tuple(re.findall(r"CREATE INDEX IF NOT EXISTS (\w+)", _SCHEMA))


def _drop_tables(conn):
    for table in _TABLES:
        conn.execute("DROP TABLE IF EXISTS {}".format(table))


def _create(conn):
    """Run the target DDL, one statement at a time.

    `executescript` commits the open transaction before it runs and after it
    ends, which would leave a racing process able to drop the tables between
    our writes. Every statement here runs inside the caller's transaction
    instead, so an upgrade is all-or-nothing.
    """
    for statement in _SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)


def _present(conn):
    """The table and index names the file currently holds."""
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type IN ('table', 'index')"
        )
    }


def complete(conn):
    """True when every table and index the target schema names is there.

    A process killed mid-upgrade, or a second process that dropped an object
    while the first was creating it, can leave `user_version` at the current
    value with objects missing. The check repairs that instead of failing
    every read with "no such table".
    """
    names = _present(conn)
    return set(_TABLES).issubset(names) and set(_INDEXES).issubset(names)


def tables_complete(conn):
    """Whether every table is there, indexes aside.

    The backup probe accepts a snapshot a restore can complete: `ensure_schema`
    recreates a missing index, while a missing table would come back empty.
    """
    return set(_TABLES).issubset(_present(conn))


def reset(conn):
    """Drop every table and recreate the current schema (`db.clear all`).

    The caller holds `db_lock`; this function owns the one transaction that
    makes the drop-and-create atomic.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        _drop_tables(conn)
        _create(conn)
        conn.execute("PRAGMA user_version = {}".format(SCHEMA_VERSION))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return SCHEMA_VERSION


def _migrate_data(conn, version):
    """Move data written by an older version onto the current baseline."""
    if version == 1:
        conn.execute(
            "UPDATE decisions SET kind='hidden' WHERE kind='ignored'"
        )
        conn.execute(
            """
            WITH elements AS (
                SELECT s.endpoint AS endpoint,
                       json_extract(j.value, '$.id') AS raw_id,
                       COALESCE(
                           json_extract(j.value, '$.name'), ''
                       ) AS raw_name
                FROM scenes s
                CROSS JOIN json_each(s.tags_json) j
                WHERE json_valid(s.tags_json)
            ),
            tag_rows AS (
                SELECT endpoint,
                       lower(trim(raw_id)) AS tag_id,
                       MAX(raw_name) AS name
                FROM elements
                WHERE trim(raw_id) <> ''
                  AND raw_name <> ''
                GROUP BY endpoint, tag_id
            )
            INSERT INTO box_tags(endpoint, box_tag_id, name)
            SELECT endpoint, tag_id, name
            FROM tag_rows
            WHERE true
            ON CONFLICT(endpoint, box_tag_id) DO UPDATE SET
                name = excluded.name
            WHERE box_tags.name IS NULL OR box_tags.name = ''
            """
        )


def ensure_schema(conn):
    """Bring the database to SCHEMA_VERSION and return the version.

    A file already at the current version with every table and index present
    is answered by a lock-free read. Every store op opens through this check,
    and taking the database's single write lock just to look puts a reader
    behind any catalog write for that write's whole duration. Only a file
    missing an object or carrying an older version takes `BEGIN IMMEDIATE`;
    the check is repeated under that lock, so two processes racing a fresh
    file build it once.

    A file this build cannot complete — a create that did not land — is
    refused with `common.schemaIncomplete` rather than rebuilt, because
    dropping `decisions` or `downloads` to make the check pass would lose
    data that cannot be fetched again. A file from a newer plugin is refused
    with `common.schemaTooNew`.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0] or 0
    if version == SCHEMA_VERSION and complete(conn):
        return version
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0] or 0
        if version == SCHEMA_VERSION and complete(conn):
            conn.commit()
            return version
        if version > SCHEMA_VERSION:
            # A file this build does not know is not ours to rebuild: a
            # downgrade after a future schema bump would silently drop the
            # reader's decisions. Stash's own database refuses the same way.
            raise PluginError(
                "common.schemaTooNew",
                version=version,
                supported=SCHEMA_VERSION,
            )
        # A fresh file, an older baseline, or one left half-created: create
        # only what is missing.
        _create(conn)
        if not complete(conn):
            raise PluginError(
                "common.schemaIncomplete",
                version=version,
                supported=SCHEMA_VERSION,
            )
        _migrate_data(conn, version)
        conn.execute("PRAGMA user_version = {}".format(SCHEMA_VERSION))
        conn.commit()
        return SCHEMA_VERSION
    except Exception:
        conn.rollback()
        raise
