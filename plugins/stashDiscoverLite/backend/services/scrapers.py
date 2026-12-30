"""The media scrapers: shots and trailers from ordered rule files.

Rules are authored as YAML and compiled to JSON by the build, so the runtime
needs no YAML library. A rule matches a scene link, fetches named requests,
extracts values (a small JSON path or a regular expression), post-processes
them, and reports what it can provide. The ordered list is global; the first
non-empty result per media wins.

The rule's `probe.backend` request runs first and a failure skips the rule.
`probe.frontend.url` is a public still the settings page can load to decide
whether this browser reaches the host; the shots `cache: auto` turns the
browser-side probe on, and `shots.fetch` answers with the policy so the page
can run it. Only shots have a cache policy: Stash's CSP allows images from any
host but keeps media to `blob:`/`self`, so a trailer is always downloaded by
the backend.

The only dependency at import time is the stdlib. A future `html.xpath`
extractor may lazily import lxml; nothing else here needs a third-party
package.
"""

import json
import os
import re
import urllib.parse

from ..adapters import net
from ..core import log

RULES_DIR = "assets/scrapers"
REQUEST_TIMEOUT_S = 25

_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")
# One parse per process, plugin dir and chain override: a sync pass asks per
# row, and a process never changes its settings.
_RULES: dict = {}
# The `match` patterns, compiled once per process.
_MATCHES: dict = {}
# The reader's order and disabled rules, from the `scraperChain` setting.
# Every plugin call is its own process, so one value per process is enough;
# the entry points set it before any rule is read (`set_chain`).
_CHAIN = {"order": [], "disabled": set()}
# The media scope (`mediaScope`): all, shots, trailers or off. Unset means
# all.
_MEDIA_SCOPE = "all"
# How shots are delivered (`shotsRoute`): auto with a direct or cache bias,
# or one route only. Unset probes, then caches.
_SHOTS_ROUTE = "prefer-direct"
_ROUTES = ("prefer-direct", "prefer-cache", "direct", "cache")


def rules_path(plugin_dir):
    return os.path.join(plugin_dir, RULES_DIR)


def chain_from_config(config):
    """The `scraperChain` setting as `{order, disabled}`."""
    raw = (config or {}).get("scraperChain")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    order = []
    for item in raw.get("order") or []:
        value = str(item or "").strip()
        if value and value not in order:
            order.append(value)
    disabled = {
        str(item or "").strip()
        for item in raw.get("disabled") or []
        if str(item or "").strip()
    }
    return {"order": order, "disabled": disabled}


def set_media(config):
    """The media scope and the shot route."""
    global _MEDIA_SCOPE, _SHOTS_ROUTE
    raw = str((config or {}).get("mediaScope") or "").strip().lower()
    _MEDIA_SCOPE = raw if raw in ("all", "shots", "trailers", "off") else "all"
    raw_route = str((config or {}).get("shotsRoute") or "").strip().lower()
    _SHOTS_ROUTE = (
        raw_route if raw_route in _ROUTES else "prefer-direct"
    )


def shots_route():
    return _SHOTS_ROUTE


def shots_enabled():
    return _MEDIA_SCOPE in ("all", "shots")


def trailers_enabled():
    return _MEDIA_SCOPE in ("all", "trailers")


def set_config(config):
    """Applies both the chain override and the media switch."""
    set_chain(chain_from_config(config))
    set_media(config)


def set_chain(chain):
    """Sets the process's override; tests and entry points call this once."""
    global _CHAIN
    if not isinstance(chain, dict):
        chain = {}
    _CHAIN = {
        "order": [
            str(item)
            for item in chain.get("order") or []
            if str(item or "").strip()
        ],
        "disabled": {
            str(item)
            for item in chain.get("disabled") or []
            if str(item or "").strip()
        },
    }


def current_chain():
    """The override in force, for the settings read."""
    return {
        "order": list(_CHAIN["order"]),
        "disabled": set(_CHAIN["disabled"]),
    }


def load_rules(plugin_dir, include_disabled=False):
    """The rule files in the reader's order; a broken file is skipped.

    Disabled rules are left out unless `include_disabled` is set (the settings
    page still has to list them). Unlisted ids follow the listed ones in the
    rule's own `order`, so a built-in added by an update appears at its place.
    """
    key = (
        plugin_dir or "",
        tuple(_CHAIN["order"]),
        tuple(sorted(_CHAIN["disabled"])),
        bool(include_disabled),
    )
    if key in _RULES:
        return _RULES[key]
    root = rules_path(plugin_dir)
    rules = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        _RULES[key] = rules
        return rules
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(root, name), encoding="utf-8") as handle:
                rule = json.load(handle)
        except (OSError, ValueError) as exc:
            log.warn(f"scraper rule {name}: {exc}")
            continue
        if isinstance(rule, dict) and rule.get("id"):
            rules.append(rule)
    rank = {ident: index for index, ident in enumerate(_CHAIN["order"])}

    def sort_key(rule):
        ident = str(rule["id"])
        if ident in rank:
            return (0, rank[ident], 0, "")
        return (1, int(rule.get("order") or 100), 0, ident)

    rules.sort(key=sort_key)
    if not include_disabled:
        rules = [
            rule
            for rule in rules
            if str(rule["id"]) not in _CHAIN["disabled"]
        ]
    _RULES[key] = rules
    return rules


def _url_of(item):
    return str(item.get("url") if isinstance(item, dict) else item or "")


def match_rule(rule, urls):
    """`(link, groups)` for the first link a rule's patterns match, or None."""
    compiled = _patterns(rule)
    for item in urls or []:
        url = _url_of(item)
        for pattern in compiled:
            found = pattern.search(url)
            if found:
                return url, found.groupdict()
    return None


def manual_link_allowed(plugin_dir, link):
    """Whether a caller-supplied link is a public page one rule names.

    The rules' match patterns are deliberately loose (a link from the box is
    trusted to carry the source's page), so a manual link has to prove its
    host is the rule's own domain before a `page` request may fetch it. Every
    rule's page pattern starts at the matched host, so the match has to begin
    inside the host part, at its start or after a dot.
    """
    url = str(link or "").strip()
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip(".").lower()
    if not host:
        return False
    lower = url.lower()
    scheme_end = lower.find("://")
    if scheme_end < 0:
        return False
    host_start = lower.find(host, scheme_end + 3)
    if host_start < 0:
        return False
    host_end = host_start + len(host)
    for rule in load_rules(plugin_dir or ""):
        for pattern in _patterns(rule):
            found = pattern.search(url)
            if not found:
                continue
            start = found.start()
            if not (host_start <= start < host_end):
                continue
            if start > host_start and lower[start - 1] != ".":
                continue
            if host.endswith(lower[start:host_end]):
                return True
    return False


def _patterns(rule):
    """The rule's `match` patterns, compiled once per process."""
    key = tuple(str(pattern) for pattern in rule.get("match") or [])
    compiled = _MATCHES.get(key)
    if compiled is None:
        compiled = []
        for pattern in key:
            try:
                compiled.append(re.compile(pattern))
            except re.error:
                continue
        _MATCHES[key] = compiled
    return compiled


def _fill(template, ctx):
    return _PLACEHOLDER_RE.sub(
        lambda match: str(ctx.get(match.group(1), "")), str(template or "")
    )


def _http(url, headers=None, ajax=False):
    extra = dict(headers or {})
    if ajax:
        extra.setdefault("X-Requested-With", "XMLHttpRequest")
    status, body, _ = net.request(url, headers=extra, timeout=REQUEST_TIMEOUT_S)
    if status != 200:
        raise ValueError(f"HTTP {status}: {body[:120]}")
    return body


def _cookie_applies(spec, url):
    """Whether a declared cookie belongs on this request's URL."""
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
    except ValueError:
        return False
    try:
        declared = urllib.parse.urlsplit(str(spec.get("url") or ""))
    except ValueError:
        declared = None
    domain = str(
        spec.get("domain") or (declared.hostname if declared else "") or ""
    ).strip().lower()
    if not domain or not host:
        return False
    if domain.startswith("."):
        if host != domain[1:] and not host.endswith(domain):
            return False
    elif host != domain:
        return False
    return path.startswith(str(spec.get("path") or "/"))


def _session_request(rule, url, headers, ajax, cookies):
    """A request with the rule's declared cookies and one-shot overrides."""
    session = rule.get("session") or {}
    merged = {
        str(name): str(value)
        for name, value in (session.get("headers") or {}).items()
    }
    merged.update(headers or {})
    pairs = {}
    for spec in session.get("cookies") or []:
        if not isinstance(spec, dict):
            continue
        name = str(spec.get("name") or "").strip()
        if name and _cookie_applies(spec, url):
            pairs[name] = str(spec.get("value") or "")
    for name, value in (cookies or {}).items():
        if str(name).strip():
            pairs[str(name)] = str(value)
    if pairs:
        merged["Cookie"] = "; ".join(
            f"{name}={value}" for name, value in pairs.items()
        )
    return _http(url, headers=merged, ajax=ajax)


def _fetch(rule, spec, ctx):
    """One request; named requests are fetched once per rule run."""
    if isinstance(spec, str):
        name = spec
        request = (rule.get("requests") or {}).get(name) or {}
    else:
        name = ""
        request = spec or {}
    cache = ctx.setdefault("_requests", {})
    key = f"{rule.get('id')}:{name}" if name else ""
    if key and key in cache:
        return cache[key]

    url = _fill(request.get("url"), ctx)
    headers = {
        str(header): _fill(value, ctx)
        for header, value in (request.get("headers") or {}).items()
    }
    if request.get("session") is True:
        body = _session_request(
            rule,
            url,
            headers,
            request.get("ajax") is True,
            request.get("cookies") or {},
        )
    else:
        body = _http(
            url,
            headers=headers,
            ajax=request.get("ajax") is True,
        )
    if key:
        cache[key] = body
    return body


def _json_values(data, path):
    current = [data]
    for part in str(path or "").split("."):
        multi = part.endswith("[*]")
        key = part[:-3] if multi else part
        nxt = []
        for node in current:
            if not isinstance(node, dict):
                continue
            value = node.get(key)
            if multi:
                if isinstance(value, list):
                    nxt.extend(value)
            elif value is not None:
                nxt.append(value)
        current = nxt
    return [value for value in current if isinstance(value, str)]


def _extract(spec, body):
    extract = spec.get("extract") or {}
    if "json" in extract:
        data = json.loads(body)
        return _json_values(data, extract["json"])
    if "html_regex" in extract:
        pattern = str(extract["html_regex"] or "")
        try:
            found = re.findall(pattern, body)
        except re.error:
            return []
        values = []
        for item in found:
            if isinstance(item, tuple):
                item = item[0] if item else ""
            if isinstance(item, str) and item:
                values.append(item)
        return values
    return []


def _post(values, spec):
    post = spec.get("post") or {}
    # Rules write `$1`; Python's re.sub wants `\1`. The template and the
    # compiled patterns do not change per value, so both are prepared once.
    steps = []
    for step in post.get("replace") or []:
        regex = str(step.get("regex") or "")
        if not regex:
            continue
        with_ = re.sub(
            r"\$(\d+)",
            lambda match: "\\" + match.group(1),
            str(step.get("with") or ""),
        )
        try:
            steps.append((re.compile(regex), with_))
        except re.error:
            continue
    out = []
    for value in values:
        text = value
        for pattern, with_ in steps:
            text = pattern.sub(with_, text)
        if text:
            out.append(text)
    if post.get("unique"):
        seen = set()
        unique = []
        for value in out:
            if value in seen:
                continue
            seen.add(value)
            unique.append(value)
        out = unique
    limit = post.get("limit")
    if isinstance(limit, int) and limit > 0:
        out = out[:limit]
    return out


def _run_media(rule, spec, ctx):
    if "steps" in spec:
        values = []
        for step in spec.get("steps") or []:
            body = _fetch(
                rule,
                step.get("from") or step.get("request") or {},
                ctx,
            )
            values = _post(_extract(step, body), step)
            if not values:
                return []
            if step.get("as"):
                ctx[str(step["as"])] = values[0]
                continue
            return values
        return []
    body = _fetch(
        rule,
        spec.get("from") or spec.get("request") or {},
        ctx,
    )
    return _post(_extract(spec, body), spec)


def _probe(rule, ctx):
    """The rule's backend reachability check; a failure skips the rule."""
    probe = (rule.get("probe") or {}).get("backend") or {}
    name = probe.get("request") if isinstance(probe, dict) else ""
    if not name:
        return True
    try:
        _fetch(rule, str(name), ctx)
        return True
    except Exception:
        return False


def _fallback(rule, spec, ctx):
    """Builds and probes a media URL when the page no longer carries it.

    A rule can describe where the pieces live (`capture`) and the URL they
    form. A capture may be a list of attempts: a page link first, the stills
    as the fallback. The probe is a HEAD; a 2xx answer is the media URL.
    """
    fallback = spec.get("fallback") or {}
    if not fallback:
        return ""
    captures = fallback.get("capture") or {}
    template = str(fallback.get("url") or "")

    def specs_of(value):
        return value if isinstance(value, list) else [value]

    def of_source(value, source):
        return [
            item
            for item in specs_of(value)
            if isinstance(item, dict) and item.get("from") == source
        ]

    def capture(name, capture_spec):
        source = str(capture_spec.get("from") or "")
        pattern = str(capture_spec.get("regex") or "")
        if not pattern:
            return
        if source == "shots":
            values = [str(url) for url in ctx.get("_shots") or []]
        else:
            body = (ctx.get("_requests") or {}).get(
                "{}:{}".format(rule.get("id"), source)
            )
            if body is None:
                try:
                    body = _fetch(rule, source, ctx)
                except Exception:
                    body = ""
            values = [str(body)] if body else []
        for value in values:
            try:
                found = re.search(pattern, value)
            except re.error:
                found = None
            if found and found.groups():
                ctx[name] = found.group(1)
                return

    # The page/request attempts come first: they are already cached, and a
    # missing piece that only the page can supply means there is no path.
    for name, value in captures.items():
        if str(ctx.get(name) or ""):
            continue
        for capture_spec in specs_of(value):
            if not isinstance(capture_spec, dict):
                continue
            if capture_spec.get("from") == "shots":
                continue
            capture(str(name), capture_spec)
            if ctx.get(name):
                break
    for key in _PLACEHOLDER_RE.findall(template):
        if key == "url" or str(ctx.get(key) or "").strip():
            continue
        if of_source(captures.get(key), "shots"):
            continue
        return ""
    if (
        any(of_source(value, "shots") for value in captures.values())
        and not ctx.get("_shots")
        and rule.get("shots")
    ):
        try:
            ctx["_shots"] = _run_media(rule, rule["shots"], ctx)
        except Exception:
            ctx["_shots"] = []
    for name, value in captures.items():
        if str(ctx.get(name) or ""):
            continue
        for capture_spec in of_source(value, "shots"):
            capture(str(name), capture_spec)
            if ctx.get(name):
                break
    for key in _PLACEHOLDER_RE.findall(template):
        if key != "url" and not str(ctx.get(key) or "").strip():
            return ""
    url = _fill(template, ctx)
    if not url:
        return ""
    headers = {
        str(header): _fill(value, ctx)
        for header, value in (fallback.get("headers") or {}).items()
    }
    method = str(fallback.get("method") or "HEAD").upper()
    status, _body, _headers = net.request(
        url, method=method, headers=headers, timeout=REQUEST_TIMEOUT_S
    )
    return url if 200 <= status < 300 else ""


def _rule_context(rule, urls):
    match = match_rule(rule, urls)
    if not match:
        return None
    ctx = {"url": match[0]}
    ctx.update(match[1])
    return ctx


def find(plugin_dir, urls):
    """`(shots, trailer, shots_cache, source, matched_rule)` from the rules.

    `matched_rule` is the display name of the first usable shots rule the
    links matched, or of the first one the route closes (its shots are
    withheld, and `shots_cache` carries the policy); empty when none did.
    """
    shots = []
    trailer = ""
    shots_cache = ""
    source = ""
    matched_rule = ""
    closed_rule = ""
    for rule in load_rules(plugin_dir):
        ctx = _rule_context(rule, urls)
        if ctx is None:
            continue
        if not _probe(rule, ctx):
            continue
        # "none" means a shots rule answered with nothing; a rule that only
        # offers a trailer (DMM) leaves the shots source as "nosource". A rule
        # whose media needs the cache is not a shot source in direct-only mode.
        usable_shots = bool(rule.get("shots")) and _shots_rule_usable(rule)
        if usable_shots and not matched_rule:
            matched_rule = str(rule.get("name") or rule.get("id") or "")
        # A rule the route closes is still the rule behind the answer: name
        # it (and its policy) so the fetch says "withheld", not "no rule".
        if (
            rule.get("shots")
            and shots_enabled()
            and _route_closed(rule)
            and not closed_rule
        ):
            closed_rule = str(rule.get("name") or rule.get("id") or "")
        ctx["_shots"] = []
        if not shots and usable_shots:
            try:
                values = _run_media(rule, rule["shots"], ctx)
            except Exception as exc:
                log.warn(f"scraper {rule.get('id')} shots: {exc}")
                values = []
            ctx["_shots"] = values
            if values:
                shots = values
                shots_cache = str(rule["shots"].get("cache") or "auto")
                source = str(rule.get("id") or "")
        if not trailer and rule.get("trailer"):
            try:
                values = _run_media(rule, rule["trailer"], ctx)
            except Exception as exc:
                log.warn(f"scraper {rule.get('id')} trailer: {exc}")
                values = []
            if not values and rule["trailer"].get("fallback"):
                values = [
                    url
                    for url in [_fallback(rule, rule["trailer"], ctx)]
                    if url
                ]
            if values:
                trailer = values[0]
                source = source or str(rule.get("id") or "")
        if shots and trailer:
            break
    if not matched_rule and closed_rule:
        matched_rule = closed_rule
        # `_route_closed` only holds for `cache: always`.
        shots_cache = "always"
    return shots, trailer, shots_cache, source, matched_rule


def _first_matching_rule(plugin_dir, urls, accept=None):
    """The first loaded rule whose patterns hit a link, or None."""
    for rule in load_rules(plugin_dir):
        if accept is not None and not accept(rule):
            continue
        if _rule_context(rule, urls) is not None:
            return rule
    return None


def matching_rule(plugin_dir, urls):
    """`(id, name)` for the first shots rule that matches a link, or ("", "").

    A read that answered "none" from the store can still name the rule
    behind it without a request: the `match` patterns are local.
    """
    rule = _first_matching_rule(
        plugin_dir, urls, lambda item: bool(item.get("shots"))
    )
    if rule is None:
        return "", ""
    return str(rule.get("id") or ""), str(rule.get("name") or "")


def matches(plugin_dir, urls):
    """Whether any configured rule matches one of the scene's links."""
    return _first_matching_rule(plugin_dir, urls) is not None


def route_closed(policy):
    """Whether only the cache can serve this policy, and direct is set."""
    return str(policy or "auto") == "always" and _SHOTS_ROUTE == "direct"


def _route_closed(rule):
    """Whether the route closes this rule's shots."""
    return route_closed((rule.get("shots") or {}).get("cache"))


def _shots_rule_usable(rule):
    """Whether the route can deliver this rule's shots.

    A rule whose stills need the server cache (`cache: always`) cannot answer
    in direct-only mode; an `auto` rule can follow either route.
    """
    return shots_enabled() and not _route_closed(rule)


def has_shots_source(plugin_dir, urls):
    """Whether a usable rule that provides shots matches a scene link."""
    return (
        _first_matching_rule(
            plugin_dir,
            urls,
            lambda rule: bool(rule.get("shots")) and _shots_rule_usable(rule),
        )
        is not None
    )


def host_matches(url, hosts):
    """Whether a URL's host is one of the declared suffixes."""
    try:
        host = (urllib.parse.urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return False
    for item in hosts or []:
        suffix = str(item or "").strip().lower().lstrip(".")
        if suffix and (host == suffix or host.endswith("." + suffix)):
            return True
    return False


def shots_policy(plugin_dir, url):
    """The shots rule that owns an image URL's host, with its policy."""
    for rule in load_rules(plugin_dir):
        shots = rule.get("shots") or {}
        if host_matches(url, shots.get("hosts")):
            return {
                "rule": str(rule.get("id") or ""),
                "headers": dict(shots.get("headers") or {}),
                "cache": str(shots.get("cache") or "auto"),
            }
    return None


def image_headers(plugin_dir, url):
    """The download headers a shots rule asks for, or none."""
    policy = shots_policy(plugin_dir or "", url)
    return dict(policy["headers"]) if policy else {}


def shots_cache_for(plugin_dir, urls):
    """The cache policy for a row with no stored one.

    A rule with `shots.cache: always` owns the hosts it declares, so a stored
    URL on one of them still says the media can only come from the cache.
    """
    for url in urls or []:
        policy = shots_policy(plugin_dir or "", url)
        if policy and policy["cache"] == "always":
            return "always"
    return "auto"


def trailer_policy(plugin_dir, url):
    """The rule that owns a trailer URL's host, with its download headers."""
    for rule in load_rules(plugin_dir):
        trailer = rule.get("trailer") or {}
        if host_matches(url, trailer.get("hosts")):
            return {
                "rule": str(rule.get("id") or ""),
                "headers": dict(trailer.get("headers") or {}),
            }
    return None


def trailer_only(plugin_dir, urls):
    """The first trailer from the ordered rules, without asking for shots."""
    for rule in load_rules(plugin_dir):
        ctx = _rule_context(rule, urls)
        if ctx is None or not rule.get("trailer"):
            continue
        if not _probe(rule, ctx):
            continue
        fallback = rule["trailer"].get("fallback") or {}
        try:
            values = _run_media(rule, rule["trailer"], ctx)
        except Exception as exc:
            log.warn(f"scraper {rule.get('id')} trailer: {exc}")
            values = []
        if values:
            return values[0]
        if fallback:
            found = _fallback(rule, rule["trailer"], ctx)
            if found:
                return found
    return ""
