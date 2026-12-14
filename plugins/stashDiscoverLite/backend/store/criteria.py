"""The filter dialog's criteria, as SQL over the catalog.

The dialog is a port of Stash's list filter, so its request is Stash's own
shape: one entry per criterion, keyed by type, each carrying a `modifier` and
a `value` (plus `value2` for a range and `excludes` for an entity list). This
module is the other half of that contract — the place that decides what each
modifier means on `scenes`.

Two rules make the translation honest:

* Only the criteria the scene row actually holds are here. Stash offers about
  fifty; they read file paths, markers, ratings and play history, and a
  criterion this store cannot answer would be a filter that silently matches
  everything.
* A comparison follows Stash's own SQL. `NOT_EQUALS` and `EXCLUDES` drop NULL
  rows there, and they drop them here too — `IS_NULL` is the modifier that
  asks for them.

The caller owns the aliases: every clause names the scene row through
`scene`/`endpoint`/`scene_id` expressions, because the catalog read calls the
table `s` and the ranking read calls it `t`.
"""

from .sql import in_clause

TEXT_FIELDS = {
    "title": "s.title",
    "code": "s.code",
    "details": "s.details",
    "director": "s.director",
}

DATE_FIELDS = {
    "date": "s.release_date",
    "production_date": "s.production_date",
}

NUMBER_FIELDS = {
    "duration": "s.duration",
}

LINK_FIELDS = {
    "performers": ("scene_performers", "box_performer_id"),
    "tags": ("scene_tags", "box_tag_id"),
}

_ARITHMETIC = {
    "EQUALS": "=",
    "NOT_EQUALS": "<>",
    "GREATER_THAN": ">",
    "LESS_THAN": "<",
}


def _like(term):
    """A `LIKE` pattern that matches the term literally."""
    escaped = (
        term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return "%" + escaped + "%"


def _text_clause(column, entry):
    modifier = str(entry.get("modifier") or "EQUALS").upper()
    value = entry.get("value")
    value = "" if value is None else str(value)

    if modifier == "IS_NULL":
        return "({0} IS NULL OR {0} = '')".format(column), []
    if modifier == "NOT_NULL":
        return "({0} IS NOT NULL AND {0} <> '')".format(column), []

    if modifier in ("EQUALS", "NOT_EQUALS"):
        return "{0} {1} ?".format(column, _ARITHMETIC[modifier]), [value]
    if modifier == "INCLUDES":
        return "{0} LIKE ? ESCAPE '\\'".format(column), [_like(value)]
    if modifier == "EXCLUDES":
        return "{0} NOT LIKE ? ESCAPE '\\'".format(column), [_like(value)]
    if modifier == "MATCHES_REGEX":
        return "{0} REGEXP ?".format(column), [value]
    if modifier == "NOT_MATCHES_REGEX":
        return "{0} NOT REGEXP ?".format(column), [value]
    # An unknown modifier matches everything rather than inventing a filter.
    return "1", []


def _date_clause(column, entry):
    modifier = str(entry.get("modifier") or "EQUALS").upper()
    value = str(entry.get("value") or "").strip()
    value2 = str(entry.get("value2") or "").strip()

    if modifier == "IS_NULL":
        return "({0} IS NULL OR {0} = '')".format(column), []
    if modifier == "NOT_NULL":
        return "({0} IS NOT NULL AND {0} <> '')".format(column), []

    if modifier in _ARITHMETIC:
        return "{0} {1} ?".format(column, _ARITHMETIC[modifier]), [value]
    if modifier in ("BETWEEN", "NOT_BETWEEN"):
        keyword = "BETWEEN" if modifier == "BETWEEN" else "NOT BETWEEN"
        return "{0} {1} ? AND ?".format(column, keyword), [value, value2]
    return "1", []


def _number_clause(column, entry):
    """A numeric criterion over a NOT NULL column; zero means no value."""
    modifier = str(entry.get("modifier") or "EQUALS").upper()
    value = entry.get("value")
    value2 = entry.get("value2")

    if modifier == "IS_NULL":
        # `duration` stores an unknown length as 0 and `tag_count` is a
        # COUNT(*), so zero is "no value".
        return "{0} = 0".format(column), []
    if modifier == "NOT_NULL":
        return "{0} <> 0".format(column), []

    if modifier in _ARITHMETIC:
        return "{0} {1} ?".format(column, _ARITHMETIC[modifier]), [value]
    if modifier in ("BETWEEN", "NOT_BETWEEN"):
        keyword = "BETWEEN" if modifier == "BETWEEN" else "NOT BETWEEN"
        return "{0} {1} ? AND ?".format(column, keyword), [value, value2]
    return "1", []


def _groups(values):
    """Each criterion item as the ids it names.

    A merged local entity is one item carrying all its box ids, joined by
    commas; a single-id item is a group of one. Within a group any id matches
    (the scene carries the same local entity); across groups the modifier
    applies.
    """
    groups = []
    for raw in values:
        ids = []
        for part in str(raw or "").split(","):
            value = part.strip().lower()
            if value and value not in ids:
                ids.append(value)
        if ids:
            groups.append(ids)
    return groups


def _flat(groups):
    return [value for group in groups for value in group]


def _link_clause(table, column, entry, endpoint, scene_id):
    """One entity list: what the scene must (or must not) carry."""
    modifier = str(entry.get("modifier") or "INCLUDES").upper()
    groups = _groups(entry.get("value") or [])
    exclude_groups = _groups(entry.get("excludes") or [])

    where = (
        "x.endpoint = {endpoint} AND x.box_scene_id = {scene_id}".format(
            endpoint=endpoint, scene_id=scene_id
        )
    )

    def exists(condition):
        return (
            "EXISTS (SELECT 1 FROM {table} x WHERE {where}".format(
                table=table, where=where
            )
            + condition
            + ")"
        )

    def count(condition):
        return (
            "(SELECT COUNT(DISTINCT x.{column}) FROM {table} x"
            " WHERE {where}".format(
                column=column, table=table, where=where
            )
            + condition
            + ")"
        )

    if modifier == "IS_NULL":
        return "NOT " + exists(""), []
    if modifier == "NOT_NULL":
        return exists(""), []

    parts = []
    params = []

    if groups:
        if modifier in ("INCLUDES_ALL", "EQUALS"):
            # "All of these": every selected entity is present, and one
            # merged local entity matches on any of its box ids.
            for group in groups:
                sql, args = in_clause("x." + column, group)
                parts.append(exists(" AND " + sql))
                params.extend(args)
            if modifier == "EQUALS":
                # "Only these": nothing beyond the selected entities' ids.
                others = _flat(groups)
                sql, args = in_clause("x." + column, others, negate=True)
                parts.append(count(" AND " + sql) + " = 0")
                params.extend(args)
        else:
            flat = _flat(groups)
            sql, args = in_clause("x." + column, flat)
            if modifier == "EXCLUDES":
                parts.append("NOT " + exists(" AND " + sql))
            else:
                parts.append(exists(" AND " + sql))
            params.extend(args)

    if exclude_groups and modifier in ("INCLUDES", "INCLUDES_ALL", "EQUALS"):
        # An excluded entity is excluded through any of its box ids.
        for group in exclude_groups:
            sql, args = in_clause("x." + column, group)
            parts.append("NOT " + exists(" AND " + sql))
            params.extend(args)

    if not parts:
        return "1", []
    return "(" + " AND ".join(parts) + ")", params


def _studio_clause(column, entry):
    """A scene has one studio, so the list criteria collapse to membership."""
    modifier = str(entry.get("modifier") or "INCLUDES").upper()
    # A merged local studio is one item naming all its box ids; any of them
    # is the same studio.
    items = _flat(_groups(entry.get("value") or []))
    excludes = _flat(_groups(entry.get("excludes") or []))

    if modifier == "IS_NULL":
        return "({0} IS NULL OR {0} = '')".format(column), []
    if modifier == "NOT_NULL":
        return "({0} IS NOT NULL AND {0} <> '')".format(column), []

    clauses = []
    params = []
    if items:
        clause, args = in_clause(
            column, items, negate=(modifier == "EXCLUDES")
        )
        if modifier == "EXCLUDES":
            # "Not this studio" keeps a scene that names no studio at all.
            clauses.append("({0} IS NULL OR {1})".format(column, clause))
        else:
            clauses.append(clause)
        params.extend(args)

    if excludes and modifier in ("INCLUDES", "INCLUDES_ALL", "EQUALS"):
        clause, args = in_clause(column, excludes, negate=True)
        clauses.append("({0} IS NULL OR {1})".format(column, clause))
        params.extend(args)

    if not clauses:
        return "1", []
    return "(" + " AND ".join(clauses) + ")", params


def _url_clause(entry):
    """The URL list is stored as JSON text; a substring is the honest match."""
    modifier = str(entry.get("modifier") or "INCLUDES").upper()
    value = str(entry.get("value") or "")
    if modifier == "IS_NULL":
        return "(s.urls_json IS NULL OR s.urls_json = '' OR s.urls_json = '[]')", []
    if modifier == "NOT_NULL":
        return (
            "(s.urls_json IS NOT NULL AND s.urls_json <> ''"
            " AND s.urls_json <> '[]')"
        ), []
    if modifier in ("EXCLUDES", "NOT_EQUALS"):
        return "s.urls_json NOT LIKE ? ESCAPE '\\'", [_like(value)]
    return "s.urls_json LIKE ? ESCAPE '\\'", [_like(value)]


def clauses(criteria, endpoint="s.endpoint", scene_id="s.box_scene_id"):
    """Every criterion in the request as `(sql, params)`, joined with AND."""
    if not isinstance(criteria, dict):
        return [], []

    parts = []
    params = []

    for name, entry in criteria.items():
        if not isinstance(entry, dict):
            continue

        if name in TEXT_FIELDS:
            sql, args = _text_clause(TEXT_FIELDS[name], entry)
        elif name == "url":
            sql, args = _url_clause(entry)
        elif name in DATE_FIELDS:
            sql, args = _date_clause(DATE_FIELDS[name], entry)
        elif name in NUMBER_FIELDS:
            sql, args = _number_clause(NUMBER_FIELDS[name], entry)
        elif name == "tag_count":
            sql, args = _number_clause(
                "(SELECT COUNT(*) FROM scene_tags c"
                " WHERE c.endpoint = " + endpoint
                + " AND c.box_scene_id = " + scene_id + ")", entry
            )
        elif name in LINK_FIELDS:
            table, column = LINK_FIELDS[name]
            sql, args = _link_clause(table, column, entry, endpoint, scene_id)
        elif name == "studios":
            sql, args = _studio_clause("s.studio_id", entry)
        elif name == "library":
            sql, args = _library_clause(entry)
        else:
            # A criterion this version does not know: the frontend already
            # leaves it out of the request, and ignoring it here is the same
            # answer for a request written by another version.
            continue

        parts.append(sql)
        params.extend(args)

    return parts, params


def _library_values(entry):
    """The halves a library criterion names; empty is both."""
    value = entry.get("value")
    if isinstance(value, list):
        return [str(item) for item in value if str(item or "").strip()]
    text = str(value or "").strip()
    return [text] if text else []


def _library_clause(entry):
    owned = "EXISTS (SELECT 1 FROM owned_keys o WHERE o.key = s.stash_key)"
    missing = "NOT " + owned
    values = _library_values(entry)
    if values == ["owned"]:
        return owned, []
    if values == ["missing"]:
        return missing, []
    # Both halves, or neither picked: no filter.
    return "1", []


def owned_requested(criteria):
    """Whether the request asks about the library halves, which the mirror
    must know. A library criterion names at least one half; an include-owned
    flag asks for both from the other side (see `ops/store.py`)."""
    if not isinstance(criteria, dict):
        return False
    entry = criteria.get("library")
    if not isinstance(entry, dict):
        return False
    return bool(_library_values(entry))

RELEASE_STATES = ("released", "upcoming")
DECISION_STATES = ("normal", "wanted", "ignored")
# The criteria that describe how a list is read rather than what it holds:
# the server answers them while it fills a page, so they never make a read a
# stored-only one, and they are not passed to `clauses` (which says what a
# row must match).
LIST_OWN_CRITERIA = ("released", "scene_state", "cache")


def values(entry):
    """The values a multi-value criterion holds, lower-cased."""
    if not isinstance(entry, dict):
        return []
    value = entry.get("value")
    raw = value if isinstance(value, list) else [value]
    return [
        str(item).strip().lower()
        for item in raw
        if str(item or "").strip()
    ]


def release_states(payload):
    """The release window a read asks for, from its list or its criterion."""
    payload = payload if isinstance(payload, dict) else {}
    explicit = payload.get("release_states")
    if isinstance(explicit, list):
        states = explicit
    else:
        criteria = payload.get("criteria")
        states = (
            values(criteria.get("released"))
            if isinstance(criteria, dict)
            else []
        )
    return [
        state
        for state in (str(item).strip().lower() for item in states)
        if state in RELEASE_STATES
    ]


def decision_states(payload):
    """The scene states a read asks for, from its list or its criterion.

    A read that names none has no state filter: every decision shows, ignored
    included. That is what a list the reader cleared sends — the lists
    otherwise seed their own set — so the fallback has to be the widest one,
    not the old "normal plus wanted" that kept ignored scenes hidden.
    """
    payload = payload if isinstance(payload, dict) else {}
    explicit = payload.get("decision_states")
    if isinstance(explicit, list):
        states = explicit
    else:
        criteria = payload.get("criteria")
        states = (
            values(criteria.get("scene_state"))
            if isinstance(criteria, dict)
            else []
        )
    named = [
        state
        for state in (str(item).strip().lower() for item in states)
        if state in DECISION_STATES
    ]
    return named or list(DECISION_STATES)


def read_cached_only(criteria):
    """Whether the criteria say "read the stored rows only"."""
    if not isinstance(criteria, dict):
        return False
    return "cached" in values(criteria.get("cache"))


def _library_forces_cache(entry):
    """Whether the library criterion is a local question.

    The missing half is answered while the server fills a source page (it
    reads the ownership mirror before selecting rows), so it must not turn the
    read into a stored-rows one. Asking for the owned half — or for both — is
    a filter over stored rows. This mirrors the frontend's
    `filterNeedsCache`, which always had the case; without it every list that
    hides owned rows (the default) answered from the store and never
    refreshed.
    """
    return values(entry) != ["missing"]


def forces_cache(criteria):
    """Whether a criterion is a local filter over stored rows."""
    if not isinstance(criteria, dict):
        return False
    for name, entry in criteria.items():
        if not isinstance(entry, dict):
            continue
        if name == "library":
            if _library_forces_cache(entry):
                return True
            continue
        if name not in LIST_OWN_CRITERIA:
            return True
    return False


def decision_clause(states, key="s.stash_key"):
    """The CASE that matches a requested state set, or "" for no filter.

    `states` are the decision states (normal, wanted, ignored); a complete
    set is no filter at all. The caller owns the key expression: the catalog
    reads `s.stash_key`, the ranking builds its own lowercased key.
    """
    allowed = [state for state in states if state in DECISION_STATES]
    if not allowed or set(allowed) == set(DECISION_STATES):
        return "", []
    marks = ",".join("?" for _ in allowed)
    return (
        "CASE WHEN EXISTS (SELECT 1 FROM decisions d"
        " WHERE d.key = " + key + " AND d.kind = 'wanted')"
        " THEN 'wanted'"
        " WHEN EXISTS (SELECT 1 FROM decisions d"
        " WHERE d.key = " + key + " AND d.kind = 'ignored')"
        " THEN 'ignored' ELSE 'normal' END IN (" + marks + ")"
    ), list(allowed)
