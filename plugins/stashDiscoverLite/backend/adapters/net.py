"""One HTTP helper shared by the services.

Returns `(status, body, headers)` and never raises: a refused connection comes
back as status 0 with the exception text as the body, which is what the
diagnostics page shows the user. `headers` is the response's own mapping on an
answer (an `email.message.Message`, which keeps Set-Cookie's repeated lines)
and an empty dict when the request could not be made; callers that read a
specific header treat both.
"""


def request(url, method="GET", data=None, headers=None, timeout=30):
    # urllib plus the http/email stack behind it is the single most expensive
    # import on a cold start; a process that only reads the store (the catalog
    # imports the scraper engine, which imports this module) never needs it.
    import urllib.error
    import urllib.parse
    import urllib.request

    # The caller's dict is theirs: a request may add a header to its own copy,
    # and a dict reused for the next call must not carry it.
    req_headers = dict(headers or {})
    req_data = None
    if data is not None:
        if isinstance(data, dict):
            req_data = urllib.parse.urlencode(data).encode("utf-8")
            req_headers.setdefault(
                "Content-Type", "application/x-www-form-urlencoded"
            )
        else:
            req_data = data.encode("utf-8") if isinstance(data, str) else data
    try:
        req = urllib.request.Request(
            url, data=req_data, headers=req_headers, method=method
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return (
                resp.status,
                resp.read().decode("utf-8", errors="replace"),
                resp.headers,
            )
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        return e.code, body, (e.headers or {})
    except Exception as e:
        # The construction above is inside the guard too: a malformed URL is
        # as un-raisable here as a refused connection.
        return 0, str(e), {}
