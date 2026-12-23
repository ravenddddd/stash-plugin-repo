"""The plugin's server-side task: surveying and clearing its fields.

The task is dispatched on `mode` by `backend.entry.main`. It finds the galleries
carrying each chosen field, clears their union in chunks, and supports a dry run.
A library-wide write belongs in Stash's job queue because the page that started
it can be closed halfway.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

from ..core.errors import PluginError

if TYPE_CHECKING:
    from ..adapters.stash import StashApi
    from ..entry.context import Ctx

FIELDS = [
    "plugin.mangaTools.manga",
    "plugin.mangaTools.language",
    "plugin.mangaTools.censorship",
    "plugin.mangaTools.original",
    "plugin.mangaTools.translationGroup",
    "plugin.mangaTools.chapters",
]

CHUNK = 200

FIND_QUERY = """
query($fields: [CustomFieldCriterionInput!]) {
  findGalleries(gallery_filter: { custom_fields: $fields }, filter: { per_page: -1 }) {
    galleries { id }
  }
}
"""

CLEAR_MUTATION = """
mutation($input: BulkGalleryUpdateInput!) {
  bulkGalleryUpdate(input: $input) { id }
}
"""


def log(message: str, level: str = "i") -> None:
    """Write a Stash task log line to stderr.

    Args:
        message: Text shown in the task log.
        level: Stash log level code.
    """
    print("\x01{}\x02{}".format(level, message), file=sys.stderr, flush=True)


def progress(fraction: float) -> None:
    """Report a progress fraction to Stash.

    Args:
        fraction: Progress between 0 and 1.
    """
    log("{:.4f}".format(fraction), "p")


def chosen_fields(raw: Any) -> list[str]:
    """Normalize the requested field names.

    Args:
        raw: Comma-separated field names, "all", or an empty value.

    Returns:
        Known canonical field names in field order, or all fields for "all".
    """
    wanted = str(raw or "").strip().lower()
    if wanted in ("", "all"):
        return list(FIELDS)
    chosen: list[str] = []
    for part in wanted.split(","):
        name = part.strip().lower()
        for field in FIELDS:
            if field.lower() == name and field not in chosen:
                chosen.append(field)
    return chosen


def arg_true(value: Any) -> bool:
    """Interpret a task boolean argument.

    Args:
        value: Boolean or string value from the args map.

    Returns:
        True for true, "true", "1" or "yes", ignoring case and space.
    """
    if value is True:
        return True
    return str(value or "").strip().lower() in ("true", "1", "yes")


def galleries_with(stash: StashApi, field: str) -> list[str]:
    """List galleries carrying one custom field.

    Args:
        stash: Stash GraphQL client for this invocation.
        field: Full custom field name.

    Returns:
        Gallery ids carrying the field.
    """
    data = stash.graphql(
        FIND_QUERY, {"fields": [{"field": field, "modifier": "NOT_NULL"}]}
    )
    page = data.get("findGalleries") or {}
    return [str(gallery.get("id")) for gallery in page.get("galleries") or []]


def run(ctx: Ctx) -> dict[str, Any]:
    """Survey or clear the chosen plugin fields.

    Args:
        ctx: Plugin invocation context carrying `fields` and `dryRun`.

    Returns:
        Summary counts for the run.

    Raises:
        PluginError: When no field is usable or a clearing batch fails.
    """
    raw_fields = ctx.arg("fields", "all")
    fields = chosen_fields(raw_fields)
    dry_run = arg_true(ctx.arg("dryRun", "true"))

    if not fields:
        raise PluginError("tasks.noFields", requested=str(raw_fields))

    seen: set[str] = set()
    ids: list[str] = []
    parts: list[str] = []
    for field in fields:
        found = galleries_with(ctx.stash, field)
        for gallery_id in found:
            if gallery_id in seen:
                continue
            seen.add(gallery_id)
            ids.append(gallery_id)
        parts.append(
            "{} {}".format(field.replace("plugin.mangaTools.", ""), len(found))
        )

    log(
        "Galleries with any of these fields: {} ({})".format(
            len(ids), ", ".join(parts)
        )
    )

    if dry_run:
        log("Dry run complete; nothing was removed.")
        progress(1)
        return {
            "dryRun": True,
            "galleries": len(ids),
            "message": "dry run: {} gallery(ies) would be cleared".format(len(ids)),
        }

    cleared = 0
    failed = 0
    for start in range(0, len(ids), CHUNK):
        batch = ids[start : start + CHUNK]
        try:
            ctx.stash.graphql(
                CLEAR_MUTATION,
                {"input": {"ids": batch, "custom_fields": {"remove": fields}}},
            )
            cleared += len(batch)
        except Exception as error:  # noqa: BLE001 - one batch failing is reported
            failed += len(batch)
            log(
                "could not clear galleries {}-{}: {}".format(
                    start, start + len(batch) - 1, error
                ),
                "e",
            )
        progress((start + len(batch)) / len(ids))

    if not ids:
        progress(1)
    summary = "{} cleared, {} failed".format(cleared, failed)
    log("Done: " + summary)
    if failed:
        raise PluginError(
            "tasks.clearFailed",
            cleared=cleared,
            failed=failed,
            message=summary,
        )
    return {"cleared": cleared, "failed": failed}
