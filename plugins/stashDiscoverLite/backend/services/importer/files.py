"""The folder a completed download left behind.

Its path in the spelling Stash's scan accepts, the videos inside it, and
the one whose duration is the scene's.
"""

import os
import subprocess

from ..whisparr import mapping as whisparr_mapping

DURATION_SLACK_SECONDS = 5


DURATION_SLACK_RATIO = 0.02


DEFAULT_VIDEO_EXTENSIONS = (
    "m4v",
    "mp4",
    "mov",
    "wmv",
    "avi",
    "mpg",
    "mpeg",
    "rmvb",
    "rm",
    "flv",
    "asf",
    "mkv",
    "webm",
    "f4v",
)


def _norm_path(path):
    return str(path or "").replace("\\", "/").rstrip("/")


def map_path(path, mapping):
    """Translates a downloader path into the path Stash scans.

    `mapping` is a `(from, to)` prefix pair; either empty means no mapping.
    A prefix only matches on a path boundary, so `/download` never rewrites
    `/downloads-old`.
    """
    source, target = mapping or ("", "")
    source = str(source or "").strip().rstrip("/\\")
    target = str(target or "").strip().rstrip("/\\")
    text = str(path or "")
    if not source or not target or not text:
        return text
    if not whisparr_mapping.path_under(text, source):
        return text
    return target + text[len(source) :]


STASHES_QUERY = "query{configuration{general{stashes{path}}}}"


def stash_paths(stash):
    """The library paths as Stash names them (`data`, or an absolute one)."""
    try:
        data = stash.graphql(STASHES_QUERY) or {}
    except Exception:  # noqa: BLE001 - the caller treats it as "unknown"
        return []
    config = (data.get("configuration") or {}).get("general") or {}
    return [
        str((item or {}).get("path") or "").strip()
        for item in config.get("stashes") or []
    ]


def library_path(path, stashes):
    """Whether `path` is named the way Stash's scan accepts it.

    A library configured with a relative path (`data`) rejects an absolute
    path even when it names the same folder — Stash logs "not in the
    configured stash paths" and scans nothing. The only reliable spelling is
    the configured one, so the import takes the folder as it is and checks it
    against the configured strings; a path under none of them cannot be
    scanned at all.
    """
    text = str(path or "").strip().rstrip("/\\")
    if not text:
        return ""
    for configured in stashes or []:
        head = str(configured or "").strip().rstrip("/\\")
        if whisparr_mapping.path_under(text, head):
            return text
    return ""


def _config_node(stash, query):
    try:
        data = stash.graphql(query) or {}
    except Exception:  # noqa: BLE001 - defaults answer instead
        return {}
    return (data.get("configuration") or {}).get("general") or {}


def video_extensions(stash):
    node = _config_node(stash, "query{configuration{general{videoExtensions}}}")
    extensions = [
        str(item).strip().lower()
        for item in node.get("videoExtensions") or []
        if str(item or "").strip()
    ]
    return tuple(extensions) or DEFAULT_VIDEO_EXTENSIONS


def system_info(stash):
    """Stash's working directory and its resolved ffprobe binary."""
    try:
        data = stash.graphql("query{systemStatus{workingDir ffprobePath}}") or {}
    except Exception:  # noqa: BLE001 - the fallbacks answer instead
        return {}
    return data.get("systemStatus") or {}


def ffprobe_binary(stash, info=None):
    info = info if info is not None else system_info(stash)
    resolved = str(info.get("ffprobePath") or "").strip()
    if resolved:
        return resolved
    node = _config_node(stash, "query{configuration{general{ffprobePath}}}")
    return str(node.get("ffprobePath") or "").strip() or "ffprobe"


def filesystem_path(path, working_dir):
    """A library-relative path as a real path this process can open.

    Stash resolves a relative library path against its working directory; the
    heartbeat runs with its own cwd (the plugin directory), so the same string
    would point somewhere else here.
    """
    text = str(path or "")
    if not text or os.path.isabs(text) or not working_dir:
        return text
    return os.path.join(str(working_dir), text)


def probe_duration(ffprobe, path):
    """The file's duration in seconds, or None when it cannot be read."""
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:  # noqa: BLE001 - a missing probe is a fallback, not a crash
        return None
    if result.returncode != 0:
        return None
    try:
        value = float(str(result.stdout or "").strip())
    except ValueError:
        return None
    return value if value > 0 else None


def videos(folder, extensions):
    """Every video file under the folder, with its size, largest first."""
    out = []
    for root, _dirs, names in os.walk(folder):
        for name in names:
            extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if extension not in extensions:
                continue
            path = os.path.join(root, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            out.append({"path": path, "size": size})
    out.sort(key=lambda item: item["size"], reverse=True)
    return out


def duration_ok(expected, actual):
    """True/False, or None when either side has no duration to compare."""
    expected = int(float(expected or 0))
    actual = int(round(float(actual or 0)))
    if expected <= 0 or actual <= 0:
        return None
    slack = max(DURATION_SLACK_SECONDS, expected * DURATION_SLACK_RATIO)
    return abs(expected - actual) <= slack


def pick_main(entries, expected):
    """The one file the box row's duration names, or (None, reason)."""
    if int(float(expected or 0)) <= 0:
        # Without a duration there is nothing to verify against; guessing by
        # size would link an ad to the scene sooner or later.
        return None, "no duration"
    pool = [
        entry
        for entry in entries or []
        if entry.get("duration")
        and duration_ok(expected, entry.get("duration")) is True
    ]
    if len(pool) == 1:
        return pool[0], ""
    if not pool:
        return None, "no match"
    return None, "no match ({} candidates)".format(len(pool))


# Flags the category's `defaults` type does not expose: `imagePhashes` is in
# the generate input but not in `GenerateMetadataOptions`, and asking for it
# fails the whole query. The UI map is untyped and may still hold it.


def select_files(entries, expected):
    """(chosen entries, reason) for the folder's videos.

    One file whose duration agrees is the scene. A split release has no single
    file that long, so it is not imported automatically: the reader matches it
    by hand in the downloads view. Nothing else in the folder is ever scanned.
    """
    picked, reason = pick_main(entries, expected)
    if picked is not None:
        return [picked], ""
    return [], reason


def row_mapping(stash, row, content_path):
    """The mapping for one row, using current Whisparr roots when configured."""
    read = getattr(stash, "config", None)
    cfg = read() if callable(read) else {}
    return whisparr_mapping.row_mapping(cfg, row, content_path)


def row_folder(conn, stash, row):
    """(target, local, reason): the row's folder in both spellings."""
    stored = str(row.get("content_path") or "").rstrip("/\\")
    if not stored:
        stored = str(row.get("save_path") or "").rstrip("/\\")
    if not stored:
        return "", "", "no folder"
    mapping = row_mapping(stash, row, stored)
    target = library_path(map_path(stored, mapping), stash_paths(stash))
    if not target:
        return "", "", "not in library"
    info = system_info(stash)
    local = filesystem_path(target, info.get("workingDir"))
    if not os.path.exists(local):
        return "", "", "missing"
    return target, local, ""


def pickable(row):
    """The reason a row cannot pick a file, or "" when it can."""
    if row is None:
        return "missing"
    if not int(row.get("import_enabled", 1) or 0):
        return "download only"
    if row.get("status") in ("downloading", "untracked", "importing"):
        return "not done"
    return ""


def video_entries(stash, local):
    """(relative path, size) for the videos under the row's folder."""
    if os.path.isfile(local):
        return [{"path": os.path.basename(local), "size": os.path.getsize(local)}]
    entries = []
    for item in videos(local, video_extensions(stash)):
        relative = os.path.relpath(item["path"], local).replace("\\", "/")
        entries.append({"path": relative, "size": item["size"]})
    return entries
