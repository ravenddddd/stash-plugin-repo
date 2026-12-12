"""The media-scraper chain, as the settings page lists it.

Rules are ordered and the first one that answers provides a scene's shots or
trailer. This op is a read of that chain: each rule's media, the shots cache
policy and the media hosts. A shots probe URL rides along (`probe.frontend.url`
in the rule file, a real image on the host) so the settings page can run the
same browser check the modal uses before anything has been scraped; a trailer
has hosts only, because the backend always downloads it.
"""

import concurrent.futures
import json

from ..adapters import net
from ..core import urls
from ..services import scrapers

CHECK_TIMEOUT_S = 6
# Some hosts answer 403 to anything that is not browser-shaped; a status is
# all this check wants. A failed connection hands back the exception text,
# which the settings page shows as the badge's tooltip — long enough to name
# the cause, short enough not to fill the page.
CHECK_DETAIL_MAX = 300
CHECK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
)


def _samples(conn, limit=2000, wanted=None):
    """One stored media URL per host, shots first.

    A bare host root is not always an endpoint (`pics.dmm.co.jp/` and
    `dt18.com/` refuse it while their media paths answer), so the connectivity
    check should use a real file. A still is preferred over a preview: the
    preview URL is signed and may have expired.

    The pools hold the upstream URL of every file the plugin downloaded, and
    they outlive a scene row (a rebuilt catalog drops one without touching a
    stored file), so they answer first; the scene rows are the fallback.

    `wanted` narrows the scan to the hosts about to be probed, and stops it
    once each has a URL — a single-host re-test reads no further.
    """
    seen = {"shots": {}, "trailer": {}}
    missing = {str(host or "").strip().lower() for host in wanted or ()}

    def covers(host):
        """Whether this host answers for a wanted suffix (or none is wanted)."""
        if not missing:
            return True
        return any(
            host == item or host.endswith("." + item) for item in missing
        )

    def add(media, url):
        if not isinstance(url, str) or not url.startswith("http"):
            return
        host = urls.host_of(url)
        if not host or not covers(host):
            return
        if host in seen[media]:
            return
        seen[media][host] = url
        if missing:
            for item in list(missing):
                if host == item or host.endswith("." + item):
                    missing.discard(item)

    for media, table in (("shots", "shot_files"), ("trailer", "trailer_files")):
        for (url,) in conn.execute(
            "SELECT source_url FROM {} WHERE status='ok'"
            " AND source_url LIKE 'http%'"
            " ORDER BY accessed_at DESC LIMIT ?".format(table),
            (limit,),
        ).fetchall():
            add(media, url)
            if wanted and not missing:
                break
        if wanted and not missing:
            break

    rows = conn.execute(
        "SELECT shots_json, trailer_url FROM scenes"
        " WHERE shots_json != '[]' OR trailer_url != '' LIMIT ?",
        (limit,),
    ).fetchall()
    for shots_json, trailer_url in rows:
        if wanted and not missing:
            break
        try:
            shots = json.loads(shots_json or "[]")
        except ValueError:
            shots = []
        for url in shots:
            add("shots", url)
        add("trailer", trailer_url)
    return seen


def _frontend_probe(rule, hosts=()):
    """The probe URL a rule declares for the browser check, if any.

    It must sit on a host the rule lists: a probe keeps its verdict for the
    whole host, and a URL elsewhere would answer for the wrong one.
    """
    probe = (rule.get("probe") or {}).get("frontend") or {}
    url = str(probe.get("url") or "").strip()
    if not url.startswith("http"):
        return ""
    if hosts and not scrapers.host_matches(url, hosts):
        return ""
    return url


def list_rules(conn, _payload, plugin_dir=None, stash=None):
    """The ordered rules with their media, policy, hosts and probe URL."""
    disabled = scrapers.current_chain()["disabled"]
    rules = []
    for rule in scrapers.load_rules(plugin_dir or "", include_disabled=True):
        ident = str(rule.get("id") or "")
        entry = {
            "id": ident,
            "name": str(rule.get("name") or ident),
            "order": int(rule.get("order") or 100),
            "enabled": ident not in disabled,
        }
        shots = rule.get("shots")
        if shots:
            hosts = [str(host) for host in shots.get("hosts") or []]
            cache = str(shots.get("cache") or "auto")
            entry["shots"] = {
                "cache": cache,
                "hosts": hosts,
                "sample": _frontend_probe(rule, hosts) if cache == "auto" else "",
            }
        trailer = rule.get("trailer")
        if trailer:
            entry["trailer"] = {
                "hosts": [str(host) for host in trailer.get("hosts") or []],
            }
        rules.append(entry)
    return {"rules": rules}


def _rule_hosts(rule):
    for media in ("shots", "trailer"):
        spec = rule.get(media) or {}
        for host in spec.get("hosts") or []:
            value = str(host or "").strip().lstrip(".")
            if value:
                yield value


def _probe_url(host, samples, declared=None):
    """A stored file on the host, the rule's declared probe URL, or its root.

    A bare root is not always an endpoint (an apex may refuse TLS while its
    media subdomains answer), so a rule's `probe.frontend.url` is preferred
    once nothing downloaded yet matches the host.
    """
    for media in ("shots", "trailer"):
        for url in samples[media].values():
            if scrapers.host_matches(url, [host]):
                return url
    url = (declared or {}).get(host)
    if url:
        return url
    return "https://" + host + "/"


def _check_host(target):
    host, url = target
    status, body, _headers = net.request(
        url,
        method="HEAD",
        headers={"User-Agent": CHECK_UA},
        timeout=CHECK_TIMEOUT_S,
    )
    # Any HTTP answer proves the Stash host can reach it; status 0 is the
    # connection that never happened, and the body is why (net.request keeps
    # the exception there).
    verdict = {"ok": status != 0, "status": status}
    if status == 0:
        detail = str(body or "").strip()[:CHECK_DETAIL_MAX]
        if detail:
            verdict["detail"] = detail
    return host, verdict


def check_rules(conn, payload, plugin_dir=None, stash=None):
    """Reach each media host from the Stash host, one HEAD apiece.

    `payload.hosts` narrows the pass to the hosts the caller has no answer
    for; a caller that omits it (the settings button) checks every declared
    host.
    """
    hosts = []
    declared = {}
    for rule in scrapers.load_rules(plugin_dir or "", include_disabled=True):
        rule_hosts = list(_rule_hosts(rule))
        probe = _frontend_probe(rule, rule_hosts)
        for host in rule_hosts:
            if host not in hosts:
                hosts.append(host)
            if probe and host not in declared:
                declared[host] = probe
    if not hosts:
        return {"hosts": {}}
    wanted = payload.get("hosts")
    if isinstance(wanted, list):
        requested = {
            str(host or "").strip().lstrip(".") for host in wanted
        }
        hosts = [host for host in hosts if host in requested]
    if not hosts:
        return {"hosts": {}}
    # The samples are only needed for the hosts actually probed.
    samples = _samples(conn, wanted=hosts)
    targets = [(host, _probe_url(host, samples, declared)) for host in hosts]
    # A blocked host costs the timeout; four at a time keeps the page waiting
    # for one round instead of one per host.
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(pool.map(_check_host, targets))
    return {"hosts": results}
