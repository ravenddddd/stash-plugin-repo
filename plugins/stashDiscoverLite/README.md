# stashDiscoverLite

A fork of [stashDiscover](https://github.com/k6cc/stash-jav-tools/tree/main/stashDiscover),
from k6cc's `stash-jav-tools` monorepo.

It finds scenes on the stash-box sources you configure that your library does
not own yet, and brings them into reach: a **Discover tab** on performer,
studio and tag pages, and a **Discover page** for the entities you follow and
what is trending.

## What it does

- A **Discover tab** on performer, studio and tag pages lists the source's
  scenes for that entity, with the same list chrome as Stash's own pages.
- A **Discover page** with four views: an overview of the sections you choose,
  the scene lists (subscribed, newest, trending, cached and search), the
  library's performers, and the download ledger.
- Follow performers, studios and tags for their recent releases; ignore or want
  individual scenes.
- Open a scene dialog, import a performer, studio or tag into Stash, search the
  configured indexer for a download source and hand it to a downloader or
  Whisparr.
- English, Simplified Chinese, Traditional Chinese and Japanese.

## Requirements

- A current Stash release. The plugin targets the current version, and its
  database refuses a newer schema instead of rebuilding it.
- **Python 3**, available to the Stash process. The backend is Python: every
  operation and task is one process. The official Stash Docker image does not
  include Python, so a Docker install needs it added to the image, or Stash run
  outside the container with Python installed. Without it the backend probe
  fails and the plugin's data path is unavailable.
- At least one stash-box source. ThePornDB is not supported: it does not speak
  stash-box GraphQL, and the capability probe reports it as unsupported.
- Optional: an indexer (Jackett, Prowlarr or a Torznab endpoint) for download
  search, a downloader (qBittorrent or Transmission), and Whisparr.

## Installation

The repository is not yet published to a public plugin source. Build it and
install the zip through Stash's plugin manager, or serve a local index and
install from that:

```bash
pnpm install
pnpm build
# dist/ is the plugin directory; zip its contents flat, with a manifest whose
# version matches the index entry's.
```

Once the plugin is in an index, install it from Stash's Plugins page.

## Usage

- **Discover tab.** Injected into a performer, studio or tag page; it lists
  that entity's scenes from the current source. The entity's follow/ignore
  state is set from the row Stash already draws for it.
- **Discover page.** Added to Stash's navigation on first install; removing it
  from Stash's Interface menu hides it for good. Its tabs are Overview, Scenes,
  Performers and Downloads.
- **Scene dialog.** Opens from a card: want or ignore the scene, open it in
  Stash when the library has it, search indexers and hand a result to the
  downloader or Whisparr.
- **Settings.** The plugin's settings page is linked from Stash's Plugins
  settings card: sources, indexer and downloader providers, Whisparr, the sync
  schedule, cache budgets and the database tools.

### Where the data lives

- Scene decisions, the catalog and the crawler's state are in the plugin's own
  SQLite database, `data/sdl.sqlite3`, so they survive a private window or a
  cleared browser.
- The follow/ignore state of performers, studios and tags is a custom field on
  Stash's own records (`plugin.stashDiscoverLite.state`), where Stash can see
  it.
- Preferences and provider credentials are plugin settings, which Stash stores
  under `configuration.plugins`.
- The plugin process also reads Stash's own SQLite database read-only, to mirror
  the library links and entity states its lists filter on. Stash does not
  document this interface for plugins; when the read fails, the previous mirror
  is kept and the plugin continues.

## Limitations

- **stash-box only.** No ThePornDB or other REST sources.
- **The catalog is a cache.** Sync refreshes the subscription window, a view's
  stream stores the pages it needs, and Scan walks an entity deeper; a full
  mirror of a source is not the goal.
- **Only the current Stash version is supported**, and the plugin needs Python
  for the server-side half (see Requirements).

## Development

```bash
pnpm install
python -m pip install -r requirements-dev.txt   # ruff, for `pnpm lint:py`
pnpm test        # lint, format check, typecheck, build, unit tests, Python lint and tests
pnpm build       # dist/
pnpm dev:install # build and install onto the instance STASH_URL names
```

The end-to-end smoke needs a real instance with this plugin installed:

```bash
cp .env.example .env   # STASH_URL, and STASH_API_KEY when the instance is passworded
pnpm test:e2e
```

It uses the system Edge (`channel: "msedge"`) and only opens Stash to check that
the bundle loaded and reported its version; behaviour is covered by the unit
and Python suites. Read more in:

- `doc/architecture.md` — the decisions and invariants;
- `doc/ops.md` — every mode and store operation;
- `tests/NOTES.md` — test commands and the E2E constraints.

## About this fork

- **Its own plugin ID**, `stashDiscoverLite`: settings, routes and DOM classes
  do not collide with the upstream plugin, so both can be installed at once.
- **Rebuilt for maintainability.** The upstream sources are two 5,000+ line
  JavaScript files joined by a shared `window` namespace; this fork moved them
  to TypeScript modules bundled by esbuild, with a test suite behind them.
- **A narrower asset mapping.** Only `assets/` is served publicly at
  `/plugin/stashDiscoverLite/assets/`; the upstream manifest mapped the whole
  plugin directory, which published its Python sources.

The combined work is distributed under the **GNU Affero General Public License
v3** (`LICENSE`); it includes this fork's original code and the UI under
`src/native/`, which is derived from Stash. The portions derived from
stashDiscover remain under MIT, retained in `LICENSES/MIT.txt`; that licence is
not an alternative licence for the combined work. See `NOTICE` for the
provenance.

## Credits

`stashDiscover` is k6cc's work: https://github.com/k6cc/stash-jav-tools
