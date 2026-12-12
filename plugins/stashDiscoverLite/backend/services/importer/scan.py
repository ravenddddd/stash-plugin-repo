"""Stash's own scan and generate settings, their jobs, and the scene lookup.

The import runs the one file it chose through Stash's `metadataScan`, with
the reader's saved task defaults, and reads back the scene Stash made.
"""

import time

from . import files

SCAN_TIMEOUT_SECONDS = 600


SCAN_FLAGS = (
    "rescan",
    "scanGenerateCovers",
    "scanGeneratePreviews",
    "scanGenerateImagePreviews",
    "scanGenerateSprites",
    "scanGeneratePhashes",
    "scanGenerateImagePhashes",
    "scanGenerateThumbnails",
    "scanGenerateClipPreviews",
)
# Stash's own UI fallback when no scan defaults are stored.


SCAN_FALLBACK = {"scanGenerateCovers": True}
# Stash's Generate dialog starts with these on when nothing was ever saved
# (`getDefaultGenerateOptions` in its task settings page).


GENERATE_FALLBACK = ("covers", "sprites", "phashes", "previews", "markers")


GENERATE_FLAGS = (
    "covers",
    "sprites",
    "previews",
    "imagePreviews",
    "phashes",
    "imagePhashes",
    "imageThumbnails",
    "clipPreviews",
    "markers",
    "markerImagePreviews",
    "markerScreenshots",
    "transcodes",
    "interactiveHeatmapsSpeeds",
)


_DEFAULTS_OMIT = {"generate": ("imagePhashes",)}


def _options_node(stash, section, flags):
    """`(node, saved)`: Stash's task defaults for one section.

    Stash keeps the options the reader sees in the UI configuration
    (`ui.taskDefaults`); `defaults` is its older system-default layer and is
    only read when the UI never saved one. `saved` is False when neither
    exists, which is when Stash's own dialog defaults answer.
    """
    omitted = set(_DEFAULTS_OMIT.get(section, ()))
    query = (
        "query{configuration{ui defaults{"
        + section
        + "{"
        + " ".join(flag for flag in flags if flag not in omitted)
        + "}}}}"
    )
    try:
        data = stash.graphql(query) or {}
    except Exception:  # noqa: BLE001 - the fallbacks answer instead
        data = {}
    configuration = data.get("configuration") or {}
    ui = configuration.get("ui")
    if isinstance(ui, dict):
        task = ui.get("taskDefaults")
        node = task.get(section) if isinstance(task, dict) else None
        if isinstance(node, dict):
            return node, True
    node = (configuration.get("defaults") or {}).get(section)
    if isinstance(node, dict):
        return node, True
    return {}, False


def scan_flags(stash):
    """The reader's saved scan settings, with Stash's own UI fallback."""
    node, _saved = _options_node(stash, "scan", SCAN_FLAGS)
    return {
        flag: bool(node.get(flag, SCAN_FALLBACK.get(flag, False)))
        for flag in SCAN_FLAGS
    }


def generate_flags(stash):
    """The reader's saved generate settings; empty when nothing is selected.

    With no saved options at all, Stash's Generate dialog starts with its own
    set on, so the import does the same.
    """
    node, saved = _options_node(stash, "generate", GENERATE_FLAGS)
    if not saved:
        return {flag: True for flag in GENERATE_FLAGS if flag in GENERATE_FALLBACK}
    return {flag: True for flag in GENERATE_FLAGS if node.get(flag) is True}


def scan_path(stash, path):
    """Scan one path and return the scene it answered for, or None.

    The import runs this for the one file it chose; the Whisparr upgrade path
    uses it for the file Whisparr replaced, so both go through Stash's own
    scan settings and the same scene lookup.
    """
    target = str(path)
    job_id = start_scan(stash, [target], scan_flags(stash))
    wait_scan(stash, job_id)
    return scene_for(scenes_under(stash, target), [target])


def start_scan(stash, paths, flags):
    payload = dict(flags)
    payload["paths"] = [str(path) for path in paths]
    data = stash.graphql(
        "mutation($input:ScanMetadataInput!){metadataScan(input:$input)}",
        {"input": payload},
    )
    job_id = (data or {}).get("metadataScan")
    if not job_id:
        raise RuntimeError("scan was not queued")
    return job_id


def wait_scan(stash, job_id):
    started = time.time()
    while time.time() - started < SCAN_TIMEOUT_SECONDS:
        data = stash.graphql(
            "query($id:ID!){findJob(input:{id:$id}){status error}}",
            {"id": str(job_id)},
        )
        job = (data or {}).get("findJob") or {}
        status = str(job.get("status") or "")
        if status == "FINISHED":
            return
        if status in ("FAILED", "CANCELLED", "STOPPING"):
            raise RuntimeError(
                "scan " + status.lower() + ": " + str(job.get("error") or "")
            )
        time.sleep(1.0)
    raise RuntimeError("scan did not finish in time")


SCENE_FIELDS = (
    "id title code details date production_date director urls organized "
    "studio{id} performers{id} tags{id} "
    "stash_ids{endpoint stash_id updated_at} files{id path duration size}"
)


SCENES_UNDER = (
    "query($p:String!){findScenes(scene_filter:{path:{value:$p,"
    "modifier:%s}},filter:{per_page:100}){scenes{" + SCENE_FIELDS + "}}}"
)


def scenes_under(stash, path):
    """The scenes Stash has for one scanned path.

    The path criterion's INCLUDES modifier splits the value on whitespace and
    ORs the words (Stash keeps that for compatibility), so a long release path
    answers with a page of unrelated scenes and can hide the scene just
    scanned. EQUALS compares the whole file path instead; the quoted INCLUDES
    is the fallback for a path Stash stored with another spelling.
    """
    text = str(path)
    for modifier, value in (
        ("EQUALS", text),
        ("INCLUDES", '"' + text + '"'),
    ):
        try:
            data = stash.graphql(SCENES_UNDER % modifier, {"p": value}) or {}
        except Exception:  # noqa: BLE001 - try the other modifier
            continue
        scenes = (data.get("findScenes") or {}).get("scenes") or []
        if scenes:
            return scenes
    return []


def scene_for(scenes, paths):
    """The scene that owns one of `paths`."""
    wanted = {files._norm_path(path) for path in paths}
    for scene in scenes or []:
        for item in scene.get("files") or []:
            if files._norm_path(item.get("path")) in wanted:
                return scene
    return None


def scene_by_id(stash, scene_id):
    """One scene by its library id, or None."""
    data = stash.graphql(
        "query($id:ID!){findScene(id:$id){" + SCENE_FIELDS + "}}",
        {"id": str(scene_id or "")},
    )
    return (data or {}).get("findScene")
