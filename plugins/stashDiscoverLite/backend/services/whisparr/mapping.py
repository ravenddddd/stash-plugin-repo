"""The Whisparr root mappings, resolved against the current settings.

The settings own the root -> Stash path pairs, while a ledger row carries the
pair that was chosen when it was pushed. A file that Whisparr later imported
can sit under a different root, or the reader can fix a mapping after the
push, so import and upgrade resolve the mapping against `content_path` first
and fall back to the row's stored pair only when no configured root matches.
"""

import json

from ...core import settings as settings_service
from ...core import values as core_values


def parse_roots(raw):
    """The configured root -> Stash path mappings, in their saved order.

    The first one is the default the push uses; every one can translate a
    file under its Whisparr root back to a Stash path.
    """
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            data = []
    if not isinstance(data, list):
        return []
    roots = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        root = str(entry.get("root") or "").strip()
        stash_path = str(
            entry.get("stashPath") or entry.get("stash_path") or ""
        ).strip()
        raw_probe = entry.get("probe")
        probe = True if raw_probe is None else core_values.truthy(raw_probe)
        if root or stash_path:
            roots.append(
                {"root": root, "stash_path": stash_path, "probe": probe}
            )
    return roots


def path_under(path, root):
    """Whether `path` names `root` itself or a child of it, by full segments."""
    lowered = str(path or "").lower()
    head = str(root or "").lower()
    if not head:
        return False
    return (
        lowered == head
        or lowered.startswith(head + "/")
        or lowered.startswith(head + "\\")
    )


def mapping_for(content_path, roots, fallback):
    """The `(root, stash_path)` pair that maps `content_path`, or `fallback`.

    A longer root wins when roots are nested, and a root without a Stash side
    cannot translate anything.
    """
    best = None
    best_length = -1
    for entry in roots:
        root = str(entry.get("root") or "").strip().rstrip("/\\")
        stash_path = str(entry.get("stash_path") or "").strip().rstrip("/\\")
        if not root or not stash_path:
            continue
        if path_under(content_path, root) and len(root) > best_length:
            best = (root, stash_path)
            best_length = len(root)
    if best is not None:
        return best
    return fallback


def row_mapping(cfg, row, content_path):
    """The mapping an importer or upgrade pass should use for one row.

    Only Whisparr rows resolve against the current settings; other downloaders
    keep the pair recorded on their ledger row.
    """
    fallback = (
        str(row.get("path_from") or ""),
        str(row.get("path_to") or ""),
    )
    if str(row.get("provider") or "") != "whisparr":
        return fallback
    roots = parse_roots(settings_service.text(cfg or {}, "whisparrRoots"))
    return mapping_for(content_path, roots, fallback)
