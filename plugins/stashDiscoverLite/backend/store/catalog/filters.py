"""The WHERE every catalog read shares.

The view reads, the entity picker and the performer aggregation filter the
same stored rows; this is the one translation from a payload to clauses.
"""

import datetime

from .. import criteria as criteria_filter


def _today():
    return datetime.date.today().isoformat()


def _where(payload):
    """The read filters every view shares (`catalog.scenes`)."""
    clauses = []
    params = []
    endpoint = payload.get("endpoint")
    if isinstance(endpoint, str) and endpoint:
        clauses.append("s.endpoint = ?")
        params.append(endpoint.strip().lower())
    # A window's ids, so a source search's answer can be read — filtered,
    # ordered and paged — by the same store read every other list uses. An
    # empty window matches nothing, not everything.
    scene_ids = payload.get("scene_ids")
    if isinstance(scene_ids, list):
        ids = [str(item).strip() for item in scene_ids if str(item).strip()]
        if ids:
            marks = ",".join("?" for _ in ids)
            clauses.append("s.box_scene_id IN ({})".format(marks))
            params.extend(ids)
        else:
            clauses.append("0")
    performer = payload.get("performer")
    if isinstance(performer, str) and performer:
        clauses.append(
            "EXISTS (SELECT 1 FROM scene_performers sp"
            " WHERE sp.endpoint=s.endpoint"
            " AND sp.box_scene_id=s.box_scene_id"
            " AND sp.box_performer_id=?)"
        )
        params.append(performer.strip().lower())
    studio = payload.get("studio")
    if isinstance(studio, str) and studio:
        clauses.append("s.studio_id = ?")
        params.append(studio.strip().lower())
    # Scenes the target shares with the reader's followed performers: the
    # target is in the scene (the `performer` clause above), and at least one
    # other followed performer is too. The performer page's co-starred tab
    # reads this; the co list aggregates the same pairs.
    co_ids = payload.get("co_performer_ids")
    if isinstance(co_ids, list):
        co = [
            str(item).strip().lower()
            for item in co_ids
            if str(item).strip()
        ]
        target = str(payload.get("performer") or "").strip().lower()
        if co and target:
            marks = ",".join("?" for _ in co)
            clauses.append(
                "EXISTS (SELECT 1 FROM scene_performers spc"
                " WHERE spc.endpoint=s.endpoint"
                " AND spc.box_scene_id=s.box_scene_id"
                " AND spc.box_performer_id IN ({})"
                " AND spc.box_performer_id <> ?)".format(marks)
            )
            params.extend([*co, target])
        else:
            # No followed performer can co-star: the list is empty, not the
            # whole filmography.
            clauses.append("0")
    tag = payload.get("tag")
    if isinstance(tag, str) and tag:
        clauses.append(
            "EXISTS (SELECT 1 FROM scene_tags st"
            " WHERE st.endpoint=s.endpoint"
            " AND st.box_scene_id=s.box_scene_id"
            " AND st.box_tag_id=?)"
        )
        params.append(tag.strip().lower())
    # The reader's own ignores. A subscribed/ignored entity is one custom
    # field on the library record, mirrored into `entity_states` by the read
    # that asked for it (`ops/entities.py`); an ignored column drops the row
    # here, so every list — the entity pages, the tab, the streams — agrees.
    clauses.append(
        "NOT EXISTS (SELECT 1 FROM scene_performers sp"
        " JOIN entity_states i ON i.endpoint = sp.endpoint"
        "  AND i.kind = 'performer' AND i.box_id = sp.box_performer_id"
        " WHERE sp.endpoint = s.endpoint"
        "  AND sp.box_scene_id = s.box_scene_id AND i.state = 'ignored')"
    )
    clauses.append(
        "NOT EXISTS (SELECT 1 FROM entity_states i"
        " WHERE i.endpoint = s.endpoint AND i.kind = 'studio'"
        "  AND i.box_id = s.studio_id AND i.state = 'ignored')"
    )
    clauses.append(
        "NOT EXISTS (SELECT 1 FROM scene_tags st"
        " JOIN entity_states i ON i.endpoint = st.endpoint"
        "  AND i.kind = 'tag' AND i.box_id = st.box_tag_id"
        " WHERE st.endpoint = s.endpoint"
        "  AND st.box_scene_id = s.box_scene_id AND i.state = 'ignored')"
    )
    # The subscription scope: the caller resolved the followed entities into
    # box ids, and a row matches when it has one of the performers, is from one
    # of the studios, or carries one of the tags. Empty lists mean "nothing
    # followed" — no row.
    performer_ids = payload.get("performer_ids")
    studio_ids = payload.get("studio_ids")
    tag_ids = payload.get("tag_ids")
    if (
        isinstance(performer_ids, list)
        or isinstance(studio_ids, list)
        or isinstance(tag_ids, list)
    ):
        parts = []
        args = []
        performers = [
            str(item).strip().lower()
            for item in (performer_ids or [])
            if str(item).strip()
        ]
        studios = [
            str(item).strip().lower()
            for item in (studio_ids or [])
            if str(item).strip()
        ]
        tags = [
            str(item).strip().lower()
            for item in (tag_ids or [])
            if str(item).strip()
        ]
        if performers:
            marks = ",".join("?" for _ in performers)
            parts.append(
                "EXISTS (SELECT 1 FROM scene_performers sp"
                " WHERE sp.endpoint=s.endpoint"
                " AND sp.box_scene_id=s.box_scene_id"
                " AND sp.box_performer_id IN ({}) )".format(marks)
            )
            args.extend(performers)
        if studios:
            marks = ",".join("?" for _ in studios)
            parts.append("s.studio_id IN ({})".format(marks))
            args.extend(studios)
        if tags:
            marks = ",".join("?" for _ in tags)
            parts.append(
                "EXISTS (SELECT 1 FROM scene_tags st"
                " WHERE st.endpoint=s.endpoint"
                " AND st.box_scene_id=s.box_scene_id"
                " AND st.box_tag_id IN ({}) )".format(marks)
            )
            args.extend(tags)
        clauses.append("(" + " OR ".join(parts) + ")" if parts else "0")
        params.extend(args)
    since = payload.get("since")
    if isinstance(since, str) and since:
        clauses.append("s.release_date >= ?")
        params.append(since)
    # The release window and the scene state are criteria: the lists send
    # them as such, and the performer aggregation hands the same sets as
    # explicit lists. A complete set (or none) is no filter at all; a row
    # without a date counts as upcoming.
    criteria_payload = payload.get("criteria")
    criteria_payload = (
        criteria_payload if isinstance(criteria_payload, dict) else {}
    )

    released = criteria_filter.release_states(payload)
    if released and set(released) != {"released", "upcoming"}:
        today = payload.get("today")
        today = today if isinstance(today, str) and today else _today()
        marks = ",".join("?" for _ in released)
        clauses.append(
            "CASE WHEN (s.release_date IS NULL OR s.release_date = ''"
            " OR s.release_date > ?) THEN 'upcoming' ELSE 'released' END"
            " IN (" + marks + ")"
        )
        params.append(today)
        params.extend(released)
    # A library criterion names the halves itself (missing / owned / both); a
    # `missing_only` flag riding along is the older default. ANDing the two
    # made an owned-only request ("NOT EXISTS" beside "EXISTS") match nothing,
    # so the criterion wins when it is present.
    library_named = isinstance(criteria_payload.get("library"), dict)
    if payload.get("missing_only") is True and not library_named:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM owned_keys o WHERE o.key = s.stash_key)"
        )
    states = criteria_filter.decision_states(payload)
    decision_sql, decision_args = criteria_filter.decision_clause(states)
    if decision_sql:
        clauses.append(decision_sql)
        params.extend(decision_args)
    # The filter dialog's criteria. They are local filters over stored rows,
    # so the caller only sends them for a cache-only read; on a source read
    # they would narrow a page the source filled without knowing about them.
    parts, args = criteria_filter.clauses(criteria_payload)
    clauses.extend(parts)
    params.extend(args)
    return clauses, params


def scene_filter(payload):
    """The shared scene filters as SQL clauses and parameters.

    `catalog.scenes` applies these to the card read; the performers page's
    aggregation filters its scenes with the same clauses, so "which scenes are
    in the list" cannot differ between the films list and its performers.
    """
    return _where(payload)
