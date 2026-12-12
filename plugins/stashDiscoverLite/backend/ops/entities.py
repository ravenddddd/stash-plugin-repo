"""The subscribed/ignored state of the library's entities, and its mirror.

The state is one custom field on a local performer, studio or tag:

    plugin.stashDiscoverLite.state = "subscribed" | "ignored"   (absent: neither)

One field rather than two booleans because the two are exclusive by
definition: pressing "ignore" replaces a subscription, and un-ignoring leaves
nothing behind. Stash's own UI shows custom fields on the detail panel, edits
them in the edit panel and can filter lists by them, which is the point of
keeping the state there rather than in a table only this plugin can see.

The list reads cannot afford to join Stash's database, so the state is copied
into `entity_states` on the reads that need it — the same arrangement as the
ownership mirror (`owned.py`), and refreshed at the same points. A box-only
entity has no local record and therefore no state; the ignore control is not
offered for one (an entity import would be what changes that).

The old boolean field (`...stashDiscoverLite.subscribed`) is not read any more:
the plugin has not been released, so there is no data to migrate, and a state
written by hand
in Stash's edit panel is enough for a test instance.
"""

from ..adapters import stash_db
from ..store.mirrors import entity_states
from . import mirrors

STATE_FIELD = "plugin.stashDiscoverLite.state"
STATES = ("subscribed", "ignored")

# kind -> (entity table, custom-field table, stash-id table, id column)
_KINDS = (
    ("performer", "performers", "performer_custom_fields",
     "performer_stash_ids", "performer_id"),
    ("studio", "studios", "studio_custom_fields",
     "studio_stash_ids", "studio_id"),
    ("tag", "tags", "tag_custom_fields", "tag_stash_ids", "tag_id"),
)


def _rows(conn, path):
    """One row per (source, entity) that carries a state."""
    rows = []
    with stash_db.read_only(conn, path) as source:
        for kind, table, fields, links, id_col in _KINDS:
            sql = (
                "SELECT e.id, e.name, cf.value, l.endpoint, l.stash_id"
                " FROM {source}.{table} e"
                " JOIN {source}.{fields} cf"
                "   ON cf.{id} = e.id AND cf.field = ?"
                " LEFT JOIN {source}.{links} l ON l.{id} = e.id"
            ).format(
                source=source, table=table, fields=fields, links=links,
                id=id_col,
            )
            for local_id, name, value, endpoint, stash_id in conn.execute(
                sql, (STATE_FIELD,)
            ):
                state = str(value or "").strip().lower()
                endpoint = str(endpoint or "").strip().lower()
                box_id = str(stash_id or "").strip().lower()
                # A value Stash's editor let through that is neither state is
                # treated as "no state", not as an error.
                if state not in STATES or not endpoint or not box_id:
                    continue
                rows.append(
                    (endpoint, kind, box_id, state, str(name or "").strip(),
                     str(local_id))
                )
    return rows


def refresh(conn, _payload=None, plugin_dir=None, stash=None):
    """Rebuild `entity_states` from the custom fields in Stash's database."""
    return mirrors.refresh_mirror(
        conn,
        stash,
        "entity-state",
        lambda path: _rows(conn, path),
        lambda rows: entity_states.replace(conn, rows),
    )


def excluded(conn, payload=None, _plugin_dir=None, _stash=None):
    """How many of a performer's stored scenes the ignores take out of a list.

    The catalog read drops a row when any of its performers, its studio or one
    of its tags is ignored (`store/catalog/filters._where`). This counts that loss for
    one performer and splits it by the reason, so a reader can see what an
    ignored tag or studio hides on an entity's page.
    """
    payload = payload if isinstance(payload, dict) else {}
    kind = str(payload.get("kind") or "performer").strip().lower()
    box_id = str(payload.get("box_id") or "").strip().lower()
    endpoint = str(payload.get("endpoint") or "").strip().lower()
    if kind != "performer" or not box_id or not endpoint:
        raise ValueError("excluded needs a performer box id and endpoint")

    base = (
        " FROM scenes s WHERE s.endpoint = ?"
        " AND EXISTS (SELECT 1 FROM scene_performers sp"
        "  WHERE sp.endpoint = s.endpoint"
        "  AND sp.box_scene_id = s.box_scene_id"
        "  AND sp.box_performer_id = ?)"
    )
    ignored_performer = (
        " EXISTS (SELECT 1 FROM scene_performers spx"
        "  JOIN entity_states i ON i.endpoint = spx.endpoint"
        "   AND i.kind = 'performer' AND i.box_id = spx.box_performer_id"
        "  WHERE spx.endpoint = s.endpoint"
        "  AND spx.box_scene_id = s.box_scene_id AND i.state = 'ignored')"
    )
    ignored_studio = (
        " EXISTS (SELECT 1 FROM entity_states i"
        "  WHERE i.endpoint = s.endpoint AND i.kind = 'studio'"
        "  AND i.box_id = s.studio_id AND i.state = 'ignored')"
    )
    ignored_tag = (
        " EXISTS (SELECT 1 FROM scene_tags stx"
        "  JOIN entity_states i ON i.endpoint = stx.endpoint"
        "   AND i.kind = 'tag' AND i.box_id = stx.box_tag_id"
        "  WHERE stx.endpoint = s.endpoint"
        "  AND stx.box_scene_id = s.box_scene_id AND i.state = 'ignored')"
    )

    def count(where):
        sql = "SELECT COUNT(*)" + base + where
        return int(conn.execute(sql, (endpoint, box_id)).fetchone()[0] or 0)

    return {
        "endpoint": endpoint,
        "kind": kind,
        "box_id": box_id,
        "stored": count(""),
        "excluded": count(
            " AND ("
            + " OR ".join((ignored_performer, ignored_studio, ignored_tag))
            + ")"
        ),
        "byPerformer": count(" AND " + ignored_performer),
        "byStudio": count(" AND " + ignored_studio),
        "byTag": count(" AND " + ignored_tag),
    }


def list_states(conn, payload=None, plugin_dir=None, stash=None):
    """The states on record, refreshed first when Stash can be read.

    The refresh is the same one a list read runs: the settings page wants the
    current answer, not the last read's.
    """
    payload = payload if isinstance(payload, dict) else {}
    if stash is not None:
        refresh(conn, payload, plugin_dir, stash=stash)
    kind = str(payload.get("kind") or "").strip().lower()
    return {"entities": entity_states.listing(conn, kind or None)}
