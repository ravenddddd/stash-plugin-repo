"""Check that Stash and the downloader see the same folder.

The downloader and Stash usually run in separate containers, so the same NAS
folder can carry different names on each side. Comparing path strings proves
nothing. A marker file does: this process is a child of Stash's server, so it
sees exactly what Stash sees — write a uniquely named file into the folder the
reader chose on Stash's side, then ask the downloader to list *its* save path
and look for that name. Seeing it back means both sides opened the directory.

qBittorrent is the only provider with a listing call; Transmission can only
take the pair unverified. The marker is removed on every path out.
"""

import os
import time
import uuid

from ..core import log, values
from ..core.errors import PluginError
from ..services import downloader, importer

PROBE_PREFIX = "sdl-probe-"
LIST_ATTEMPTS = 2
LIST_PAUSE_SECONDS = 1.0


def _name(path):
    return os.path.basename(str(path or "").rstrip("/\\"))


def _failure(error, **extra):
    return {"ok": False, "error": error, **extra}


def run(ctx):
    stash_path = ctx.arg("stash_path", "").strip()
    if not stash_path:
        return _failure("needs_path")

    cfg = ctx.config
    provider = downloader.name(cfg)
    try:
        found = downloader.spec(provider)
        url, username, password = downloader.endpoint(cfg)
    except PluginError:
        return _failure("not_configured", provider=provider)
    if not url:
        return _failure("not_configured", provider=provider)
    key = downloader.token(cfg)

    # A profile carries the downloader-side path (its category's save path);
    # the old settings row leaves it blank and uses the default save path.
    downloader_path = ctx.arg("downloader_path", "").strip()
    if not downloader_path:
        try:
            downloader_path = downloader.with_token(
                downloader.provider_module(provider).default_save_path,
                url,
                username,
                password,
                token=key,
            )
        except Exception as exc:  # noqa: BLE001 - the answer says why
            return _failure(
                "unreachable", provider=provider, detail=str(exc)[:200]
            )
    if not downloader_path:
        return _failure("no_downloader_path", provider=provider)

    stashes = importer.stash_paths(ctx.stash)
    in_library = bool(importer.library_path(stash_path, stashes))
    # A library path may be named relatively (`data`); this process runs with
    # the plugin directory as its cwd, so the folder has to be resolved the
    # way Stash would before anything is written into it.
    info = importer.system_info(ctx.stash)
    root = importer.filesystem_path(stash_path, info.get("workingDir"))
    base = {
        "provider": provider,
        "downloader_path": downloader_path,
        "stash_path": stash_path,
        "stashes": stashes,
        "in_library": in_library,
    }
    if not os.path.exists(root):
        return _failure("missing", **base)
    if not os.path.isdir(root):
        return _failure("not_dir", **base)
    if values.truthy(ctx.arg("skip_test", "")):
        # No marker is written: the pair is saved as given, unverified. For a
        # Stash that cannot write to the folder, or a provider with no listing.
        return {
            "ok": True,
            "tested": False,
            "warning": "" if in_library else "not_in_library",
            **base,
        }
    if not found["caps"]["listDirectory"]:
        # No listing call to read the marker back with.
        return _failure("unsupported", **base)

    marker = PROBE_PREFIX + uuid.uuid4().hex[:10] + ".txt"
    target = os.path.join(root, marker)
    try:
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("stashDiscoverLite path probe\n")
    except OSError as exc:
        return _failure("no_write", detail=str(exc)[:200], **base)

    try:
        entries = None
        for attempt in range(LIST_ATTEMPTS):
            try:
                entries = downloader.with_token(
                    downloader.provider_module(provider).list_directory,
                    url,
                    username,
                    password,
                    downloader_path,
                    token=key,
                )
                break
            except Exception as exc:  # noqa: BLE001
                if attempt + 1 >= LIST_ATTEMPTS:
                    return _failure(
                        "unreachable", detail=str(exc)[:200], **base
                    )
                time.sleep(LIST_PAUSE_SECONDS)
        visible = any(_name(item) == marker for item in entries or [])
        if not visible:
            return _failure("not_visible", marker=marker, **base)
        log.info(
            "path probe: {} = {} ({})".format(
                downloader_path, stash_path, provider
            )
        )
        # Visible is not the same as scannable: Stash skips paths that are not
        # named the way a configured library is.
        return {
            "ok": True,
            "tested": True,
            "marker": marker,
            "warning": "" if in_library else "not_in_library",
            **base,
        }
    finally:
        try:
            os.remove(target)
        except OSError:
            pass
