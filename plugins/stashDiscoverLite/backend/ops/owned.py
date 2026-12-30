"""The library's ownership mirror, read from Stash's own SQLite file.

"Missing" is answered from `owned_keys`; that table is a copy of the
`scene_stash_ids` rows in Stash's database, restricted to the sources the
plugin is configured with. The other half of the same question — how many of
one performer's (or studio's, or tag's) scenes the library owns on that source
— is answered by `count` below, from the same Stash tables and by the same
process. There is no second implementation in the browser, which is what made
the tab's number and the list's "missing" rows able to disagree.

Stash exposes its database path through GraphQL
(`configuration.general.databasePath`), and a plugin process runs beside it on
the same host, so both reads happen with a read-only ATTACH instead of paging
the GraphQL API.

The attach is read-only by construction (`mode=ro`) and only SELECTs run
against it. If a read cannot happen — no path, no permission, a Stash upgrade
that renames a table — the error is logged and, for the mirror, the previous
copy is left as it was: a page still answers, and the next read retries. The
answer says whether the attempt worked (`refreshed`/`ok`, `detail`), so callers
can mark what they show as possibly stale.
"""

from ..adapters import stash_db
from ..core import log
from ..core.errors import PluginError
from ..services.source import sources
from ..store import db, fields, sync_state
from ..store.mirrors import owned as mirror
from . import mirrors

# Stash's own tables. An entity's stash ids live in its own link table
# (`performer_stash_ids` since schema 14, `tag_stash_ids` since 74), not in a
# column on the entity row: the columns this used to read were removed
# upstream, and the resulting SQL error is what made every tab fall back to
# "the rows this read answered". The entity link is matched on both its
# endpoint and its id — two sources may carry the same uuid for different
# entities, and only the configured endpoints count here.
_COUNT_QUERIES = {
    "performer": """
        SELECT COUNT(DISTINCT ssi.scene_id)
        FROM {src}.scene_stash_ids ssi
        JOIN {src}.performers_scenes ps
          ON ps.scene_id = ssi.scene_id
        JOIN {src}.performer_stash_ids l
          ON l.performer_id = ps.performer_id
        WHERE lower(ssi.endpoint) IN ({marks})
          AND lower(l.endpoint) IN ({marks})
          AND lower(l.stash_id) IN ({idmarks})
    """,
    "studio": """
        SELECT COUNT(DISTINCT ssi.scene_id)
        FROM {src}.scene_stash_ids ssi
        JOIN {src}.scenes s
          ON s.id = ssi.scene_id
        JOIN {src}.studio_stash_ids l
          ON l.studio_id = s.studio_id
        WHERE lower(ssi.endpoint) IN ({marks})
          AND lower(l.endpoint) IN ({marks})
          AND lower(l.stash_id) IN ({idmarks})
    """,
    "tag": """
        SELECT COUNT(DISTINCT ssi.scene_id)
        FROM {src}.scene_stash_ids ssi
        JOIN {src}.scenes_tags stt
          ON stt.scene_id = ssi.scene_id
        JOIN {src}.tag_stash_ids l
          ON l.tag_id = stt.tag_id
        WHERE lower(ssi.endpoint) IN ({marks})
          AND lower(l.endpoint) IN ({marks})
          AND lower(l.stash_id) IN ({idmarks})
    """,
}


def _endpoints(payload, stash):
    """The configured sources, or an empty list when none can be read."""
    try:
        return sorted(sources.boxes_from(payload, stash))
    except (ValueError, PluginError):
        return []


def _read_links(conn, path, endpoints):
    """`(key, local scene id)` for the configured endpoints, from Stash's DB.

    A box scene can be linked by more than one local scene (a duplicate
    import). The cover must not flip between them from one refresh to the next,
    so the rows are ordered and the lowest scene id wins; an unlinked row has no
    scene to draw and is skipped.
    """
    marks = ",".join("?" * len(endpoints))
    with stash_db.read_only(conn, path) as source:
        rows = conn.execute(
            """
            SELECT DISTINCT lower(endpoint),
                            lower(stash_id),
                            scene_id
            FROM {}.scene_stash_ids
            WHERE lower(endpoint) IN ({})
              AND stash_id IS NOT NULL
              AND stash_id <> ''
              AND scene_id IS NOT NULL
            ORDER BY lower(endpoint), lower(stash_id), scene_id
            """.format(source, marks),
            endpoints,
        ).fetchall()
    links = {}
    for endpoint, stash_id, scene_id in rows:
        if not endpoint or not stash_id:
            continue
        links.setdefault(
            fields.stash_key(endpoint, stash_id), str(scene_id or "")
        )
    return links


def _entity_of(payload):
    """`(kind, box ids)` the read was asked to count, or `("", [])`."""
    spec = payload.get("owned_entity")
    if not isinstance(spec, dict):
        return "", []
    kind = str(spec.get("kind") or "").strip().lower()
    raw = spec.get("box_ids")
    if not isinstance(raw, list):
        raw = [spec.get("box_id")]
    ids = [
        str(item or "").strip().lower()
        for item in raw
        if str(item or "").strip()
    ]
    if kind not in _COUNT_QUERIES or not ids:
        return "", []
    return kind, ids


def _count_owned(conn, path, endpoints, kind, box_ids):
    """One entity's owned-scene count, in its own attach.

    `{marks}` appears twice in each query — the scene link and the entity link
    are both restricted to the configured endpoints — so the parameters carry
    the endpoint list twice before the entity's ids.
    """
    if not kind or not box_ids:
        return 0
    marks = ",".join("?" * len(endpoints))
    id_marks = ",".join("?" * len(box_ids))
    with stash_db.read_only(conn, path) as source:
        row = conn.execute(
            _COUNT_QUERIES[kind].format(
                src=source, marks=marks, idmarks=id_marks
            ),
            [*endpoints, *endpoints, *box_ids],
        ).fetchone()
    return int(row[0]) if row else 0


def refresh(conn, payload=None, _plugin_dir=None, stash=None):
    """Rebuild the mirror from Stash's scene links.

    When the payload names an entity (`owned_entity`), its owned-scene count
    rides along: one read of Stash's database answers both the list's "missing"
    filter and the tab's "already in the library" number, so the two cannot
    answer from different moments.

    Returns `{refreshed, changed, count, detail, at, owned_count}`. `changed`
    is true when the mirror actually moved; `detail` says why a failed attempt
    failed, so a caller can report it without reading the log.

    The mirror and the entity count are separate reads of the same attach, and
    they are reported separately: a count that fails (a Stash upgrade renames
    a table) leaves `refreshed` false for the number the tab shows, but the
    mirror — which every "missing" list is filtered through — is still
    refreshed. Before this split, one bad SELECT left both stale.

    The link scan is skipped when Stash's database carries the stamp recorded
    with the last successful refresh over the same configured sources; the
    entity count is still read for this call. A skipped refresh answers as
    refreshed (the mirror matches the database) with `changed` false and `at`
    as the time it actually ran.
    """
    payload = payload if isinstance(payload, dict) else {}
    now = db.now_ms()
    kind, box_ids = _entity_of(payload)
    if stash is None:
        return _outcome(now, detail="no Stash connection")
    endpoints = _endpoints(payload, stash)
    if not endpoints:
        # No source is configured: there is nothing to own and the previous
        # mirror cannot match anything either. Leave it for the next pass.
        return _outcome(now, detail="no stash-box source is configured")
    outcome = mirrors.refresh_gated(
        conn,
        stash,
        "ownership",
        sync_state.MIRROR_OWNED,
        lambda path: _read_links(conn, path, endpoints),
        lambda keys: mirror.refresh_owned(conn, keys),
        sources=endpoints,
    )
    if not outcome["refreshed"]:
        return _outcome(outcome["at"], detail=outcome["detail"])
    try:
        owned_count = _count_owned(
            conn, outcome["path"], endpoints, kind, box_ids
        )
    except Exception as error:  # noqa: BLE001 - the mirror stands regardless
        log.warn("owned count failed: {}".format(error))
        return {
            **_outcome(outcome["at"], detail=str(error)),
            "count": outcome["count"],
            "changed": outcome["changed"],
        }
    return {
        "refreshed": True,
        "changed": outcome["changed"],
        "count": outcome["count"],
        "detail": "",
        "at": outcome["at"],
        "owned_count": owned_count,
    }


def _outcome(at, detail):
    return {
        "refreshed": False,
        "changed": False,
        "count": 0,
        "detail": detail,
        "at": at,
        "owned_count": 0,
    }
