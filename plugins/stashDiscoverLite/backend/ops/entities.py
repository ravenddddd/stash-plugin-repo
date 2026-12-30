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
from ..store import sync_state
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
            sql = """
                SELECT e.id,
                       e.name,
                       cf.value,
                       l.endpoint,
                       l.stash_id
                FROM {source}.{table} e
                JOIN {source}.{fields} cf
                  ON cf.{id} = e.id AND cf.field = ?
                LEFT JOIN {source}.{links} l
                  ON l.{id} = e.id
            """.format(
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
        sync_state.MIRROR_ENTITIES,
        lambda path: _rows(conn, path),
        lambda rows: entity_states.replace(conn, rows),
    )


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
