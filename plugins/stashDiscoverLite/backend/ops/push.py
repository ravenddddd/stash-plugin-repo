"""Push a magnet or a .torrent URL to the configured downloader.

The push is also where a scene enters the download ledger: the payload names
the scene, the torrent gets a folder of its own under the provider's default
save path, and the row records what the client answered. A scene with a live
row is locked — one download at a time — and a retry overwrites the row.
"""

import hashlib
import os

from ..core.errors import PluginError
from ..core.urls import redact_source
from ..services import download_profiles, downloader, downloads_poll
from ..store import db, downloads, fields, schema


def _scene_key(ctx):
    endpoint = ctx.arg("endpoint", "").strip()
    scene_id = ctx.arg("scene_id", "").strip()
    if not endpoint or not scene_id:
        return "", ""
    return fields.stash_key(endpoint, scene_id), scene_id


def categories(conn, payload, _plugin_dir=None, stash=None):
    """`downloader.categories` — the provider's categories and default path."""
    cfg = stash.config() if stash is not None else {}
    kind = (payload or {}).get("provider", "").strip().lower()
    if kind:
        cfg = {**cfg, "downloaderType": kind}
    return downloader.categories(cfg)


def run(ctx):
    cfg = ctx.config
    # The push may name its downloader for this one item; the settings hold the
    # default. Every downloader helper reads the same key off the copy.
    # Naming one is also an explicit enable: the dialog only names a downloader
    # when its session picked a configured one (which it may do even with the
    # settings switch off) or when the settings already allow it.
    kind = ctx.arg("downloader", "").strip().lower()
    if kind:
        cfg = {**cfg, "downloaderType": kind, "downloaderEnabled": True}
    dl_url = downloader.url(cfg)

    # The settings switch comes before "configured": an off downloader is a
    # choice, not a misconfiguration.
    if not downloader.enabled(cfg):
        raise PluginError("downloader.disabled")
    if not dl_url:
        raise PluginError("downloader.notConfigured")

    # Many Jackett indexers return only a .torrent URL (the result carries no
    # magnet). qBittorrent accepts both in its `urls` field, so either works.
    magnet = ctx.arg("magnet", "")
    link = ctx.arg("link", "")
    savepath = ctx.arg("savepath", "")
    source = (magnet or "").strip() or (link or "").strip()
    if not source:
        raise PluginError("push.noSource")
    if not (
        source.startswith("magnet:")
        or source.startswith("http://")
        or source.startswith("https://")
    ):
        raise PluginError("push.unsupportedURL")

    title = ctx.arg("title", "").strip()
    code = ctx.arg("code", "").strip()
    # The search result's own indexer: the downloads page shows it beside the
    # row, and the manager that answered tells the row where it came from.
    indexer = ctx.arg("indexer", "").strip()
    indexer_type = ctx.arg("indexer_type", "")
    profile_id = ctx.arg("profile_id", "").strip()
    scene_key, scene_id = _scene_key(ctx)
    endpoint = ctx.arg("endpoint", "").strip().lower()

    conn = None
    if scene_key:
        conn = db.connect(
            db.db_path(ctx.plugin_dir), page_cache_mb=db.SMALL_CACHE_MB
        )
        try:
            schema.ensure_schema(conn)
            locked = downloads.active(conn, scene_key)
            if locked:
                raise PluginError(
                    "push.alreadyDownloading",
                    downloadStatus=locked["status"],
                )
        except PluginError:
            conn.close()
            raise
        except Exception:
            conn.close()
            conn = None

    try:
        # The policy was resolved before the push so its provider half
        # travels with the add call and its import half is written onto the
        # ledger row: editing the policy later cannot change this fate.
        spec = downloader.spec_for(cfg)
        provider = downloader.name(cfg)
        chosen, _why = download_profiles.resolve(cfg, endpoint, profile_id, provider)
        torrent_hash = downloader.torrent_hash_from_source(source)
        # A provider that answers a hashless add has to be claimed by a tag;
        # Transmission always names the torrent it created.
        claim_tag = ""
        if spec["claims_by_tag"] and not torrent_hash and scene_key:
            claim_tag = "sdl-" + hashlib.sha1(
                scene_key.encode("utf-8")
            ).hexdigest()[:8]

        options = {"startNow": chosen.get("startNow", True)}
        if spec["caps"]["sequential"]:
            options["sequential"] = bool(chosen.get("sequential", False))
        if spec["location"] == "category":
            options["category"] = chosen.get("category", "")
            options["tags"] = download_profiles.label_values(chosen, claim_tag)
            if spec["caps"]["firstLast"]:
                options["firstLast"] = bool(chosen.get("firstLast", False))
        else:
            # A directory provider calls its free tags labels.
            options["labels"] = download_profiles.label_values(chosen)

        # A directory provider keeps the per-scene folder (its add call names
        # the directory); a category provider's path comes from the category.
        folder = ""
        if spec["location"] == "directory" and scene_key:
            base = (
                str(chosen.get("downloadDir") or "").strip()
                or savepath.strip()
                or downloader.default_save_path(cfg)
            )
            if base:
                folder = os.path.join(
                    base, downloader.scene_folder(code or scene_id)
                )

        result = downloader.push(cfg, source, folder, options)
        result = result if isinstance(result, dict) else {}
        torrent_hash = str(result.get("hash") or "").strip() or torrent_hash
        torrent_id = str(result.get("id") or "").strip()
        status = "downloading" if torrent_hash else "untracked"
        if torrent_hash:
            # The claim tag did its job (or was never needed): drop it from the
            # row so the poller does not look for it.
            claim_tag = claim_tag

        if conn is not None:
            downloads_poll.wake(ctx.plugin_dir)
            downloads.record(
                conn,
                scene_key,
                provider,
                redact_source(source),
                title,
                "" if spec["location"] == "category" else folder,
                torrent_hash,
                torrent_id,
                status,
                download_profiles.row_policy(chosen, claim_tag),
                indexer=indexer,
                indexer_type=indexer_type,
            )
        return {
            "mode": "push_download",
            "ok": True,
            "downloader": downloader.display_name(cfg),
            "message": "Pushed to downloader",
            "tracked": bool(torrent_hash),
            "torrent_hash": torrent_hash,
            "status": status,
            "profile": chosen.get("name", ""),
        }
    finally:
        if conn is not None:
            conn.close()
