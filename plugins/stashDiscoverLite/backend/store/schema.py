"""The database schema.

`_SCHEMA` is the schema as it is, not a history of it, so `ensure_schema`
builds a fresh file from it, repairs one left half-created at the current
version, and refuses a file whose version this build does not know.

After 1.0.0 the schema changes at most once per public release, folded in
before it. Rebuildable data (the catalog, stream state, the media ledgers) is
not promised compatibility; user data — decisions, the custom fields in Stash,
the settings — moves forward and is never dropped.

Only the two link tables carry foreign keys. Every other table either outlives
the catalog row it names (decisions, downloads, the media ledgers) or is
written before that row exists (the entity caches, a search window), so a
cascade would delete data that must survive a catalog clear.
"""

from ..core.errors import PluginError

SCHEMA_VERSION = 1

_TABLES = (
    "scenes",
    "trend",
    "owned_keys",
    "decisions",
    "sync_state",
    "sync_summary",
    "source_caps",
    "stream_state",
    "scene_performers",
    "scene_tags",
    "box_performers",
    "box_studios",
    "box_tags",
    "box_requests",
    "image_files",
    "shot_files",
    "trailer_files",
    "entity_states",
    "performer_links",
    "downloads",
    "request_results",
    "request_pacer",
    "search_windows",
    "search_window_rows",
)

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


def _complete(conn):
    """True when the target tables are all there.

    A process killed mid-upgrade, or a second process that dropped the tables
    while the first was creating them, can leave `user_version` at the current
    value with a partial schema. The check repairs that instead of failing
    every read with "no such table".
    """
    names = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    return set(_TABLES).issubset(names)


def complete(conn):
    """Whether the file has every table the current schema expects."""
    return _complete(conn)


def reset(conn):
    """Drop every table and recreate the current schema (`debug.reset`)."""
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


def ensure_schema(conn):
    """Bring the database to SCHEMA_VERSION and return the version.

    The check-and-build runs under one `BEGIN IMMEDIATE`: several plugin
    processes (an operation, a task, the heartbeat) start at once, and without
    the write lock one of them can drop the tables another just created.

    `SCHEMA_VERSION` is the public baseline and `_SCHEMA` is the whole schema,
    so a fresh file — or one carrying any other version — is built from it.
    The release's one-off reset script moves a development database onto the
    baseline by stamping `user_version = 1`, which is what lets it keep the
    reader's decisions and catalog rows.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0] or 0
        if version == SCHEMA_VERSION and _complete(conn):
            conn.commit()
            return version
        if version not in (0, SCHEMA_VERSION):
            # A file this build does not know is not ours to rebuild: a
            # downgrade after a future schema bump would silently drop the
            # reader's decisions. Stash's own database refuses the same way.
            raise PluginError(
                "common.schemaTooNew",
                version=version,
                supported=SCHEMA_VERSION,
            )
        # A fresh file, or one left half-created at the current version.
        _drop_tables(conn)
        _create(conn)
        conn.execute("PRAGMA user_version = {}".format(SCHEMA_VERSION))
        conn.commit()
        return SCHEMA_VERSION
    except Exception:
        conn.rollback()
        raise
