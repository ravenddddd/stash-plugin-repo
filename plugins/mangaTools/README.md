# Manga Tools

Manage manga galleries. It adds manga fields and other gallery tools to Stash,
and replaces its lightbox with a configurable reader.

## What it does

- **Manga fields.** Mark galleries as manga and record their language,
  censorship, translation group and original-text (raw) state. The fields are
  available on the gallery edit page, the details panel and the bulk edit
  dialog, and work with Stash's native filter dialog, sidebar filters and
  filter tags.
- **Reader.** Replace Stash's lightbox with a configurable reader whose scope
  ranges from manga-marked galleries to all galleries and images. It offers
  single-page, double-page and continuous-scroll modes, a progress bar with
  chapter marks, keyboard, wheel and touch controls. Related upstream requests
  include
  [stashapp/stash#4640](https://github.com/stashapp/stash/issues/4640).
- **Chapters.** On manga galleries, take over the Chapters tab to create,
  rename, move, delete and bulk-create chapters. Chapters are stored in the
  plugin's own custom field without modifying Stash's chapter rows.
- **Allow duplicate images.** Show every image file separately in the Images
  tab and the reader, so duplicate images appear in their original positions.
  Related upstream requests include
  [stashapp/stash#7192](https://github.com/stashapp/stash/issues/7192).
- **Settings.** Everything above is configurable from the plugin's own settings
  page, along with custom icons, interface language and maintenance tasks.
- **Languages.** English, Simplified Chinese and Traditional Chinese are
  supported today. More translations are welcome as issues or pull requests.

## Requirements

- **Stash:** 0.32 or later.
- **Python:** 3.10 or later, available to the Stash process.

## Installation

Add this source under Settings → Plugins → Available Plugins → Add Source:

```
https://ravenddddd.github.io/stash-plugin-repo/index.yml
```

Install Manga Tools from the plugin manager, then reload plugins.

If you would rather not add a source, the same build is attached to the
[latest release](https://github.com/ravenddddd/mangaTools/releases/latest).
Unpack it into a `mangaTools` folder inside the directory Stash loads plugins
from, then reload plugins.

Developers can also build from source with `pnpm build` and copy the contents
of `dist/` into the same folder.

## Roadmap

These are ideas under consideration, not fixed commitments. Suggestions and
priorities are welcome in
[Issues](https://github.com/ravenddddd/mangaTools/issues).

- **Missing manga discovery.** Find manga missing from the Stash library from
  linked shops and catalogs, in the spirit of stashDiscoverLite.
- **Direct and torrent downloads.** Download missing works from shops such as
  DLsite or E-Hentai, or through torrent workflows like stashDiscoverLite.
- **Reading history.** Remember reading position and finished state, similar
  to Stash's scene play history.

## Development

### Install

- [Node.js](https://nodejs.org/), version 22.22.2 or newer (on newer release lines: 24.15+ or 26+).
- [pnpm 10](https://pnpm.io/installation).
- [Python 3.10+](https://www.python.org/), for the backend task and its checks.

### Commands

```bash
pnpm install
python -m pip install -r requirements-dev.txt
pnpm test         # lint, format check, typecheck, build, unit tests, Python checks
pnpm build        # dist/

# dev:install talks to a real instance named by STASH_URL (and STASH_API_KEY
# when it is passworded), read from .env or the environment.
cp .env.example .env
pnpm dev:install  # build and install onto the instance STASH_URL names
pnpm dev:serve    # serve the last packaged site in _site/
pnpm dev:uninstall
```

`pnpm test` builds the bundle before running the tests so the artifact checks
inspect the same files that get published. `pnpm test:e2e` runs the Playwright
smoke suite against a real Stash instance.

### Translating

Strings live in `src/i18n/locales`; `en-GB.jsonc` is the complete catalog. To
add a language, copy `en-GB.jsonc` to the matching Stash locale file, translate
the values, generate the `native/` layer with
`pnpm i18n:native --stash <path>`, then run `pnpm format`.

## Licence

The plugin is distributed under the **GNU Affero General Public License v3 only**
(AGPL-3.0-only, [LICENSE](LICENSE)). See [NOTICE](NOTICE) for third-party
components and provenance.

## Credits

- The page-curl sheet and layout model were originally adapted from
  [StPageFlip](https://github.com/Nodlik/StPageFlip) (MIT); the current
  canvas/WebGL renderer is this plugin's own.
- Components under `src/native/` are copied from Stash (AGPL-3.0); see the
  headers of the files for their sources and revisions.
