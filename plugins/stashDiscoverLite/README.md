# stashDiscoverLite

A fork of [k6cc's stashDiscover](https://discourse.stashapp.cc/t/stashdiscover/17710),
with the UI matched to Stash's own pages and a set of new features.

It keeps most of the original's features and adds tag support on par with
performers and studios, a download ledger, media caches for shots and trailers
with a scraper chain, and data that persists on the Stash host. However, a few
smaller features of stashDiscover are missing, and it only works with standard
stash-box sources. ThePornDB, for example, is not supported.

## What it does

- **Discover.** Subscribe to performers, studios and tags to follow their
  recent releases. Browse the source's newest and trending scenes, search for a
  specific one, or open the Discover tab on an entity page to walk its full
  filmography. The lists use Stash's own filtering and sorting, so the list
  toolbar, filter dialog and sidebar work as they do on Stash's pages.
- **Scene dialog.** The dialog presents the full box record for a missing
  scene, with performers, studios and tags linking to their own pages. Mark it
  as wanted or hidden. Browse the scene's shots and trailer, with a
  configurable scraper chain. Search a chosen indexer and download a result
  through the chosen downloader, or send a StashDB scene to Whisparr.
- **Downloads.** Find a release through an indexer (such as Jackett or
  Prowlarr), send it to a downloader (such as qBittorrent or Transmission) or
  to Whisparr, and track its progress and status. A finished file can be
  automatically scanned into Stash, with optional generation, and the scene's
  missing metadata can be filled from the stash-box.
- **Settings.** Manage stash-box sources, the indexer, downloader and Whisparr
  connections, the sync schedule, cache limits and the scraper chain. Database
  tools back up, restore or clear the plugin's data.
- **Languages.** English, Simplified Chinese, Traditional Chinese and Japanese
  are supported today, following Stash's interface language. More translations
  are welcome as issues or pull requests.

## Requirements

- **Stash 0.31 or later** (developed and tested on 0.32).
- **Python 3.8 or later** (developed and tested on 3.14), available to the
  Stash process.
- **At least one [stash-box](https://github.com/stashapp/stash-box) source,
  v0.10.0 or later.** ThePornDB is not supported: its API is not the standard
  stash-box GraphQL schema. **Use must follow the
  [stash-box API access rules](https://discourse.stashapp.cc/t/rules-for-api-access/21336).**
- Optional:
  - Indexer: Jackett, Prowlarr or any Torznab endpoint, for download search;
  - Downloader: qBittorrent 4.1 or later (tested on 5.x) or Transmission 4.0
    or later;
  - Whisparr v3.

## Installation

Add this source under Settings → Plugins → Available Plugins → Add Source:

```
https://ravenddddd.github.io/stash-plugin-repo/index.yml
```

Install stashDiscoverLite from the plugin manager, then reload plugins.

If you would rather not add a source, the same build is attached to the
[latest release](https://github.com/ravenddddd/stashDiscoverLite/releases/latest).
Unpack it into a `stashDiscoverLite` folder inside the directory Stash loads
plugins from, then reload plugins.

Developers can also build from source with `pnpm build` and copy the contents
of `dist/` into the same folder.

## Support

Support is best-effort, with no SLA. Bug reports and feature requests go to
[GitHub Issues](https://github.com/ravenddddd/stashDiscoverLite/issues).

## Development

### Install

- [Node.js](https://nodejs.org/), minimum version 20.11.
- [pnpm 10](https://pnpm.io/installation) - Package manager.
- [Python](https://www.python.org/), minimum version 3.8 - The backend runtime.

### Commands

```bash
pnpm install
python -m pip install -r requirements-dev.txt
pnpm test        # lint, format check, typecheck, build, unit tests, Python lint and tests
pnpm build       # dist/

# dev:install talks to a real instance, named by STASH_URL (and STASH_API_KEY
# when it is passworded), read from .env or the environment.
cp .env.example .env
pnpm dev:install # build and install onto the instance STASH_URL names
```

### Documentation

- `doc/architecture.md` — the plugin's core design: participants, channels and
  the browser and Python halves;
- `doc/ops.md` — every mode and store operation;
- `tests/NOTES.md` — test commands and constraints.

## Licence

The plugin is distributed under the **GNU Affero General Public License v3**
([LICENSE](LICENSE)). It is a fork of stashDiscover, whose MIT-licensed
portions are retained in [LICENSES/MIT.txt](LICENSES/MIT.txt). See
[NOTICE](NOTICE) for the third-party components and the provenance.

## Credits

`stashDiscover` is k6cc's work: https://github.com/k6cc/stash-jav-tools
