#!/usr/bin/env python3
"""
Fast manifest builder for the TG gallery (NO thumbnails — those are made
on-the-fly by thumb_service.py). Writes gcrypt:gallery/manifest.json in
seconds so the gallery works immediately.

manifest.json: array of items sorted by message date DESC:
  {stem, chat, file, thumb, type, date}
where thumb is the on-the-fly endpoint path /thumb/<chat>/<stem>.jpg.

Resumable/idempotent: just re-run after new captures to refresh the manifest.

Env: TG_API_ID, TG_API_HASH, TG_SESSION, RCLONE_CONFIG, TG_RCLONE_REMOTE.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from telethon import TelegramClient as SourceClient
from telethon.tl.types import InputMessagesFilterPhotoVideo

from serve_publish import publish_local
from cover_choice import pick_cover, thumb_cached

# API creds only needed for a full (non-fast) scan; don't hard-require them so
# `--fast` rebuilds work with zero upstream source access.
API_ID = int(os.environ.get("TG_API_ID", "0"))
API_HASH = os.environ.get("TG_API_HASH", "")
SESSION = os.environ.get("TG_SESSION", "/var/lib/media-gallery/galmeta")
REMOTE = os.environ.get("TG_RCLONE_REMOTE", "gcrypt:")
RCLONE_CONF = os.environ.get("RCLONE_CONFIG", "/home/mediagallery/.config/rclone/rclone.conf")
EXCLUDE_FILE = os.environ.get("TG_EXCLUDE_FILE", "/var/lib/media-gallery/excluded.json")
HIDDEN_FILE = Path(os.environ.get("TG_HIDDEN_FILE", "/var/lib/media-gallery/hidden.json"))
# The owner's own settings for a folder (pinned cover, chat ids, ingest
# redirects). Read here so a pinned cover survives the rebuild — see
# cover_choice.py for why that used to get lost.
FOLDER_META_FILE = Path(os.environ.get("TG_FOLDER_META", "/var/lib/media-gallery/folder_meta.json"))
SRC = REMOTE + "by-chat"
GALLERY = REMOTE + "gallery"
# Local (tmpfs) thumbnail cache — used to pick a folder cover that is known to
# render; a missing entry only means "not warmed yet", never a failure.
thumb_cache = Path(os.environ.get("THUMB_LOCAL_CACHE", "/var/lib/media-gallery/thumbcache"))
# Local tmpfs mirror of the files the SPA fetches (this script publishes
# manifest.json + folders.json). media-gallery-serve.service serves this dir
# (rclone :local:, port 8093) and lb-01 routes the SPA's metadata fetches
# here, so a page load no longer streams ~85MB from Google Drive. RAM-only:
# decrypted metadata must not persist to disk (same posture as the thumbcache
# tmpfs). Publishing is best-effort — the Drive copy stays the source of
# truth and a boot-time seed (serve_seed.sh) restores this dir after a reboot.


def load_excluded() -> set:
    """Stems the user trashed — skip them in the manifest so they don't show."""
    try:
        import json as _j
        with open(EXCLUDE_FILE) as f:
            return set(_j.load(f))
    except (OSError, ValueError):
        return set()


def load_hidden() -> set:
    """Stems currently hidden from browsing (non-newest members of duplicate
    groups), read from the local hidden.json ledger. On missing/corrupt local
    copy, fall back to the best-effort gcrypt mirror; else empty — a hidden
    flag is a nicety, never a manifest blocker."""
    try:
        with open(HIDDEN_FILE) as f:
            return set((json.load(f) or {}).get("hidden", []))
    except (OSError, ValueError):
        pass
    try:
        r = rclone("cat", f"{GALLERY}/hidden.json")
        if r.returncode == 0 and r.stdout.strip():
            return set((json.loads(r.stdout) or {}).get("hidden", []))
    except (OSError, ValueError):
        pass
    return set()

VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v", ".gif"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".bmp"}

# Optional chat-id -> folder alias seed. EMPTY in the public repo (used to hold
# real chat-ids + people's names — a privacy leak in a public tree). The manifest
# derives each item's folder from the by-chat/ listing, so this map is not
# load-bearing here; chat_folder_for() is vestigial. Never commit real identities.
CHAT_NAMES = {}


def log(*a):
    print(*a, flush=True)


def rclone(*args):
    return subprocess.run(["rclone", "--config", RCLONE_CONF, *args],
                          capture_output=True, text=True)


def sanitize(name: str) -> str:
    keep = "".join(c if c.isalnum() or c in " -_" else "" for c in (name or "")).strip()
    return keep.replace(" ", "-") or "unknown"


def chat_folder_for(chat_id, name):
    return CHAT_NAMES.get(str(chat_id), sanitize(name))


async def date_map(client):
    """stem -> {date, out}. 'out' True = message YOU sent (filtered out of the
    gallery — we only keep media sent TO you)."""
    m = {}
    async for d in client.iter_dialogs():
        try:
            async for msg in client.iter_messages(d.entity, filter=InputMessagesFilterPhotoVideo):
                if msg.media:
                    m[f"{d.id}_{msg.id}"] = {
                        "date": msg.date.isoformat() if msg.date else None,
                        "out": bool(getattr(msg, "out", False)),
                    }
        except Exception as e:  # noqa: BLE001
            log(f"  (skip {d.name!r}: {type(e).__name__})")
    return m


def list_originals():
    # --format "sp" => "<size>;<path>" so we capture the byte size for each item
    # --fast-list: one Drive listing instead of a per-directory walk. On this
    # store (~300k objects) it cuts the listing from ~6 min to ~1m40, and the
    # listing is what sets how long a rebuild takes — i.e. how long a
    # just-ingested item waits before it can appear in the gallery.
    r = rclone("lsf", "-R", "--files-only", "--fast-list",
               "--format", "sp", "--separator", ";", SRC)
    out = []
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line or ";" not in line:
            continue
        size_str, path = line.split(";", 1)
        if "/" not in path:
            continue
        chat, leaf = path.split("/", 1)
        if "/" in leaf:  # skip nested unexpectedly
            continue
        stem, ext = os.path.splitext(leaf)
        try:
            size = int(size_str)
        except ValueError:
            size = None
        out.append((chat, leaf, stem, ext.lower(), size))
    return out


DATEMAP_CACHE = os.environ.get("TG_DATEMAP_CACHE", "/var/lib/media-gallery/datemap.json")


def load_datemap_cache() -> dict:
    try:
        import json as _j
        with open(DATEMAP_CACHE) as f:
            return _j.load(f)
    except (OSError, ValueError):
        return {}


def save_datemap_cache(m: dict):
    import json as _j
    tmp = DATEMAP_CACHE + ".tmp"
    with open(tmp, "w") as f:
        _j.dump(m, f)
    os.replace(tmp, DATEMAP_CACHE)


async def fetch_meta_for(client, stems):
    """Targeted fetch of {date, out} for specific stems (chatid_msgid), grouped
    by chat so we pull each chat's messages by id in one call. Milliseconds vs a
    full dialog rescan."""
    from collections import defaultdict
    by_chat = defaultdict(list)
    for stem in stems:
        try:
            cid, mid = stem.rsplit("_", 1)
            by_chat[int(cid)].append(int(mid))
        except ValueError:
            continue
    out = {}
    for cid, mids in by_chat.items():
        try:
            msgs = await client.get_messages(cid, ids=mids)
        except Exception as e:  # noqa: BLE001
            log(f"  (targeted fetch fail chat {cid}: {type(e).__name__})")
            continue
        for msg in msgs:
            if msg is None:
                continue
            out[f"{cid}_{msg.id}"] = {
                "date": msg.date.isoformat() if msg.date else None,
                "out": bool(getattr(msg, "out", False)),
            }
    return out


async def main():
    # INCREMENTAL (the only mode): start from the cached date map, then targeted-
    # fetch metadata ONLY for archive items not yet in the cache (new captures).
    # Deletes/trims need zero upstream source work; new media costs one get_messages per
    # affected chat. Fast + always correct (new items get date + out flag).
    # --rescan forces a full dialog scan (rebuild cache from scratch).
    rescan = "--rescan" in sys.argv
    dates = {} if rescan else load_datemap_cache()

    originals = list_originals()
    log(f"originals: {len(originals)}")
    archive_stems = {stem for _, _, stem, _, _ in originals}

    # Only real upstream source stems (<chatid>_<msgid>, all digits) get a targeted
    # upstream source fetch. Uploaded items (up_<ms>_<rand>) have their date recorded at
    # upload time and must NEVER be looked up in upstream source (would fail/garbage).
    SOURCE_STEM = re.compile(r"^-?\d+_\d+$")
    missing = [s for s in archive_stems
               if s not in dates and SOURCE_STEM.match(s)]

    # In the split architecture the COLLECTOR supplies dates at push time (the
    # upload service records them into the datemap), so the gallery box needs
    # NO upstream source access. If creds aren't present (API_ID=0), skip every
    # upstream source path — missing stems just get a null date rather than crashing.
    have_creds = API_ID != 0 and bool(API_HASH)
    if not have_creds:
        if missing:
            log(f"No upstream source creds (collector owns capture); {len(missing)} "
                f"stems without cached dates will sort by null date.")
        else:
            log(f"No upstream source creds; using datemap ({len(dates)}) as-is.")
    elif rescan or (not dates):
        # Preserve upload entries (up_*) — a full upstream source scan only knows about
        # source media, so uploaded-pic dates must be carried over or they'd
        # lose their sort date.
        preserved_uploads = {k: v for k, v in dates.items()
                             if not SOURCE_STEM.match(k)}
        client = SourceClient(SESSION, API_ID, API_HASH)
        await client.connect()
        if not await client.is_user_authorized():
            log("SESSION NOT AUTHORIZED")
            sys.exit(2)
        log("Full upstream source scan (building date cache)...")
        dates = await date_map(client)
        dates.update(preserved_uploads)
        await client.disconnect()
        save_datemap_cache(dates)
        log(f"  date map: {len(dates)} items ({len(preserved_uploads)} uploads preserved)")
    elif missing:
        log(f"Incremental: {len(missing)} new items not in cache; targeted fetch...")
        client = SourceClient(SESSION, API_ID, API_HASH)
        await client.connect()
        if not await client.is_user_authorized():
            log("SESSION NOT AUTHORIZED")
            sys.exit(2)
        new_meta = await fetch_meta_for(client, missing)
        await client.disconnect()
        dates.update(new_meta)
        save_datemap_cache(dates)
        log(f"  fetched {len(new_meta)} new; date map now {len(dates)}")
    else:
        log(f"No new items; using cached date map ({len(dates)}), no upstream source access")

    excluded = load_excluded()
    log(f"excluded (trashed): {len(excluded)}")
    hidden_set = load_hidden()

    manifest = []
    skipped_excluded = skipped_outgoing = 0
    for chat, leaf, stem, ext, size in originals:
        is_video = ext in VIDEO_EXT
        if not (is_video or ext in IMAGE_EXT):
            continue
        if stem in excluded:
            skipped_excluded += 1
            continue
        meta = dates.get(stem) or {}
        if meta.get("out"):  # message YOU sent — keep only received media
            skipped_outgoing += 1
            continue
        item = {
            "stem": stem,
            "chat": chat,
            "file": f"by-chat/{chat}/{leaf}",
            "thumb": f"thumb/{chat}/{stem}.jpg",  # on-the-fly endpoint
            "type": "video" if is_video else "image",
            "date": meta.get("date"),
            "size": size,
        }
        # Only add the key when hidden — keeps the manifest compact and
        # backward compatible (old SPAs ignore the unknown field).
        if stem in hidden_set:
            item["hidden"] = True
        manifest.append(item)
    manifest.sort(key=lambda x: (x["date"] or ""), reverse=True)
    n_hidden = sum(1 for m in manifest if m.get("hidden"))
    log(f"manifest items: {len(manifest)} (skipped {skipped_excluded} trashed, "
        f"{skipped_outgoing} outgoing), {n_hidden} flagged hidden")

    # Prune the exclusion ledger: an entry is dead weight once its file is gone
    # from the archive. We ONLY prune browser-upload stems (up_*) — collector
    # stems (<chatid>_<msgid>) must stay excluded forever or the collector would
    # re-capture the same source message. Keeps the ledger from growing without
    # bound while never re-downloading something the user trashed.
    try:
        before = len(excluded)
        pruned = {s for s in excluded
                  if str(s).startswith("up_") and s not in archive_stems}
        if pruned:
            kept = excluded - pruned
            ep = Path(EXCLUDE_FILE)
            if ep.parent.exists():
                tmp = str(ep) + ".tmp"
                Path(tmp).write_text(json.dumps(sorted(kept)))
                os.replace(tmp, ep)
                # mirror to Drive so the trash service reload sees the pruned copy
                rclone("copyto", str(ep), f"{REMOTE}gallery/excluded.json")
                log(f"pruned exclusion ledger: {before} -> {len(kept)} "
                    f"(dropped {len(pruned)} dead up_ entries)")
    except Exception as e:  # noqa: BLE001
        log(f"ledger prune skipped: {e}")

    work = Path(tempfile.mkdtemp(prefix="manifest_"))
    mp = work / "manifest.json"
    mp.write_text(json.dumps(manifest, separators=(",", ":")))
    # Local first: the SPA is served from the tmpfs mirror, so publishing there
    # before the Drive upload is what makes a new item visible in seconds. The
    # upload is durability/other-host fallback and must not gate the page.
    publish_local(mp, "manifest.json")
    rclone("copyto", str(mp), f"{GALLERY}/manifest.json")
    mp.unlink()
    log("manifest uploaded to gcrypt:gallery/manifest.json — DONE")

    # Also publish a COMPACT sizes sidecar (stem -> bytes) for the trash
    # service's audit ledger. WHY (2026-10-01): the trash unit runs under a
    # ~1.6GB cgroup cap, and reading the 85MB manifest to look up delete sizes
    # spikes ~400MB — under a big /trashbatch that repeatedly OOM-killed it
    # mid-reclaim (restart counter hit 2). This file is ~8MB of ints and
    # parses in ~50MB, so the audit trail survives bulk deletes.
    try:
        sizes = {}
        for it in manifest:
            s = it.get("stem")
            if s:
                sizes[f"{it.get('chat') or ''}/{s}"] = int(it.get("size") or 0)
        sp = work / "sizes.json"
        sp.write_text(json.dumps(sizes, separators=(",", ":")))
        publish_local(sp, "sizes.json")
        rclone("copyto", str(sp), f"{GALLERY}/sizes.json")
        sp.unlink()
        log(f"sizes.json published ({len(sizes)} stems) — DONE")
    except Exception as e:  # noqa: BLE001
        log(f"sizes.json skipped: {e}")

    # Also publish the FULL folder list (incl. EMPTY folders) so the SPA can show
    # folders that have no items yet. The manifest only carries items, so without
    # this an empty folder vanishes on reload.
    try:
        lsd = rclone("lsf", "--dirs-only", "-R", SRC)
        folders = sorted({d.strip().rstrip("/") for d in lsd.stdout.splitlines()
                          if d.strip() and "/" not in d.strip().rstrip("/")})
        fp = work / "folders.json"
        fp.write_text(json.dumps(folders, separators=(",", ":")))
        publish_local(fp, "folders.json")
        rclone("copyto", str(fp), f"{GALLERY}/folders.json")
        fp.unlink()
        log(f"folders.json uploaded ({len(folders)} folders incl. empty) — DONE")
    except Exception as e:  # noqa: BLE001
        log(f"folders.json skipped: {e}")

    # ---- per-folder item shards + folders_meta (2026-11-05) ----------------
    # WHY: the SPA downloaded the whole manifest (~76MB / 253K items) before it
    # could draw anything, so the folders page cost a full library transfer —
    # brutal over the tailnet from a phone. Now the SPA boots from
    # folders_meta.json (names, counts, covers, shard keys; ~1MB), paints the
    # folders page immediately, and fetches ONE folder's items when you open it.
    # The full manifest still exists and still loads in the background, because
    # cross-folder views (On this day, the duplicate live-filter, "All items")
    # need it.
    try:
        import hashlib

        def _shard_key(name: str) -> str:
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80] or "_"
            return safe + "-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]

        by_chat = {}
        for it in manifest:
            if it.get("hidden"):
                continue            # hidden duplicates are not browsable
            by_chat.setdefault(it.get("chat") or "", []).append(it)
        by_chat.pop("", None)

        items_dir = work / "items"
        items_dir.mkdir(exist_ok=True)

        # Folder covers used to be items[0] — the newest item, which is very
        # often a video. Those partial media files have no decodable poster, so
        # the thumb service answers 404 X-Thumb-Reason: deterministic and the
        # folder card stayed blank forever (17 of 18 blank cards on the landing
        # page had a video cover). Prefer an IMAGE whose thumbnail is already on
        # the tmpfs — that both renders and proves it renders — then any image,
        # then the newest item as before. The scan is not capped: a folder whose
        # newest few hundred entries are all partial videos still has images
        # further down, and a stat() per item costs nothing next to the fetch.
        # (The old `_cached_thumb(items_dict)` helper moved into cover_choice as
        # `thumb_cached(thumb_path, cache_dir)`; pick_cover passes a PATH.)
        def _cover_for(items, pinned=""):
            # thumb_cached takes the THUMB PATH (that is pick_cover's contract);
            # handing it an item dict is what broke the shard block on the first
            # deploy and silently skipped folders_meta for a whole run.
            return pick_cover(items, pinned, lambda p: thumb_cached(p, thumb_cache))

        # The owner's pinned covers: folder_meta.json is user intent, so the
        # rebuild must honour it instead of silently re-picking (that is what
        # made a pinned cover "disappear" a few minutes after setting it).
        try:
            fmeta = json.loads(FOLDER_META_FILE.read_text())
            if not isinstance(fmeta, dict):
                fmeta = {}
        except (OSError, ValueError):
            fmeta = {}

        meta = {"generated": manifest[0].get("date") if manifest else None, "folders": []}
        for name in sorted(by_chat):
            items = by_chat[name]           # already date-desc from the manifest
            k = _shard_key(name)
            sp = items_dir / (k + ".json")
            sp.write_text(json.dumps({"folder": name, "items": items},
                                     separators=(",", ":")))
            raw = fmeta.get(name)
            entry = raw if isinstance(raw, dict) else {}
            meta["folders"].append({
                "name": name,
                "count": len(items),
                "key": k,
                "cover": _cover_for(items, str(entry.get("cover") or "")),
                # newest item date — lets the landing page sort "recently
                # updated" without the full manifest (count alone can't tell
                # a dormant 5,000-item folder from one touched today)
                "newest": (items[0].get("date") or "")[:10] if items else None,
            })
        mfp = work / "folders_meta.json"
        mfp.write_text(json.dumps(meta, separators=(",", ":")))
        publish_local(mfp, "folders_meta.json")
        rclone("copyto", str(mfp), f"{GALLERY}/folders_meta.json")
        mfp.unlink()
        # Compact cross-folder search index: one "stem<TAB>folder" line per
        # visible item (~3MB gzipped for 253K items). This is what makes
        # "search every item" possible without downloading the 75MB manifest —
        # the SPA loads it only when the owner actually asks for a global
        # search, and matches with a plain substring scan.
        sfp = work / "search.txt"
        with open(sfp, "w", encoding="utf-8") as f:
            for it in manifest:
                if it.get("hidden"):
                    continue
                f.write(f"{it.get('stem','')}\t{it.get('chat','')}\n")
        # Ship a pre-compressed copy too: nginx proxies the gallery JSON to the
        # Python serve process, so gzip_static can't apply to these responses.
        # 15MB of text is ~2.5MB gzipped, and the SPA decompresses with
        # DecompressionStream — that is the difference between a 15MB and a
        # 2.5MB first search over the tailnet.
        import gzip as _gzip
        sgp = work / "search.txt.gz"
        with open(sfp, "rb") as src, _gzip.GzipFile(fileobj=open(sgp, "wb"), mode="wb", mtime=0) as dst:
            dst.write(src.read())
        for p, name in ((sfp, "search.txt"), (sgp, "search.txt.gz")):
            publish_local(p, name)
            rclone("copyto", str(p), f"{GALLERY}/{name}")
            p.unlink()
        # one directory copy for all shards (516 individual copyto calls would
        # serialise on Drive metadata round-trips, ~4s each)
        # Shards: publish every one locally FIRST (fast, tmpfs), then hand the
        # directory to Drive in one copy. The upload is minutes on a full tree;
        # gating the page behind it is what made a just-ingested item wait.
        for sp in items_dir.iterdir():
            publish_local(sp, "items/" + sp.name)
        rclone("copy", str(items_dir) + "/", f"{GALLERY}/items/")
        for sp in items_dir.iterdir():
            sp.unlink()
        log(f"folder shards published ({len(meta['folders'])} folders) — DONE")
    except Exception as e:  # noqa: BLE001
        log(f"folder shards skipped: {e}")


if __name__ == "__main__":
    asyncio.run(main())
