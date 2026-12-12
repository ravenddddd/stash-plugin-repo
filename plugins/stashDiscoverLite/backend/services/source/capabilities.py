"""Whether each configured source speaks stash-box, and how that is known.

Every stash-box implementation answers `{version{version build_type}}`: the
field is in the server's schema, and StashDB, JavStash and FansDB all return
it. ThePornDB does not — its `Query` has no `version` and no `getConfig`, and
its `Site` carries only id and name — which matches the other differences
that break the shared scene query (no `Site.icon`; string inputs where
stash-box takes criteria). One cheap query tells the two apart.

Only a GraphQL validation error means "not a stash-box". An auth failure or a
network error is a failed probe, not a verdict: the source stays gated but is
retried on a backoff instead of being declared unsupported.

The gate is deliberately binary. A source is usable only while its cached
status is `ok`; `unknown`, `error`, and `unsupported` all mean "do not send a
data request". `unknown` is resolved by probing at the gate, so it is a short
lived state rather than a third kind of permission.
"""

from ...store import db, source_caps
from . import client as box_service
from . import sources

SUPPORTED = "ok"
UNSUPPORTED = "unsupported"
ERROR = "error"

VERSION_QUERY = "query{version{version build_type}}"

# A verdict is cheap to keep for a week.
TTL_MS = 7 * 24 * 60 * 60 * 1000

# A failed probe is retried on this schedule. The last step is long enough
# that a permanently broken source does not cost a request every hour, while
# the first steps keep a transient outage from pausing the source for a week.
BACKOFF_MS = (
    1 * 60 * 1000,
    5 * 60 * 1000,
    15 * 60 * 1000,
    60 * 60 * 1000,
    6 * 60 * 60 * 1000,
    24 * 60 * 60 * 1000,
    7 * 24 * 60 * 60 * 1000,
)

# GraphQL servers put the validation failure in the message or in
# `extensions.code`. Matching either keeps a transient resolver error from
# being read as "this is not a stash-box".
_VALIDATION_MARKERS = (
    "GRAPHQL_VALIDATION_FAILED",
    "Cannot query field",
    "Unknown argument",
    "Unknown type",
    "is not defined by type",
)


def _validation_failure(error):
    """Whether a GraphQL error is the deterministic schema kind."""
    text = str(getattr(error, "message", "") or "")
    return any(marker in text for marker in _VALIDATION_MARKERS)


def probe(box, timeout=box_service.DEFAULT_TIMEOUT):
    """Ask one source whether it is a stash-box."""
    try:
        data = box_service.query(
            box, VERSION_QUERY, timeout=timeout, op="version"
        )
    except box_service.BoxError as error:
        status = (
            UNSUPPORTED
            if error.kind == "graphql" and _validation_failure(error)
            else ERROR
        )
        return {
            "status": status,
            "version": "",
            "build_type": "",
            "detail": "{}: {}".format(error.kind, error.message),
        }
    version = data.get("version")
    version_text = ""
    build_type = ""
    if isinstance(version, dict):
        version_text = str(version.get("version") or "").strip()
        build_type = str(version.get("build_type") or "").strip()
    if not version_text:
        # The field exists in a stash-box schema and is non-null. An answer
        # without it is not one this plugin can use.
        return {
            "status": UNSUPPORTED,
            "version": "",
            "build_type": "",
            "detail": "the version query answered without a version",
        }
    return {
        "status": SUPPORTED,
        "version": version_text,
        "build_type": build_type,
        "detail": "",
    }


def _fresh(row, now):
    """Whether the cached row still answers without a probe.

    A failed probe is fresh until its retry clock says otherwise; a verdict is
    fresh for a week. A missing row is never fresh.
    """
    if not row:
        return False
    if row["status"] == ERROR:
        return int(row["retry_at"] or 0) > now
    return now - int(row["probed_at"] or 0) < TTL_MS


def _backoff_ms(failures):
    step = max(1, int(failures or 1)) - 1
    step = min(step, len(BACKOFF_MS) - 1)
    return BACKOFF_MS[step]


def _save(conn, endpoint, result, now, previous, manual):
    """Store one probe result and move the retry clock when it failed."""
    status = result["status"]
    if status == ERROR:
        if manual and previous and previous["status"] == ERROR:
            # A reader checking a source that is already on a long backoff
            # must not push the next automatic retry further away.
            failures = int(previous.get("failures") or 0)
            retry_at = int(previous.get("retry_at") or 0)
        else:
            failures = (
                int(previous.get("failures") or 0) + 1
                if previous and previous["status"] == ERROR
                else 1
            )
            retry_at = now + _backoff_ms(failures)
    else:
        failures = 0
        retry_at = 0
    source_caps.put(
        conn,
        endpoint,
        status,
        version=result.get("version", ""),
        build_type=result.get("build_type", ""),
        detail=result.get("detail", ""),
        now=now,
        failures=failures,
        retry_at=retry_at,
    )


def ensure(conn, endpoint, box, now=None, timeout=box_service.DEFAULT_TIMEOUT,
           force=False):
    """The cached capability row, probing when it is missing, stale, or due.

    `force` is the reader's own "check now": it ignores the TTL and the retry
    clock. A forced failure on a source that is already in `error` keeps the
    existing retry clock; otherwise a check would delay the next automatic
    attempt.
    """
    endpoint = str(endpoint or "").strip().lower()
    now = db.now_ms() if now is None else now
    row = source_caps.get(conn, endpoint)
    if not force and _fresh(row, now):
        return row
    result = probe(box, timeout=timeout)
    _save(conn, endpoint, result, now, row, manual=force)
    return source_caps.get(conn, endpoint)


def is_usable(conn, endpoint, box, now=None, timeout=box_service.DEFAULT_TIMEOUT):
    """Whether this endpoint may receive a data request now."""
    row = ensure(conn, endpoint, box, now=now, timeout=timeout)
    return row is not None and row["status"] == SUPPORTED


def unavailable_detail(row, fallback="source is unavailable"):
    """The sentence a read path can show when the gate is closed."""
    return str((row or {}).get("detail") or "").strip() or fallback


def usable_endpoints(conn, cfg, boxes, now=None):
    """The enabled endpoints whose cached capability is `ok`.

    The reader's own switches decide first (`sources.enabled_endpoints`); the
    probe then decides whether a data request may be sent. A failed or missing
    probe is not a permission: the endpoint is left out until a later probe
    succeeds. `ensure` still runs for every enabled endpoint so an `unknown`
    source is resolved and an expired `error` is retried.
    """
    enabled = sources.enabled_endpoints(cfg, boxes)
    out = set()
    for endpoint in sorted(enabled):
        row = ensure(conn, endpoint, boxes[endpoint], now=now)
        if row is not None and row["status"] == SUPPORTED:
            out.add(endpoint)
    return out
