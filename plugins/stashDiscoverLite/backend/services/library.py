"""The picker's entities as the library holds them: which ones, and their names.

The filter's pickers offer stash-box entities; "is this one in the library"
and "what is it called there" are Stash's answers, not the catalog's. One
query per kind returns the stash ids and the names every local record carries,
and the picker marks the rest as cloud-only and keeps the source's name.

The names matter because the reader may have renamed a tag or studio in Stash:
the cards and the detail modal show the library's name, so the picker must
offer the same one — both to read and to search by.

No cache on purpose: a picker is opened per section, the query asks for names
and ids only, and an op runs in its own process — a memory cache would die
with it while a table for twelve-hour timestamps is more machinery than a
sidebar deserves. If Stash cannot answer, the caller leaves the fields unset
and the picker draws no cloud: an unmarked entity is honest, a wrongly marked
one is not.
"""

KINDS = {
    "performers": ("findPerformers", "performers"),
    "studios": ("findStudios", "studios"),
    "tags": ("findTags", "tags"),
}

QUERY = (
    "query($filter: FindFilterType) {"
    " %s(filter: $filter) { %s { id name stash_ids { endpoint stash_id } } } }"
)


def library_index(stash, endpoint, kind):
    """The box ids of this kind the library holds, and their local records.

    `endpoint` filters the links to that source; an empty endpoint means the
    caller wants them all (a picker over every source at once). Each box id
    maps to `{"id": the local record's id, "name": its name, "ids": every box
    id of that record on this endpoint}`. The ids let the picker treat a
    merged local entity as one row, and the criterion carry all the box ids
    it matches; the name is what the cards and the picker show.
    """
    spec = KINDS.get(kind)
    if spec is None or stash is None:
        return None
    field, collection = spec
    try:
        data = stash.graphql(QUERY % (field, collection), {"filter": {"per_page": -1}})
    except Exception:
        # No answer means no marking and no local names, not a failed picker.
        return None

    rows = ((data or {}).get(field) or {}).get(collection) or []
    wanted = str(endpoint or "").strip().lower()
    found = {}
    for row in rows:
        local_id = str(row.get("id") or "").strip()
        if not local_id:
            continue
        ids = []
        for link in row.get("stash_ids") or []:
            link_endpoint = str(link.get("endpoint") or "").strip().lower()
            if wanted and link_endpoint != wanted:
                continue
            stash_id = str(link.get("stash_id") or "").strip().lower()
            if stash_id and stash_id not in ids:
                ids.append(stash_id)
        if not ids:
            continue
        ids.sort()
        info = {
            "id": local_id,
            "name": str(row.get("name") or "").strip(),
            "ids": ids,
        }
        for box_id in ids:
            found[box_id] = info
    return found
