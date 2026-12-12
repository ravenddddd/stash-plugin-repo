"""Matching a box record to a library entity, and creating it when allowed.

The order is Stash's own: link, then exact name, then exact alias. An
ambiguous match stops there, because attaching metadata to one of several
local records would be a guess.
"""

import datetime
import re

GENDERS = {
    "MALE",
    "FEMALE",
    "TRANSGENDER_MALE",
    "TRANSGENDER_FEMALE",
    "NON_BINARY",
    "INTERSEX",
}


def _iso_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first_url(images):
    for item in images or []:
        url = str((item or {}).get("url") or "").strip()
        if url:
            return url
    return ""


def _aliases(values, name):
    """The source's aliases, without the name itself or case-insensitive repeats.

    Stash's performer validation rejects a duplicate alias, while tag and
    studio validation do not; sending the same alias twice is never meaningful
    for any of the three.
    """
    seen = {str(name or "").strip().lower()}
    clean = []
    for value in values or []:
        text = str(value or "").strip()
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            clean.append(text)
    return clean


def _measurements(detail):
    """The source's four numbers as Stash's one string (`86D-58-85`)."""
    band = ""
    if detail.get("band_size"):
        band = "{}{}".format(detail["band_size"], detail.get("cup_size") or "")
    waist = str(detail["waist_size"]) if detail.get("waist_size") else ""
    hip = str(detail["hip_size"]) if detail.get("hip_size") else ""
    return "-".join([band, waist, hip]).strip("-") or None


def _body_mods(values):
    """A source's `{location, description}` list as Stash's text field."""
    lines = []
    for item in values or []:
        location = str((item or {}).get("location") or "").strip()
        description = str((item or {}).get("description") or "").strip()
        if location and description:
            lines.append("{}: {}".format(location, description))
        elif location or description:
            lines.append(description or location)
    return "\n".join(lines) or None


def _year(value):
    """A source's career year as the date string Stash's field takes."""
    try:
        year = int(value)
    except (TypeError, ValueError):
        return None
    return str(year) if year else None


ENTITY_SPEC = {
    "performer": (
        "PerformerFilterType",
        "performer_filter",
        "findPerformers",
        "performers",
    ),
    "studio": ("StudioFilterType", "studio_filter", "findStudios", "studios"),
    "tag": ("TagFilterType", "tag_filter", "findTags", "tags"),
}


def _entity_query(kind, per_page=1):
    type_name, field, root, items = ENTITY_SPEC[kind]
    return (
        "query($f:"
        + type_name
        + "){"
        + root
        + "(filter:{per_page:"
        + str(int(per_page))
        + "},"
        + field
        + ":$f){"
        + items
        + "{id name stash_ids{endpoint stash_id}}}}",
        root,
        items,
    )


def _query_entities(stash, kind, criteria):
    """Rows matching one filter; two at most, which is all ambiguity needs."""
    query, root, items = _entity_query(kind, 2)
    data = stash.graphql(query, {"f": criteria}) or {}
    return ((data.get(root) or {}).get(items)) or []


def _find_by_alias(stash, kind, name):
    return _query_entities(
        stash,
        kind,
        {"aliases": {"value": str(name), "modifier": "EQUALS"}},
    )


def _warning(kind, name, reason, other=""):
    return {
        "kind": kind,
        "name": str(name or ""),
        "reason": reason,
        "other": str(other or ""),
    }


def find_entity(stash, kind, endpoint, box_id, name):
    """The library entity for this box record, and a refused-match reason.

    The order is Stash's own (`pkg/match/scraped.go`): link, then name, then
    an exact alias. A step that matches more than one local record is
    ambiguous and stops there: attaching metadata to one of several records
    would be a guess, so the caller skips it with a warning. The comparison is
    Stash's own SQL, so no folding happens here.

    Returns `(entity, reason, other)`: `reason` is empty when an entity was
    found or when nothing matched; for an ambiguous match `other` is how many
    local records answered.
    """
    if box_id:
        query, root, items = _entity_query(kind, 2)
        try:
            data = stash.graphql(
                query,
                {
                    "f": {
                        "stash_ids_endpoint": {
                            "endpoint": endpoint,
                            "stash_ids": [str(box_id)],
                            "modifier": "EQUALS",
                        }
                    }
                },
            )
            found = ((data or {}).get(root) or {}).get(items) or []
            if found:
                return found[0], "", ""
        except Exception:  # noqa: BLE001 - older Stash: fall back to the name
            pass
    if not name:
        return None, "", ""
    found = _query_entities(
        stash,
        kind,
        {"name": {"value": str(name), "modifier": "EQUALS"}},
    )
    if len(found) > 1:
        return None, "ambiguous_name", str(len(found))
    if found:
        return found[0], "", ""
    found = _find_by_alias(stash, kind, name)
    if len(found) > 1:
        return None, "ambiguous_alias", str(len(found))
    if found:
        return found[0], "", ""
    return None, "", ""


def _create(stash, kind, payload):
    type_name, mutation = {
        "performer": ("PerformerCreateInput", "performerCreate"),
        "studio": ("StudioCreateInput", "studioCreate"),
        "tag": ("TagCreateInput", "tagCreate"),
    }[kind]
    data = stash.graphql(
        "mutation($input:" + type_name + "!){" + mutation + "(input:$input){id}}",
        {"input": payload},
    )
    return ((data or {}).get(mutation) or {}).get("id")


def _link_input(endpoint, box_id):
    return [
        {
            "endpoint": str(endpoint or ""),
            "stash_id": str(box_id or ""),
            "updated_at": _iso_now(),
        }
    ]


_ALIAS_OWNER = re.compile(r"is used as alias for '([^']*)'")


_DUPLICATE_ALIAS = re.compile(r"contains duplicate alias '([^']*)'")


def _collision(error):
    """(reason, other) when a create failed over a name or alias collision."""
    text = str(error or "")
    if "is used as alias for" in text:
        found = _ALIAS_OWNER.search(text)
        return "alias_collision", found.group(1) if found else ""
    if "contains duplicate alias" in text:
        found = _DUPLICATE_ALIAS.search(text)
        return "duplicate_alias", found.group(1) if found else ""
    if "already exists" in text and "with name" in text:
        return "name_exists", ""
    return "", ""


def _create_guarded(stash, kind, name, payload, warnings):
    """Create, or record a name/alias collision and skip just this entity.

    A collision is deterministic, so a retry would fail the same way; anything
    else (network, invalid payload) still fails the row as before.
    """
    try:
        return _create(stash, kind, payload)
    except Exception as exc:  # noqa: BLE001 - only collisions are skipped
        reason, other = _collision(exc)
        if not reason:
            raise
        warnings.append(_warning(kind, name, reason, other))
        return None


def _create_performer(stash, detail, endpoint, box_id, warnings=None):
    warnings = warnings if warnings is not None else []
    name = str(detail.get("name") or "").strip()
    if not name or not box_id:
        return None
    gender = str(detail.get("gender") or "").strip().upper()
    payload = {
        "name": name,
        "alias_list": _aliases(detail.get("aliases"), name),
        "stash_ids": _link_input(endpoint, box_id),
    }
    for key, value in (
        ("gender", gender if gender in GENDERS else None),
        ("birthdate", detail.get("birth_date")),
        ("country", detail.get("country")),
        ("ethnicity", detail.get("ethnicity")),
        ("hair_color", detail.get("hair_color")),
        ("eye_color", detail.get("eye_color")),
        ("height_cm", detail.get("height")),
        ("image", _first_url(detail.get("images"))),
        ("measurements", _measurements(detail)),
        ("fake_tits", detail.get("breast_type")),
        ("career_start", _year(detail.get("career_start_year"))),
        ("career_end", _year(detail.get("career_end_year"))),
        ("tattoos", _body_mods(detail.get("tattoos"))),
        ("piercings", _body_mods(detail.get("piercings"))),
    ):
        if value:
            payload[key] = value
    return _create_guarded(stash, "performer", name, payload, warnings)


def _parent_studio(stash, access, parent, endpoint, depth, warnings=None):
    """The parent studio's local id, created first when it is missing.

    Stash's own identify creates the parent alongside the studio, so a scene
    never ends up under a studio whose parent was silently dropped. Its
    stash-box fragment carries the immediate parent only, so one level up is
    what it can create; the same limit here also stops a cycle from
    recursing. (The schema is recursive and a deeper chain would simply be
    flattened to its immediate parent, as in Stash.)
    """
    warnings = warnings if warnings is not None else []
    parent = parent or {}
    parent_id = str(parent.get("id") or "").strip()
    parent_name = str(parent.get("name") or "").strip()
    if not parent_id and not parent_name:
        return None
    found, reason, other = find_entity(
        stash, "studio", endpoint, parent_id, parent_name
    )
    if reason:
        warnings.append(_warning("studio", parent_name, reason, other))
        return None
    if found:
        return found.get("id")
    if depth >= 1 or not parent_id:
        return None
    detail = access.detail(endpoint, "studio", parent_id) or {}
    if not detail.get("name"):
        detail = {"name": parent_name, "aliases": [], "images": []}
    return _create_studio(
        stash,
        access,
        detail,
        endpoint,
        parent_id,
        depth + 1,
        warnings,
    )


def _create_studio(stash, access, detail, endpoint, box_id, depth=0, warnings=None):
    warnings = warnings if warnings is not None else []
    name = str(detail.get("name") or "").strip()
    if not name or not box_id:
        return None
    payload = {
        "name": name,
        "aliases": _aliases(detail.get("aliases"), name),
        "stash_ids": _link_input(endpoint, box_id),
    }
    parent_id = _parent_studio(
        stash,
        access,
        detail.get("parent"),
        endpoint,
        depth,
        warnings,
    )
    if parent_id:
        payload["parent_id"] = parent_id
    image = _first_url(detail.get("images"))
    urls = [
        str((item or {}).get("url") or "")
        for item in detail.get("urls") or []
        if (item or {}).get("url")
    ]
    if image:
        payload["image"] = image
    if urls:
        payload["urls"] = urls
    if detail.get("details"):
        payload["details"] = detail.get("details")
    return _create_guarded(stash, "studio", name, payload, warnings)


def _create_tag(stash, detail, endpoint, box_id, warnings=None):
    warnings = warnings if warnings is not None else []
    name = str(detail.get("name") or "").strip()
    if not name or not box_id:
        return None
    payload = {
        "name": name,
        "aliases": _aliases(detail.get("aliases"), name),
        "stash_ids": _link_input(endpoint, box_id),
    }
    if detail.get("description"):
        payload["description"] = detail.get("description")
    image = _first_url(detail.get("images"))
    if image:
        payload["image"] = image
    return _create_guarded(stash, "tag", name, payload, warnings)


class BoxAccess:
    """Fetches full entity records from the source, only when it creates."""

    def __init__(self, stash, conn=None):
        # An unreadable source list is not "no box for this entity": keeping
        # the difference lets `detail` fail the row instead of letting it
        # create an entity from the name alone.
        self.conn = conn
        self.error = ""
        try:
            from ..source import sources

            self.boxes = sources.boxes_from({}, stash)
        except Exception as exc:  # noqa: BLE001 - recorded, raised on use
            self.boxes = {}
            self.error = str(exc)[:200] or exc.__class__.__name__

    def detail(self, endpoint, kind, box_id):
        if not endpoint or not box_id:
            return {}
        if self.error:
            raise RuntimeError("source access failed: " + self.error)
        box = self.boxes.get(str(endpoint).strip().lower())
        if box is None:
            # A source removed or respelled after the push. Failing the row
            # keeps a retry possible; a name-only entity cannot be repaired.
            raise RuntimeError("source is not configured: " + str(endpoint))
        from ..source import capabilities
        from ..source import client as box_service

        if self.conn is not None:
            cap = capabilities.ensure(self.conn, endpoint, box)
            if not cap or cap["status"] != capabilities.SUPPORTED:
                raise RuntimeError(
                    "source is unavailable: {}".format(
                        capabilities.unavailable_detail(cap)
                    )
                )

        fetcher = {
            "performer": box_service.performer_detail,
            "studio": box_service.studio_detail,
            "tag": box_service.tag_detail,
        }[kind]
        # A source failure is the row's to report and retry: falling back to
        # the name-only payload here would create an incomplete entity.
        return fetcher(box, str(box_id)) or {}


def resolve(
    stash,
    access,
    kind,
    box_row,
    create_missing,
    endpoint,
    warnings,
):
    """One box entity as a local id, creating it when allowed.

    A refused match (more than one candidate) and a creation collision are
    both recorded in `warnings` and leave the entity out; the scene still
    receives everything else.
    """
    box_row = box_row or {}
    box_id = str(box_row.get("id") or "").strip()
    name = str(box_row.get("name") or "").strip()
    found, reason, other = find_entity(stash, kind, endpoint, box_id, name)
    if reason:
        warnings.append(_warning(kind, name, reason, other))
        return None
    if found:
        return found.get("id")
    if not create_missing:
        return None
    detail = access.detail(endpoint, kind, box_id) or {
        "name": name,
        "aliases": [],
        "images": [],
    }
    if kind == "studio":
        # A studio carries a parent, which may need creating first.
        return _create_studio(
            stash,
            access,
            detail,
            endpoint,
            box_id,
            0,
            warnings,
        )
    creator = {
        "performer": _create_performer,
        "tag": _create_tag,
    }[kind]
    return creator(stash, detail, endpoint, box_id, warnings)


_UPDATE = {
    "performer": ("PerformerUpdateInput", "performerUpdate"),
    "studio": ("StudioUpdateInput", "studioUpdate"),
    "tag": ("TagUpdateInput", "tagUpdate"),
}


def merge_links(existing, endpoint, box_id):
    """The stash-id list with this link appended; None when it is there."""
    wanted = (str(endpoint or "").lower(), str(box_id or "").lower())
    merged = []
    for item in existing or []:
        entry = (
            str(item.get("endpoint") or ""),
            str(item.get("stash_id") or ""),
        )
        if (entry[0].lower(), entry[1].lower()) == wanted:
            return None
        merged.append(
            {
                "endpoint": entry[0],
                "stash_id": entry[1],
                "updated_at": item.get("updated_at") or _iso_now(),
            }
        )
    merged.append(
        {
            "endpoint": str(endpoint or ""),
            "stash_id": str(box_id or ""),
            "updated_at": _iso_now(),
        }
    )
    return merged


def _add_link(stash, kind, found, endpoint, box_id):
    """Give a name/alias match this source link; True when it was added.

    The quick import's page looks the entity up by its stash-box id after the
    press, so a match found by name alone must carry the link or the page
    still reads it as source-only.
    """
    merged = merge_links(found.get("stash_ids"), endpoint, box_id)
    if merged is None:
        return False
    type_name, mutation = _UPDATE[kind]
    stash.graphql(
        "mutation($input:" + type_name + "!){" + mutation + "(input:$input){id}}",
        {"input": {"id": str(found.get("id")), "stash_ids": merged}},
    )
    return True


def import_entity(conn, payload, plugin_dir=None, stash=None):
    """One source entity as a local record: linked, or created.

    The quick-import op. It follows the download importer's rules — link, then
    exact name, then exact alias; an ambiguous match is refused; creation uses
    the source's own fields and a studio's parent is created first — and adds
    what only the page needs: a name or alias match is linked to the source,
    so the page that sent it becomes local.
    """
    kind = str(payload.get("kind") or "").strip().lower()
    endpoint = str(payload.get("endpoint") or "").strip()
    box_id = str(payload.get("stash_id") or "").strip()
    name = str(payload.get("name") or "").strip()
    if kind not in ENTITY_SPEC:
        raise ValueError("unknown entity kind: {}".format(kind))
    if not endpoint or not box_id:
        raise ValueError("endpoint and stash id are required")
    if stash is None:
        raise RuntimeError("stash is unavailable")

    warnings = []
    found, reason, other = find_entity(stash, kind, endpoint, box_id, name)
    if reason:
        warnings.append(_warning(kind, name, reason, other))
        return {
            "id": None,
            "created": False,
            "linked": False,
            "warnings": warnings,
        }
    if found:
        linked = _add_link(stash, kind, found, endpoint, box_id)
        return {
            "id": str(found.get("id") or "") or None,
            "created": False,
            "linked": linked,
            "warnings": warnings,
        }

    access = BoxAccess(stash, conn)
    detail = access.detail(endpoint, kind, box_id) or {
        "name": name,
        "aliases": [],
        "images": [],
    }
    if kind == "studio":
        entity_id = _create_studio(stash, access, detail, endpoint, box_id, 0, warnings)
    elif kind == "performer":
        entity_id = _create_performer(stash, detail, endpoint, box_id, warnings)
    else:
        entity_id = _create_tag(stash, detail, endpoint, box_id, warnings)
    if not entity_id and not warnings:
        warnings.append(_warning(kind, name, "create_failed"))
    return {
        "id": str(entity_id) if entity_id else None,
        "created": bool(entity_id),
        "linked": False,
        "warnings": warnings,
    }
