"""Source queries and the row mapping both crawls share.

The clone puts every source request on the server, so the query shape lives
here instead of in the browser: one `SceneQueryInput` builder and one mapper
from the box's nested answer to the flat row `catalog.upsert` stores.

stash-box takes the criteria flat, beside `sort`/`direction`/`page`; wrapping
them in Stash's `scene_filter` answers 422.
"""

PER_PAGE = 100

# The entity kinds a stream key can name. A kind outside this table is a
# caller bug, not a reason to fall back to performers.
ENTITY_FIELDS = {
    "performer": "performers",
    "studio": "studios",
    "tag": "tags",
}


def _first_image(images):
    """The first image with a URL; "" when the list has none."""
    for image in images or []:
        url = (image or {}).get("url")
        if url:
            return url
    return ""


def scene_input(
    kind, page, per_page, cutoff=None, ids=None, sort=None, criteria=None
):
    """The query for one stream or search page.

    `kind` is `trend`, `latest`, `entity:performer`, `entity:studio` or
    `entity:tag`; an entity kind carries its ids in `ids`. `sort` overrides
    the list's own order: incremental refresh asks for `UPDATED_AT`, so the
    newest change is page one and the watermark can stop the walk. `criteria`
    adds flat criteria a caller owns, such as the search field.
    """
    query = {
        "sort": sort or ("TRENDING" if kind == "trend" else "DATE"),
        "direction": "DESC",
        "page": page,
        "per_page": per_page,
    }
    if isinstance(criteria, dict):
        query.update(criteria)
    if kind.startswith("entity:"):
        entity = kind.split(":", 1)[1]
        field = ENTITY_FIELDS.get(entity)
        if field is None:
            raise ValueError("unknown entity kind: {}".format(entity or "(empty)"))
        value = [str(item) for item in ids] if ids else []
        if not value:
            raise ValueError("entity query needs at least one id")
        query[field] = {"value": value, "modifier": "INCLUDES"}
    if cutoff:
        query["date"] = {"value": cutoff, "modifier": "GREATER_THAN"}
    return query


def catalog_rows(page):
    """The box's page reduced to the row shape `catalog.upsert` stores."""
    rows = []
    for scene in page.get("scenes") or []:
        if not isinstance(scene, dict):
            continue
        performers = []
        for entry in scene.get("performers") or []:
            performer = (entry or {}).get("performer") or {}
            if not performer.get("id"):
                continue
            images = performer.get("images") or []
            performers.append({
                "id": str(performer.get("id")),
                "name": performer.get("name") or "",
                "image": _first_image(images),
                "gender": performer.get("gender") or "",
                "birth_date": performer.get("birth_date") or "",
                "country": performer.get("country") or "",
                "aliases": performer.get("aliases") or [],
                # The page-only fields: `SCENE_FIELDS` asks for them, so the
                # catalog can store a full profile on every crawl. The marker
                # is what tells the store the selection was requested, even
                # when every extra happens to be empty.
                "profile_seen": True,
                "disambiguation": performer.get("disambiguation"),
                "ethnicity": performer.get("ethnicity"),
                "hair_color": performer.get("hair_color"),
                "eye_color": performer.get("eye_color"),
                "height": performer.get("height"),
                "band_size": performer.get("band_size"),
                "cup_size": performer.get("cup_size"),
                "waist_size": performer.get("waist_size"),
                "hip_size": performer.get("hip_size"),
                "breast_type": performer.get("breast_type"),
                "career_start_year": performer.get("career_start_year"),
                "career_end_year": performer.get("career_end_year"),
                "death_date": performer.get("death_date"),
                "tattoos": performer.get("tattoos") or [],
                "piercings": performer.get("piercings") or [],
            })
        urls = []
        for entry in scene.get("urls") or []:
            if not (entry or {}).get("url"):
                continue
            site = entry.get("site") or {}
            category = site.get("category") or {}
            urls.append({
                "url": entry["url"],
                "site": site.get("name") or "",
                "icon": site.get("icon") or "",
                "category": category.get("name") or "",
                "category_order": category.get("sort_order") or 0,
            })
        image = _first_image(scene.get("images"))
        rows.append({
            "id": str(scene.get("id") or ""),
            "updated": scene.get("updated") or "",
            "code": scene.get("code") or "",
            "title": scene.get("title") or "",
            "release_date": scene.get("release_date") or "",
            "production_date": scene.get("production_date") or "",
            "director": scene.get("director") or "",
            "duration": scene.get("duration") or 0,
            "studio": (
                {
                    "id": str((scene.get("studio") or {}).get("id") or ""),
                    "name": (scene.get("studio") or {}).get("name") or "",
                    "image": _first_image(
                        (scene.get("studio") or {}).get("images")
                    ),
                }
                if scene.get("studio")
                else None
            ),
            "details": scene.get("details") or "",
            # One cover: the first image the source actually filled in.
            "images": [image] if image else [],
            "urls": urls,
            "tags": [
                {
                    "id": str((tag or {}).get("id") or ""),
                    "name": (tag or {}).get("name") or "",
                }
                for tag in scene.get("tags") or []
                if (tag or {}).get("id") or (tag or {}).get("name")
            ],
            "performers": performers,
        })
    return rows
