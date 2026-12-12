"""The Identify options and the scene patch they produce.

Stash resolves a source's own options first, then its saved defaults, then
MERGE with no creation; the import follows the same order so the options
dialog and an import cannot disagree.
"""

import base64
import os

from .entities import merge_links, resolve


def _cover_value(box, plugin_dir):
    """The box cover as a cached data URL, else its source URL."""
    local = str((box or {}).get("cover_local") or "").strip()
    if local and plugin_dir:
        path = os.path.join(plugin_dir, "assets", local)
        try:
            with open(path, "rb") as handle:
                data = handle.read()
            if data:
                return "data:image/jpeg;base64," + base64.b64encode(data).decode(
                    "ascii"
                )
        except OSError:
            pass
    images = (box or {}).get("images") or []
    return str((images[0] if images else "") or "").strip()


def _urls(values):
    out = []
    for item in values or []:
        url = str((item or {}).get("url") if isinstance(item, dict) else item)
        url = url.strip()
        if url and url not in out:
            out.append(url)
    return out


IDENTIFY_OPTIONS_QUERY = (
    "query{configuration{defaults{identify{"
    "options{performerGenders setCoverImage setOrganized "
    "fieldOptions{field strategy createMissing}}"
    "sources{source{stash_box_endpoint} "
    "options{performerGenders setCoverImage setOrganized "
    "fieldOptions{field strategy createMissing}}}}}}}"
)


IMPORT_FIELDS = (
    "title",
    "code",
    "date",
    "production_date",
    "director",
    "details",
    "url",
    "studio",
    "performers",
    "tags",
)


def _endpoint_key(value):
    return str(value or "").strip().lower().rstrip("/")


def identify_options(stash, endpoint):
    """The Identify options that apply to this stash-box source.

    Stash resolves a source's own options first, then its saved defaults,
    then MERGE with no creation; the cover switch defaults to on and the
    organized flag to off (internal/identify). The import follows the same
    order, so the options dialog and an import cannot disagree.
    """
    try:
        data = stash.graphql(IDENTIFY_OPTIONS_QUERY) or {}
    except Exception:  # noqa: BLE001 - the defaults answer instead
        data = {}
    identify = (
        ((data.get("configuration") or {}).get("defaults") or {}).get("identify")
    ) or {}

    # The source's own layer first; it overrides the saved defaults.
    layers = []
    wanted = _endpoint_key(endpoint)
    for entry in identify.get("sources") or []:
        source = (entry or {}).get("source") or {}
        if wanted and _endpoint_key(source.get("stash_box_endpoint")) == wanted:
            layers.append((entry or {}).get("options") or {})
            break
    layers.append(identify.get("options") or {})

    def first(key):
        for layer in layers:
            value = layer.get(key)
            if value is not None:
                return value
        return None

    def field_option(name):
        for layer in layers:
            for entry in layer.get("fieldOptions") or []:
                if (entry or {}).get("field") == name:
                    return entry or {}
        return {}

    fields = {}
    for name in IMPORT_FIELDS:
        entry = field_option(name)
        strategy = str(entry.get("strategy") or "MERGE").upper()
        # Stash's getFieldStrategy() treats an invalid strategy as MERGE; an
        # unknown string must not act like OVERWRITE here.
        if strategy not in ("MERGE", "OVERWRITE", "IGNORE"):
            strategy = "MERGE"
        fields[name] = {
            "strategy": strategy,
            "create_missing": entry.get("createMissing") is True,
        }

    genders = None
    for layer in layers:
        if layer.get("performerGenders"):
            genders = [str(gender).upper() for gender in layer["performerGenders"]]
            break

    return {
        "fields": fields,
        "performer_genders": genders,
        "set_cover": first("setCoverImage") is not False,
        "set_organized": first("setOrganized") is True,
    }


def _strategy(options, field):
    entry = (options.get("fields") or {}).get(field) or {}
    return entry.get("strategy") or "MERGE"


def _creates(options, field):
    entry = (options.get("fields") or {}).get(field) or {}
    return bool(entry.get("create_missing"))


def _merged_ids(existing, incoming, strategy):
    """The id list a multi-value field gets, or None for "leave it alone"."""
    if strategy == "IGNORE" or not incoming:
        return None
    if strategy == "OVERWRITE":
        return list(incoming)
    merged = list(existing)
    for item in incoming:
        if item not in merged:
            merged.append(item)
    return merged


def scene_patch(local, box, resolved, cover, link, options=None):
    """The `sceneUpdate` input, following the Identify field strategies.

    MERGE fills a single-value field only when it is empty and unions a
    list; OVERWRITE replaces either one; IGNORE leaves the field alone. The
    stash-box link is always appended, and the cover and organized flag
    follow the switches in the same options.
    """
    options = options or {}
    patch = {}

    def single(field, box_value, local_value):
        if not box_value or _strategy(options, field) == "IGNORE":
            return
        current = str(local_value or "").strip()
        strategy = _strategy(options, field)
        if strategy == "MERGE" and current:
            return
        if str(box_value) != current:
            patch[field] = box_value

    single("title", box.get("title"), local.get("title"))
    single("code", box.get("code"), local.get("code"))
    single("details", box.get("details"), local.get("details"))
    single("date", box.get("release_date"), local.get("date"))
    single(
        "production_date",
        box.get("production_date"),
        local.get("production_date"),
    )
    single("director", box.get("director"), local.get("director"))

    studio = local.get("studio") or {}
    strategy = _strategy(options, "studio")
    if resolved.get("studio") and strategy != "IGNORE":
        current = str(studio.get("id") or "")
        if (strategy == "OVERWRITE" or not current) and str(
            resolved["studio"]
        ) != current:
            patch["studio_id"] = resolved["studio"]

    performers = [str((item or {}).get("id")) for item in local.get("performers") or []]
    merged = _merged_ids(
        performers,
        [str(item) for item in resolved.get("performers") or []],
        _strategy(options, "performers"),
    )
    if merged is not None and merged != performers:
        patch["performer_ids"] = merged

    tags = [str((item or {}).get("id")) for item in local.get("tags") or []]
    merged = _merged_ids(
        tags,
        [str(item) for item in resolved.get("tags") or []],
        _strategy(options, "tags"),
    )
    if merged is not None and merged != tags:
        patch["tag_ids"] = merged

    local_urls = _urls(local.get("urls"))
    merged = _merged_ids(
        local_urls,
        _urls(box.get("urls")),
        _strategy(options, "url"),
    )
    if merged is not None and merged != local_urls:
        patch["urls"] = merged

    if cover and options.get("set_cover", True):
        patch["cover_image"] = cover
    if link is not None:
        patch["stash_ids"] = link
    if options.get("set_organized") and not local.get("organized"):
        patch["organized"] = True
    return patch


def apply_metadata(conn, stash, access, scene, box, endpoint, options, plugin_dir):
    """Applies the box row to the scene, following the Identify options.

    Without the metadata switch the scan is the whole import: the scene is
    left exactly as Stash scanned it, with no fields, no entities and not
    even the stash-box link.

    Returns the entities the match refused to attach — ambiguous names or
    aliases, and creation collisions — so the row can say what was left out.
    """
    options = options or {}
    warnings = []
    if not options.get("metadata"):
        return warnings
    resolved = {"performers": [], "tags": [], "studio": None}
    if box.get("studio") and _strategy(options, "studio") != "IGNORE":
        resolved["studio"] = resolve(
            stash,
            access,
            "studio",
            box.get("studio"),
            _creates(options, "studio"),
            endpoint,
            warnings,
        )
    # A scraped performer without a gender is kept, as in Stash.
    genders = options.get("performer_genders")
    if _strategy(options, "performers") != "IGNORE":
        for entry in box.get("performers") or []:
            gender = str((entry or {}).get("gender") or "").upper()
            if genders and gender and gender not in genders:
                continue
            performer_id = resolve(
                stash,
                access,
                "performer",
                entry,
                _creates(options, "performers"),
                endpoint,
                warnings,
            )
            if performer_id:
                resolved["performers"].append(performer_id)
    if _strategy(options, "tags") != "IGNORE":
        for entry in box.get("tags") or []:
            tag_id = resolve(
                stash,
                access,
                "tag",
                entry,
                _creates(options, "tags"),
                endpoint,
                warnings,
            )
            if tag_id:
                resolved["tags"].append(tag_id)
    link = merge_links(scene.get("stash_ids"), endpoint, box.get("_id"))
    cover = _cover_value(box, plugin_dir)
    patch = scene_patch(scene, box, resolved, cover, link, options)
    if not patch:
        return warnings
    payload = {"id": str(scene.get("id"))}
    payload.update(patch)
    stash.graphql(
        "mutation($input:SceneUpdateInput!){sceneUpdate(input:$input){id}}",
        {"input": payload},
    )
    return warnings
