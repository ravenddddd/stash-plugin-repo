"""The configured sources as the page should draw them.

The page used to read Stash's `stashBoxes` over its own GraphQL session, which
handed it every source's API key and left it to decide which sources this
plugin supports. The backend already knows both: the keys never leave this
process, and the capability table holds the probe's verdict. One read returns
the merged list, in the order the reader saved.

`probe: true` refreshes stale verdicts; `force: true` is the reader's
"re-check now" and ignores the TTL/retry clock. `endpoint` narrows either to
one source. The read paths (source pickers) do not force a probe, so opening
the Discover page never waits on an external source just to paint.
"""

from ..core import values
from ..services.source import capabilities
from ..services.source import client as box_service
from ..services.source import sources as source_service
from ..store import source_caps

# A probe is a tiny metadata query; it should not hold the settings page for
# the scene request timeout when a source is unreachable.
PROBE_TIMEOUT = 10


def list_sources(conn, payload, _plugin_dir=None, stash=None):
    """Every configured box: name, order, enabled, and the probe's verdict.

    No API key is in the answer. An unsupported box is returned (the settings
    page shows why it is off) but never enabled.
    """
    payload = payload or {}
    config = stash.config() if stash is not None else {}
    boxes = source_service.boxes_from({}, stash)
    states = source_service.source_states(config, boxes)
    if values.truthy(payload.get("probe")):
        wanted = str(payload.get("endpoint") or "").strip().lower()
        targets = [wanted] if wanted else source_service.ordered_endpoints(
            config, boxes
        )
        force = values.truthy(payload.get("force"))
        for endpoint in targets:
            if endpoint not in boxes:
                continue
            capabilities.ensure(
                conn,
                endpoint,
                boxes[endpoint],
                timeout=PROBE_TIMEOUT,
                force=force,
            )
    rows = []
    for endpoint in source_service.ordered_endpoints(config, boxes):
        listed, enabled = states[endpoint]
        box = boxes[endpoint]
        cap = source_caps.get(conn, endpoint) or {}
        status = str(cap.get("status") or "unknown")
        if status == capabilities.UNSUPPORTED:
            enabled = False
        rows.append({
            "endpoint": endpoint,
            "name": box.get("name") or "",
            "listed": listed,
            "enabled": enabled,
            "status": status,
            "version": str(cap.get("version") or ""),
            "build_type": str(cap.get("build_type") or ""),
            "detail": str(cap.get("detail") or ""),
            "failures": int(cap.get("failures") or 0),
            "retry_at": int(cap.get("retry_at") or 0),
            # The limit the plugin falls back to when the reader left the
            # source blank: Stash's own value, or its default of 240.
            "stash_rate_limit": box_service.stash_requests_per_minute(box),
        })
    return {"boxes": rows}
