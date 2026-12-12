"""stash-box GraphQL, from the server.

The crawl used to run in the browser: it had the rate limiter and the page's
session. It lives here now so the page never talks to a source — the browser
passes the configured sources (endpoint and key) with the request to run a
pass, and this module does the HTTP.

Every source speaks stash-box GraphQL; there is no second protocol. A rate
limit is per source — Stash's `max_requests_per_minute`, default 240 — and
spaced, not parallel: one plugin process can only make one request at a time
anyway, and a source's 429 is a statement about the whole account.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from ...store import pacer
from ...store import requests as request_log

# The performer page's full profile, shared by the page's own single-record
# read and the crawl's nested selection below. The scene query carries it so
# the crawl can store the page-only fields too (see `SCENE_FIELDS`).
PERFORMER_FIELDS = (
    "id name disambiguation gender birth_date death_date country ethnicity "
    "hair_color eye_color height band_size cup_size waist_size hip_size "
    "breast_type career_start_year career_end_year aliases "
    "tattoos { location description } piercings { location description } "
    "images { url }"
)

# The list and the modal read the same selection: the catalog stores what the
# modal shows, so opening a scene is a local read. The nested performer block
# is `PERFORMER_FIELDS`, not just the card's basics: a performer's page-only
# fields arrive with every scene crawl and are stored there, which makes the
# page a local read from its first open.
#
# stash-box's batch `findPerformers(ids:)` would avoid repeating a performer's
# profile once per scene, but it is on develop only (commit 4367809,
# 2026-08-26; see services/performer_profiles.py). Until a release source has
# it, the inline selection is the path every source understands.
SCENE_FIELDS = (
    "id title code details release_date production_date director duration "
    "updated "
    "urls { url site { name icon category { name sort_order } } } "
    "studio { id name images { url } } "
    "performers { as performer { " + PERFORMER_FIELDS + " } } "
    "tags { id name } "
    "images { url }"
)

DEFAULT_TIMEOUT = 25
MAX_RETRIES = 3
# Stash's default when a source does not set its own cap (0 means "default").
DEFAULT_MAX_REQUESTS_PER_MINUTE = 240

_last_request = {}


class BoxError(Exception):
    """A source failure, phrased for the reader."""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind
        self.message = message


def _base(endpoint):
    """The web base of a source: its endpoint without the GraphQL path."""
    base = (endpoint or "").strip().rstrip("/")
    lowered = base.lower()
    for suffix in ("/api/graphql", "/graphql"):
        if lowered.endswith(suffix):
            return base[: len(base) - len(suffix)]
    return base


def host_of(endpoint):
    try:
        return (urllib.parse.urlsplit(endpoint).hostname or "").lower()
    except ValueError:
        return ""


def requests_per_minute(box):
    """The source's request cap: its own value, else Stash's default."""
    try:
        limit = int(box.get("max_requests_per_minute") or 0)
    except (TypeError, ValueError):
        limit = 0
    return limit if limit > 0 else DEFAULT_MAX_REQUESTS_PER_MINUTE


def source_key(endpoint):
    """The identity both pacing clocks share: the source's base URL."""
    return _base(str(endpoint or "")).lower()


def _wait_for_slot(box):
    """Space requests to one source; returns how long this one waited, in ms.

    Stash limits each stash-box on its own (`max_requests_per_minute`, one
    request at a time), so the slot is keyed by the endpoint and the interval
    is that source's minute divided down.
    """
    key = source_key(box)
    interval = pacer.gap_ms(requests_per_minute(box)) / 1000.0
    last = _last_request.get(key, 0.0)
    wait = interval - (time.monotonic() - last)
    if wait > 0:
        time.sleep(wait)
    else:
        wait = 0.0
    _last_request[key] = time.monotonic()
    return int(max(0.0, wait) * 1000)


def _retry_after(headers):
    value = headers.get("Retry-After") if headers else None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(seconds, 30.0))


def _elapsed_ms(started):
    return int((time.monotonic() - started) * 1000)


def _record(endpoint, op, attempt, wait_ms, duration_ms, **fields):
    """One attempt into the request log (best effort, never raises)."""
    request_log.record(
        endpoint=endpoint,
        op=op,
        attempt=attempt,
        wait_ms=wait_ms,
        duration_ms=duration_ms,
        **fields
    )


def _input_paging(scene_input):
    """The page the input asks for, when it asks for one."""
    if not isinstance(scene_input, dict):
        return None, None
    page = scene_input.get("page")
    per_page = scene_input.get("per_page")
    return (
        page if isinstance(page, int) else None,
        per_page if isinstance(per_page, int) else None,
    )


def _page_summary(field, items_key):
    """How many entities a page returned, and the source's total."""

    def summarize(data):
        value = (data or {}).get(field) or {}
        return {
            "returned": len(value.get(items_key) or []),
            "total": value.get("count"),
        }

    return summarize


def _found_summary(field):
    """A single-entity lookup: one row or none."""

    def summarize(data):
        return {"returned": 1 if (data or {}).get(field) else 0}

    return summarize


def query(
    box,
    query_text,
    variables=None,
    timeout=DEFAULT_TIMEOUT,
    op="graphql",
    page=None,
    per_page=None,
    summarize=None,
):
    """One GraphQL call, retried while the source says to wait.

    Returns the `data` object. Everything else raises `BoxError`, whose message
    is what the reader sees: an auth failure says so instead of surfacing as a
    generic network error.

    Every HTTP attempt is written to the request log (store/requests.py): what
    was asked (`op`, `page`, `per_page`, a variables summary), what it cost and
    — through `summarize` — how many entities came back.
    """
    # Outside a Stash job, hand the request to a one-request task so the job
    # queue serializes it. Inside a job (Sync/Scan/Request) this is direct:
    # that process already holds the queue, and waiting for a nested job would
    # deadlock. The task writes the request log; the caller's `summarize` is
    # not serializable across the task, so routed rows carry no returned/total.
    from . import routing as source_routing

    if source_routing.should_route():
        return source_routing.fetch(
            box,
            query_text,
            variables,
            timeout=timeout,
            op=op,
            page=page,
            per_page=per_page,
        )

    endpoint = str(box.get("endpoint") or "").strip()
    if not endpoint:
        raise BoxError("config", "source has no endpoint")
    # The request goes to the reader's URL as written: the endpoint key is
    # lowercased for identity, but a proxy path may be case-sensitive.
    url = box.get("url") or endpoint
    payload = json.dumps(
        {"query": query_text, "variables": variables or {}}
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        # Stash's own user agent keeps a source's rate limiting honest about
        # which client this is.
        "User-Agent": "stashDiscoverLite",
    }
    api_key = str(box.get("api_key") or box.get("apiKey") or "").strip()
    if api_key:
        headers["ApiKey"] = api_key

    attempt = 1
    while True:
        wait_ms = _wait_for_slot(box)
        started = time.monotonic()
        request = urllib.request.Request(
            url, data=payload, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                status = getattr(response, "status", 200)
            body = raw.decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as error:
            raw = error.read() if error.fp else b""
            body = raw.decode("utf-8", errors="replace")
            if error.code == 429 and attempt <= MAX_RETRIES:
                wait = _retry_after(error.headers)
                retry_wait = wait if wait is not None else 2.0 ** attempt
                _record(
                    endpoint,
                    op,
                    attempt,
                    wait_ms,
                    _elapsed_ms(started),
                    status=error.code,
                    outcome="retry",
                    size=len(raw) if raw else len(body),
                    page=page,
                    per_page=per_page,
                    variables=variables,
                    retry_wait_ms=int(retry_wait * 1000),
                )
                attempt += 1
                time.sleep(retry_wait)
                continue
            if error.code in (401, 403):
                message = (
                    "Auth failed — check this source's API key"
                    " (HTTP {})".format(error.code)
                )
                kind = "auth"
            elif error.code == 429:
                message = "HTTP 429, retried {}x".format(attempt - 1)
                kind = "ratelimit"
            else:
                message = "HTTP {}: {}".format(error.code, body[:200])
                kind = "http"
            _record(
                endpoint,
                op,
                attempt,
                wait_ms,
                _elapsed_ms(started),
                status=error.code,
                outcome=kind,
                size=len(raw) if raw else len(body),
                page=page,
                per_page=per_page,
                variables=variables,
                error=message,
            )
            raise BoxError(kind, message) from error
        except urllib.error.URLError as error:
            message = str(error.reason or error)
            _record(
                endpoint,
                op,
                attempt,
                wait_ms,
                _elapsed_ms(started),
                status=0,
                outcome="network",
                page=page,
                per_page=per_page,
                variables=variables,
                error=message,
            )
            raise BoxError("network", message) from error
        except Exception as error:  # a timeout surfaces as OSError here
            message = "{}: {}".format(type(error).__name__, error)
            _record(
                endpoint,
                op,
                attempt,
                wait_ms,
                _elapsed_ms(started),
                status=0,
                outcome="network",
                page=page,
                per_page=per_page,
                variables=variables,
                error=message,
            )
            raise BoxError("network", message) from error

    try:
        parsed = json.loads(body)
    except ValueError as error:
        _record(
            endpoint,
            op,
            attempt,
            wait_ms,
            _elapsed_ms(started),
            status=status,
            outcome="parse",
            size=len(body),
            page=page,
            per_page=per_page,
            variables=variables,
            error="non-JSON response",
        )
        raise BoxError("parse", "non-JSON response") from error
    if isinstance(parsed, dict) and parsed.get("errors"):
        message = json.dumps(parsed["errors"])[:300]
        _record(
            endpoint,
            op,
            attempt,
            wait_ms,
            _elapsed_ms(started),
            status=status,
            outcome="graphql",
            size=len(body),
            page=page,
            per_page=per_page,
            variables=variables,
            error=message,
        )
        raise BoxError("graphql", message)
    data = (parsed or {}).get("data") or {}
    counts = {}
    if summarize is not None:
        try:
            counts = summarize(data) or {}
        except Exception:
            counts = {}
    _record(
        endpoint,
        op,
        attempt,
        wait_ms,
        _elapsed_ms(started),
        status=status,
        outcome="ok",
        size=len(body),
        page=page,
        per_page=per_page,
        returned=counts.get("returned"),
        total=counts.get("total"),
        variables=variables,
    )
    return data


def scene_page(box, scene_input, timeout=DEFAULT_TIMEOUT):
    """One page of scenes, in the source's order."""
    page, per_page = _input_paging(scene_input)
    data = query(
        box,
        "query($input:SceneQueryInput!){queryScenes(input:$input){count"
        " scenes{" + SCENE_FIELDS + "}}}",
        {"input": scene_input},
        timeout,
        op="queryScenes",
        page=page,
        per_page=per_page,
        summarize=_page_summary("queryScenes", "scenes"),
    )
    return data.get("queryScenes") or {}


def scene_count(box, scene_input, timeout=DEFAULT_TIMEOUT):
    """How many scenes the source says match, without fetching any of them."""
    data = query(
        box,
        "query($input:SceneQueryInput!){queryScenes(input:$input){count}}",
        {"input": scene_input},
        timeout,
        op="queryScenes.count",
        summarize=lambda value: {
            "total": ((value or {}).get("queryScenes") or {}).get("count")
        },
    )
    return int((data.get("queryScenes") or {}).get("count") or 0)


def search_scenes(box, term, page=1, per_page=100, timeout=DEFAULT_TIMEOUT):
    """The source's own full-text search: one request, count and page.

    `searchScenes` matches every token against the scene's title, code, date,
    performers and studio (including aliases), so one term finds a code, a
    performer or a studio alike. The rows come back relevance-ranked; the
    count is the source's total for the term, not the page's length.
    """
    data = query(
        box,
        "query($term:String!,$page:Int,$perPage:Int){"
        "searchScenes(term:$term,page:$page,per_page:$perPage){count"
        " scenes{" + SCENE_FIELDS + "}}}",
        {"term": term, "page": page, "perPage": per_page},
        timeout,
        op="searchScenes",
        page=page,
        per_page=per_page,
        summarize=_page_summary("searchScenes", "scenes"),
    )
    return data.get("searchScenes") or {}


def scene_detail(box, scene_id, timeout=DEFAULT_TIMEOUT):
    data = query(
        box,
        "query($id:ID!){findScene(id:$id){" + SCENE_FIELDS + "}}",
        {"id": scene_id},
        timeout,
        op="findScene",
        summarize=_found_summary("findScene"),
    )
    return data.get("findScene")


def performer_detail(box, performer_id, timeout=DEFAULT_TIMEOUT):
    """One performer's full record, as the source has it."""
    data = query(
        box,
        "query($id:ID!){findPerformer(id:$id){" + PERFORMER_FIELDS + "}}",
        {"id": performer_id},
        timeout,
        op="findPerformer",
        summarize=_found_summary("findPerformer"),
    )
    return data.get("findPerformer")


def performers_by_ids(box, performer_ids, timeout=DEFAULT_TIMEOUT):
    """Several performers' full records in one request.

    `findPerformers(ids:)` is a root query beside the paged `queryPerformers`;
    a source that predates it answers a GraphQL validation error, and the
    caller treats that as "this source cannot be warmed" (see
    `services/performer_profiles.py`).
    """
    ids = [str(item).strip() for item in performer_ids or [] if str(item).strip()]
    if not ids:
        return []
    data = query(
        box,
        "query($ids:[ID!]!){findPerformers(ids:$ids){"
        + PERFORMER_FIELDS
        + "}}",
        {"ids": ids},
        timeout,
        op="findPerformers",
        summarize=lambda value: {
            "returned": len((value or {}).get("findPerformers") or [])
        },
    )
    return data.get("findPerformers") or []


# The studio page's full record. The catalog keeps the name and the logo; the
# aliases, the links and the parent relationship are only shown on the page.
# Stash-box studios have no details or tags field.
STUDIO_FIELDS = "id name aliases urls { url } parent { id name } images { url }"


# The tag page's full record. A stash-box tag carries a description, aliases
# and a category; it has no parents or children — those are a local idea.
TAG_FIELDS = "id name description aliases category { id name }"


def tag_detail(box, tag_id, timeout=DEFAULT_TIMEOUT):
    """One tag's full record, as the source has it."""
    data = query(
        box,
        "query($id:ID!){findTag(id:$id){" + TAG_FIELDS + "}}",
        {"id": tag_id},
        timeout,
        op="findTag",
        summarize=_found_summary("findTag"),
    )
    return data.get("findTag")


def studio_detail(box, studio_id, timeout=DEFAULT_TIMEOUT):
    """One studio's full record, as the source has it."""
    data = query(
        box,
        "query($id:ID!){findStudio(id:$id){" + STUDIO_FIELDS + "}}",
        {"id": studio_id},
        timeout,
        op="findStudio",
        summarize=_found_summary("findStudio"),
    )
    return data.get("findStudio")
