"""The Stash instance this process was started by.

Stash starts a plugin process with a signed session cookie in the fragment it
passes on stdin; it also accepts an API key header. Both quirks are handled
here — the cookie, and the bind address it reports — so the rest of the
backend just calls `graphql`.
"""

import json

from .. import PLUGIN_ID

# Stash's per-source request cap (0 means its default, 240) arrived in
# 2026-10; an older host rejects the field, and the list still matters.
# `plugins` rides along so a caller that needs both the boxes and the plugin
# configuration pays one Stash round trip, not two.
_BOX_QUERY = (
    "query{configuration{general{stashBoxes{name endpoint api_key"
    " max_requests_per_minute}} plugins}}"
)
_BOX_QUERY_LEGACY = (
    "query{configuration{general{stashBoxes{name endpoint api_key}} plugins}}"
)


def _first(mapping, *keys):
    """The first of `keys` the mapping carries.

    The server connection is marshalled from Go without json tags, so its
    keys may come capitalized (`Host`) or as the browser spells them
    (`host`); the same two spellings are accepted for every field below.
    """
    for key in keys:
        value = mapping.get(key)
        if value not in (None, ""):
            return value
    return None


class StashApi:
    def __init__(self, fragment):
        fragment = fragment if isinstance(fragment, dict) else {}
        conn = fragment.get("server_connection", {}) or {}
        self._scheme = _first(conn, "scheme", "Scheme") or "http"
        self._host = _first(conn, "host", "Host") or "localhost"
        # Stash may report its bind address (0.0.0.0 / ::) which is not
        # connectable on Windows (WinError 10049) — normalize to loopback.
        if self._host in ("0.0.0.0", "::", "[::]", ""):
            self._host = "127.0.0.1"
        self._port = _first(conn, "port", "Port") or 9999
        self._apikey = _first(conn, "apikey", "ApiKey") or ""
        cookie = _first(
            conn, "SessionCookie", "sessionCookie", "session_cookie"
        ) or {}
        cname = _first(cookie, "name", "Name") or ""
        cvalue = _first(cookie, "value", "Value") or ""
        self._cookie_header = f"{cname}={cvalue}" if cname and cvalue else ""
        # The configuration reads below are immutable for one process's
        # lifetime; a read asks for them once and reuses the answer, which
        # saves a GraphQL round trip on every call that needs one.
        self._config = None
        self._boxes = None
        self._database_path = None

    def graphql(self, query, variables=None):
        # urllib (and the http/email stack it drags in) costs more to import
        # than most plugin calls take to run; only a real request pays for it.
        import urllib.error
        import urllib.request

        url = f"{self._scheme}://{self._host}:{self._port}/graphql"
        payload = {"query": query}
        if variables:
            payload["variables"] = variables
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._cookie_header:
            headers["Cookie"] = self._cookie_header
        if self._apikey:
            headers["ApiKey"] = self._apikey
        try:
            req = urllib.request.Request(
                url, data=data, headers=headers, method="POST"
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:300]
            except Exception:  # noqa: BLE001 - the status alone still helps
                detail = ""
            raise RuntimeError(
                "Stash GraphQL request failed (HTTP {}): {}".format(
                    e.code, detail
                )
            ) from e
        try:
            body = json.loads(text)
        except ValueError as error:
            # A login page, a proxy's HTML or a truncated answer: the status
            # was 200 but this is not GraphQL.
            raise RuntimeError(
                "Stash GraphQL returned non-JSON: {}".format(text[:300])
            ) from error
        if body.get("errors"):
            raise RuntimeError(f"GQL error: {body['errors']}")
        # `"data": null` is a legal answer (a mutation that changed nothing);
        # callers expect a mapping either way.
        return body.get("data") or {}

    def stash_boxes(self):
        """The stash-box sources Stash is configured with.

        The same list the page reads for its own panels; the crawl needs it for
        the endpoint, the API key and the source's request cap, and reading it
        here means the page never has to hand a key over.
        """
        if self._boxes is not None:
            return self._boxes
        try:
            data = self.graphql(_BOX_QUERY)
        except RuntimeError as error:
            # The field is newer than some hosts; the field-name check keeps a
            # validation error about it from being retried as a transport one.
            if "Cannot query field" not in str(error):
                raise
            if "max_requests_per_minute" not in str(error):
                raise
            data = self.graphql(_BOX_QUERY_LEGACY)
        configuration = data.get("configuration") or {}
        if self._config is None:
            plugins = configuration.get("plugins") or {}
            self._config = plugins.get(PLUGIN_ID, {}) or {}
        boxes = (configuration.get("general") or {}).get("stashBoxes") or []
        out = []
        for box in boxes:
            if not box.get("endpoint"):
                continue
            try:
                limit = int(box.get("max_requests_per_minute") or 0)
            except (TypeError, ValueError):
                limit = 0
            out.append(
                {
                    "name": box.get("name") or "",
                    "endpoint": str(box.get("endpoint") or "").strip(),
                    "api_key": str(box.get("api_key") or "").strip(),
                    "max_requests_per_minute": limit if limit > 0 else 0,
                }
            )
        self._boxes = out
        return out

    def database_path(self):
        """The SQLite file this Stash is using, as Stash sees it.

        The plugin process is a child of Stash on the same host, so the path is
        readable here. It is asked for rather than assumed: the database can be
        moved with the `database` setting, and the default (`<config dir>/
        stash-go.sqlite`) is only a default.
        """
        if self._database_path is not None:
            return self._database_path
        data = self.graphql("query{configuration{general{databasePath}}}")
        general = ((data.get("configuration") or {}).get("general")) or {}
        self._database_path = str(general.get("databasePath") or "").strip()
        return self._database_path

    def run_plugin_task(self, task, args=None, description=None):
        """Queue a job in Stash's own JobManager and return its id."""
        data = self.graphql(
            "mutation($id:ID!,$t:String,$d:String,$m:Map)"
            "{runPluginTask(plugin_id:$id,task_name:$t,description:$d,"
            "args_map:$m)}",
            {
                "id": PLUGIN_ID,
                "t": task,
                "d": description,
                "m": args or {},
            },
        )
        return data.get("runPluginTask")

    def job_queue(self):
        """The jobs Stash is running or waiting to run."""
        data = self.graphql("query{jobQueue{id description status}}")
        return data.get("jobQueue") or []

    def find_job(self, job_id):
        """One job's status and error, or None when Stash no longer knows it."""
        data = self.graphql(
            "query($id:ID!){findJob(input:{id:$id}){status error}}",
            {"id": str(job_id or "")},
        )
        return data.get("findJob") or None

    def config(self):
        # configuration.plugins is a PluginConfigMap (a JSON object keyed by
        # plugin id), not a typed object with subfields.
        if self._config is not None:
            return self._config
        data = self.graphql("query{configuration{plugins}}")
        plugins = ((data.get("configuration") or {}).get("plugins")) or {}
        self._config = plugins.get(PLUGIN_ID, {}) or {}
        return self._config
