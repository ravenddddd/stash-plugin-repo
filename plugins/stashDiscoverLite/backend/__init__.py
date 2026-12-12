"""The plugin's server half.

Stash runs `stashDiscoverLite.py` once per `runPluginOperation` call: a fresh
process reads one JSON fragment from stdin, writes one JSON line to stdout and
exits. There is no daemon, no shared connection and no lifecycle, so this
package stays a plain stdlib module tree rather than a service.

Layers, top to bottom:

    entry       the process boundary: mode dispatch and the resident worker
    core        protocol, errors, messages, settings, log, progress, urls
    adapters    Stash's GraphQL API and SQLite file, outbound HTTP
    ops         one module per mode or store op; reads the input, calls services
    services    sources, indexers, downloaders, import and scrapers (network)
    store       the plugin's own SQLite database (SQL only)

Two rules keep the layers apart: a handler returns a value or raises
`PluginError` (it never prints), and nothing below `ops` knows about the
frontend's args. The backend holds no human text: messages travel as
`{"code", "params"}` and the frontend's catalogs own the four languages.
"""

PLUGIN_ID = "stashDiscoverLite"
MANIFEST = PLUGIN_ID + ".yml"
