#!/usr/bin/env python3
"""
Upload service for the TG gallery — add your own pics + create folders.
Built to handle THOUSANDS of uploads: per-request batch staging + a single
rclone copy per batch (not per file), chunked streaming writes (no whole-file
in RAM), and a COALESCED background manifest rebuild (thousands of uploads
trigger a handful of rebuilds, not one each).

Endpoints (all POST, gated by Authentik at lb-01, firewalled to lb-01 only):
  /mkdir/<folder>                 create gcrypt:by-chat/<folder>/ (idempotent)
  /upload/<folder>   multipart    field "files" = 1..N files. Each gets stem
                                  "up_<ms>_<rand>" (never collides with source
                                  <chatid>_<msgid>), EXIF/mtime date recorded to
                                  the shared datemap, out=False (always kept).
  /status                         {pending_rebuild, last_rebuild, uploads_total}

Uploads land in gcrypt:by-chat/<folder>/ alongside source media, so they show
in the same root-level folders. The manifest builder never source-fetches
up_* stems (it regex-matches real source stems only).

Env: RCLONE_CONFIG, TG_RCLONE_REMOTE (gcrypt:), UPLOAD_PORT (8092),
     UPLOAD_BIND (172.16.0.46), TG_DATEMAP_CACHE, UPLOAD_MAX_MB (200),
     UPLOAD_STAGING (/var/lib/media-gallery/upload_staging),
     REBUILD_DEBOUNCE_SEC (20).
"""
import cgi
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

# Durable folder-merge/redirect resolution (canonical module — see its docstring
# for the embedded-copy contract with the ingest roles).
import folder_redirect  # noqa: E402

from PIL import Image

REMOTE = os.environ.get("TG_RCLONE_REMOTE", "gcrypt:")
RCLONE_CONF = os.environ.get("RCLONE_CONFIG", "/home/mediagallery/.config/rclone/rclone.conf")
PORT = int(os.environ.get("UPLOAD_PORT", "8092"))
BIND = os.environ.get("UPLOAD_BIND", "172.16.0.46")
DATEMAP_CACHE = Path(os.environ.get("TG_DATEMAP_CACHE", "/var/lib/media-gallery/datemap.json"))
EXCLUDE_FILE = Path(os.environ.get("TG_EXCLUDE_FILE", "/var/lib/media-gallery/excluded.json"))
MAX_BYTES = int(os.environ.get("UPLOAD_MAX_MB", "200")) * 1024 * 1024
STAGING_ROOT = Path(os.environ.get("UPLOAD_STAGING", "/var/lib/media-gallery/upload_staging"))
DEBOUNCE = int(os.environ.get("REBUILD_DEBOUNCE_SEC", "20"))
# Minimum spacing between rebuild STARTS. Every rebuild re-lists the store and
# re-uploads the ~89 MB manifest, so during a sustained ingest (a scraper sweep
# pushes thousands of files) the dirty flag would otherwise chain builds
# back-to-back for hours. 3 min keeps a just-pushed TG item visible in ~2-5 min
# while capping the churn at ~20 builds/hour.
MIN_REBUILD_GAP = int(os.environ.get("REBUILD_MIN_GAP_SEC", "180"))
# ─── Machine ingest auth: OAuth2 (Authentik) Bearer JWT ────────────────────
# The upstream source collector authenticates as a real Authentik OAuth2 app
# (client_credentials grant). It presents Authorization: Bearer <RS256 JWT>;
# we validate signature against Authentik's JWKS + issuer + audience + expiry.
# Browser uploads come through lb-01/Authentik (SSO) and need no token.
# INGEST_JWKS_URL / INGEST_ISSUER / INGEST_AUDIENCE configure validation.
INGEST_JWKS_URL = os.environ.get("INGEST_JWKS_URL", "").strip()
INGEST_ISSUER = os.environ.get("INGEST_ISSUER", "").strip()
INGEST_AUDIENCE = os.environ.get("INGEST_AUDIENCE", "").strip()
SRC = REMOTE + "by-chat"
CHUNK = 1024 * 1024  # 1 MiB streaming chunks
# Per-folder metadata: {folder: {"cover": "<stem>", "chat_ids": ["123", ...]}}.
# cover = which item's thumbnail to show on the folder tile (else newest).
# chat_ids = source chat-ids routed to this folder (rename-safe: the collector
# resolves chat-id -> folder via this map, so renaming the folder keeps routing).
# Local source of truth, mirrored to gcrypt:gallery/folder_meta.json for the SPA
# (read by the browser) and the collector (reads chat_ids to route).
FOLDER_META_FILE = Path(os.environ.get("TG_FOLDER_META", "/var/lib/media-gallery/folder_meta.json"))
FOLDER_META_REMOTE = REMOTE + "gallery/folder_meta.json"
_fmeta_lock = threading.Lock()

# ─── Ingest exclusion backstop (2026-10-01) ────────────────────────────────
# The exclusion ledger is what stops a deleted stem from ever coming back. Both
# collectors gate on it client-side, but a client can be stale (missed a delete
# that happened mid-sweep) or broken (the scraper wrapper's exclusion gate was
# missing until today). This is the authoritative server-side backstop: an
# ingest of a stem that's in the ledger is REJECTED at the door, regardless of
# what the client believes. Cached for INGEST_EXCL_TTL so the 70K-entry ledger
# isn't re-parsed on every push; refreshed on TTL, and failures keep the last
# good set (never silently disable the gate).
_excl_cache = {"set": None, "ts": 0.0}
INGEST_EXCL_TTL = float(os.environ.get("INGEST_EXCL_TTL", "60"))


def load_excluded_cached() -> set:
    now = time.time()
    if _excl_cache["set"] is not None and now - _excl_cache["ts"] < INGEST_EXCL_TTL:
        return _excl_cache["set"]
    try:
        s = set(json.loads(EXCLUDE_FILE.read_text()) or [])
        _excl_cache["set"] = s
        _excl_cache["ts"] = now
        return s
    except (OSError, ValueError) as e:
        print(f"[upload] excluded reload failed (using cached): {e}", flush=True)
        return _excl_cache["set"] or set()


# ─── "Already have it" gate (2026-10-08) ────────────────────────────────────
# The collector's periodic reconcile sweep re-scans recent private-chat
# history and pushes anything it finds; it used to re-push everything,
# relying on stem-dedup downstream to absorb the work. That made every sweep
# re-DOWNLOAD from the source and re-UPLOAD to Drive stems the gallery had
# held for months (observed: the same ten stems re-pushed every 20 minutes,
# indefinitely). This answers the only question the sweep needs — "which of
# these stems does the gallery already account for?" — built from the
# datemap (every stem ever ingested) UNION the exclusion ledger (stems the
# user deliberately deleted; re-pushing those is also pure waste). Rebuilt
# only when the datemap file changes (ingests rewrite it via os.replace, so
# its mtime is a reliable change flag) or after HAVE_TTL. A read failure
# keeps the last good set — the gate must never silently fail OPEN into
# "report everything as present" NOR closed into "re-push everything".
_have_cache = {"set": None, "ts": 0.0, "mtime": 0.0}
_have_lock = threading.Lock()
HAVE_TTL = float(os.environ.get("INGEST_HAVE_TTL", "60"))
HAVE_MAX_STEMS = int(os.environ.get("INGEST_HAVE_MAX_STEMS", "5000"))


def load_have_cached() -> set:
    with _have_lock:
        now = time.time()
        try:
            mtime = DATEMAP_CACHE.stat().st_mtime
        except OSError:
            mtime = 0.0
        c = _have_cache
        if c["set"] is not None and now - c["ts"] < HAVE_TTL and mtime == c["mtime"]:
            return c["set"]
        try:
            m = json.loads(DATEMAP_CACHE.read_text())
            s = set(m.keys()) | load_excluded_cached()
        except (OSError, ValueError) as e:
            print(f"[upload] have-set reload failed (using cached): {e}", flush=True)
            return c["set"] if c["set"] is not None else set()
        c["set"], c["ts"], c["mtime"] = s, now, mtime
        return s


def load_folder_meta() -> dict:
    try:
        return json.loads(FOLDER_META_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_folder_meta(meta: dict) -> None:
    # Local write is the source of truth and is instant. The Drive mirror is a
    # best-effort backup — do it in a background thread so a slow/saturated Drive
    # (e.g. a big video thumbnail download in flight) never blocks the HTTP
    # response (which previously caused setcover to 500 via the nginx timeout).
    FOLDER_META_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(FOLDER_META_FILE) + ".tmp"
    Path(tmp).write_text(json.dumps(meta, separators=(",", ":")))
    os.replace(tmp, FOLDER_META_FILE)
    threading.Thread(
        target=lambda: rclone("copyto", str(FOLDER_META_FILE), FOLDER_META_REMOTE),
        daemon=True,
    ).start()


# ─── "not duplicates" verdicts (2026-11-05) ─────────────────────────────────
# These were browser-localStorage only, so marking a group "these are different
# files" didn't follow the owner to another device. Stored on the SERVER, in a
# file the hourly refresh never rewrites (a verdict is user intent, not derived
# data), written atomically, keyed by the group SIGNATURE (sorted member stems)
# rather than a group index — indices shift on every rescan.
NOTDUP_FILE = Path(os.environ.get("TG_NOTDUP_FILE", "/var/lib/media-gallery/not_dup.json"))
_notdup_lock = threading.Lock()


def load_notdup() -> set:
    try:
        d = json.loads(NOTDUP_FILE.read_text())
        if isinstance(d, list):
            return set(str(x) for x in d if x)
        if isinstance(d, dict):
            return set(str(x) for x in d.get("sigs", []) if x)
    except (OSError, ValueError):
        pass
    return set()


def save_notdup(sigs: set) -> None:
    NOTDUP_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(NOTDUP_FILE) + ".tmp"
    Path(tmp).write_text(json.dumps(sorted(sigs), separators=(",", ":")))
    os.replace(tmp, NOTDUP_FILE)

# ---- folder favorites ------------------------------------------------------
# Server-side, not localStorage: the same stars must show up on the phone and
# the desktop. Stored per authentik user when the forward-auth header reaches
# this service, otherwise under a single "shared" key (one owner on this
# gallery). The file lives outside the tmpfs and is never rewritten by the
# hourly refresh, so it survives rebuilds.
FAVS_FILE = Path(os.environ.get("TG_FAVS_FILE", "/var/lib/media-gallery/favorites.json"))
_favs_lock = threading.Lock()


def load_favs() -> dict:
    """{user: [folder, ...]}; tolerates a bare list from a hand-written file."""
    try:
        d = json.loads(FAVS_FILE.read_text())
    except (OSError, ValueError):
        return {}
    if isinstance(d, list):
        return {"shared": [str(x) for x in d if isinstance(x, str)]}
    if isinstance(d, dict):
        return {str(k): [str(x) for x in v if isinstance(x, str)]
                for k, v in d.items() if isinstance(v, list)}
    return {}


def save_favs(data: dict) -> None:
    FAVS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(FAVS_FILE) + ".tmp"
    Path(tmp).write_text(json.dumps(data, separators=(",", ":"), sort_keys=True))
    os.replace(tmp, FAVS_FILE)

# ---- merged folders / groups (a VIEW, never storage) ----------------------
# Merging two folders in the app must not move a byte: the collector keeps
# pushing to each source's real folder name, so the group card simply lists the
# members' items together. That means this file is the ONLY record of a merge —
# no rclone move, no folder_meta redirect, nothing the ingest path reads.
# Server-side for the same reason as favorites (phone and desktop must agree),
# and reconciled per group id on a last-writer-wins `ts` so two devices that
# edited offline converge whichever one loads first. `del` is a tombstone:
# without it an ungroup on one device comes back from the other's stale copy.
GROUPS_FILE = Path(os.environ.get("TG_GROUPS_FILE", "/var/lib/media-gallery/folder_groups.json"))
_groups_lock = threading.Lock()

# The free/VIP pairing rules live in auto_merge.py (the refresh step that
# materializes them). Imported here so an ungroup can ask the SAME rule which
# derived pair a set of folders would form, instead of the browser keeping a
# second copy of it that can drift.
try:
    from auto_merge import pair_bases as _pair_bases, identity_bases as _identity_bases
except Exception:  # noqa: BLE001 — a missing/rebuilt neighbour must not stop the service
    _pair_bases = None
    _identity_bases = None

# ---- source profiles (identity of the account behind a folder) -------------
# Written by the scraper lane (source_profiles.py) through /ingest/profiles.
# A free feed and a paid feed are two ACCOUNTS, so the folder names cannot pair
# them; the display name / bio / avatar the scraper already fetches can. Hashed
# fields only: the gallery never needs the raw source id or handle.
PROFILES_FILE = Path(os.environ.get("TG_PROFILES_FILE", "/var/lib/media-gallery/source_profiles.json"))
_profiles_lock = threading.Lock()


def load_profiles() -> dict:
    try:
        d = json.loads(PROFILES_FILE.read_text())
        return d.get("profiles", {}) if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_profiles(profiles: dict) -> None:
    PROFILES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(PROFILES_FILE) + ".tmp"
    Path(tmp).write_text(json.dumps({"profiles": profiles}, separators=(",", ":"), sort_keys=True))
    os.replace(tmp, PROFILES_FILE)


def load_groups() -> dict:
    """{user: {"auto": bool, "groups": [group, ...]}}.

    Tolerates every shape this file has had: a bare list (hand-written), the
    first deployed form ({user: [group, ...]}), and the current form which also
    carries the auto-merge switch. One reader for all of them, so a rollback of
    the SPA cannot corrupt the ledger.
    """
    try:
        d = json.loads(GROUPS_FILE.read_text())
    except (OSError, ValueError):
        return {}

    def norm(v):
        if isinstance(v, list):
            return {"auto": True, "groups": [g for g in v if isinstance(g, dict)]}
        if isinstance(v, dict):
            gs = v.get("groups")
            return {"auto": bool(v.get("auto", True)),
                    "groups": [g for g in gs if isinstance(g, dict)] if isinstance(gs, list) else []}
        return None

    if isinstance(d, list):
        return {"shared": {"auto": True, "groups": [g for g in d if isinstance(g, dict)]}}
    if isinstance(d, dict):
        out = {}
        for k, v in d.items():
            n = norm(v)
            if n is not None:
                out[str(k)] = n
        return out
    return {}


def save_groups(data: dict) -> None:
    GROUPS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(GROUPS_FILE) + ".tmp"
    Path(tmp).write_text(json.dumps(data, separators=(",", ":"), sort_keys=True))
    os.replace(tmp, GROUPS_FILE)

# JWKS client (cached; refreshes keys automatically on unknown kid)
_jwk_client = None


def _get_jwk_client():
    global _jwk_client
    if _jwk_client is None and INGEST_JWKS_URL:
        import jwt
        _jwk_client = jwt.PyJWKClient(INGEST_JWKS_URL, cache_keys=True, lifespan=3600)
    return _jwk_client


def validate_bearer(auth_header: str) -> bool:
    """Validate an 'Authorization: Bearer <jwt>' header against Authentik's
    JWKS. Returns True only on a fully valid token (sig + iss + aud + exp)."""
    if not (INGEST_JWKS_URL and auth_header.startswith("Bearer ")):
        return False
    token = auth_header[len("Bearer "):].strip()
    try:
        import jwt
        client = _get_jwk_client()
        signing_key = client.get_signing_key_from_jwt(token)
        jwt.decode(
            token, signing_key.key, algorithms=["RS256"],
            audience=INGEST_AUDIENCE or None,
            issuer=INGEST_ISSUER or None,
            options={"require": ["exp", "iss"]},
        )
        return True
    except Exception:  # noqa: BLE001
        return False

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".bmp", ".gif"}
VIDEO_EXT = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}

STAGING_ROOT.mkdir(parents=True, exist_ok=True)
# ─── Async GDrive push queue ───────────────────────────────────────────────
# The upload request streams each file to PENDING/<folder>/<stem><ext> (a local,
# LAN-speed write) and returns 200 IMMEDIATELY. A background pusher thread does
# the slow rclone copy to Google Drive out-of-band, so the client's upload speed
# is decoupled from Google's. Before this, the rclone-to-GDrive ran INSIDE the
# request, so a client waited through the entire GDrive round-trip per batch
# (multi-GB videos timed out). Now the client only pays the local-disk write.
PENDING_ROOT = STAGING_ROOT / "pending"
PENDING_ROOT.mkdir(parents=True, exist_ok=True)
PUSH_INTERVAL = int(os.environ.get("PUSH_INTERVAL_SEC", "5"))
_dm_lock = threading.Lock()
_push_lock = threading.Lock()

# ─── Pending-move queue (instant mark + background mover) ────────────────────
# /movemark appends {src,dest,stem} here and returns instantly; a reaper thread
# does the slow rclone relocation out of band. Persistent so it survives restart.
MOVE_QUEUE_FILE = Path(os.environ.get("TG_MOVE_QUEUE", "/var/lib/media-gallery/pending_move.json"))
_mvqlock = threading.Lock()
_mover_state = {"moved": 0, "failed": 0}


def _load_move_queue() -> list:
    try:
        return json.loads(MOVE_QUEUE_FILE.read_text())
    except (OSError, ValueError):
        return []


def _save_move_queue(items: list) -> None:
    MOVE_QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(MOVE_QUEUE_FILE) + ".tmp"
    Path(tmp).write_text(json.dumps(items))
    os.replace(tmp, MOVE_QUEUE_FILE)


def _enqueue_moves(src: str, dest: str, stems: list) -> int:
    with _mvqlock:
        q = _load_move_queue()
        have = {(e.get("src"), e.get("dest"), e.get("stem")) for e in q}
        added = 0
        for s in stems:
            if (src, dest, s) not in have:
                q.append({"src": src, "dest": dest, "stem": s})
                added += 1
        _save_move_queue(q)
    return added


def _mover_worker():
    """Background mover: drains the pending-move queue. Items are grouped by
    (src,dest) and moved in one filtered rclone process per group, then a manifest
    rebuild is armed so the new paths reconcile. The SPA shows the item in the new
    folder immediately (still loading from the OLD path), so nothing breaks while
    this runs."""
    while True:
        try:
            with _mvqlock:
                q = _load_move_queue()
            if not q:
                time.sleep(3)
                continue
            # take the first (src,dest) group
            head = q[0]
            src, dest = head.get("src"), head.get("dest")
            group = [e for e in q if e.get("src") == src and e.get("dest") == dest]
            stems = [e.get("stem") for e in group]
            ok = _do_move_group(src, dest, stems)
            # remove the processed group from the queue (re-read for safety)
            with _mvqlock:
                cur = _load_move_queue()
                cur = [e for e in cur
                       if not (e.get("src") == src and e.get("dest") == dest and e.get("stem") in set(stems))]
                _save_move_queue(cur)
            if ok:
                _mover_state["moved"] += len(stems)
            else:
                _mover_state["failed"] += len(stems)
            _dirty.set()   # rebuild manifest so the new paths become authoritative
            _rebuild_now.set()  # structural change -> rebuild now, skip debounce
        except Exception:  # noqa: BLE001
            time.sleep(5)


def _do_move_group(src, dest, stems) -> bool:
    """Relocate a group of stems src->dest in one filtered rclone move (originals
    + thumbs). Returns True if the originals move succeeded."""
    ls = rclone("lsf", f"{SRC}/{src}/")
    if ls.returncode != 0:
        return False
    by_stem = {}
    for line in ls.stdout.splitlines():
        name = line.strip()
        if name:
            by_stem[os.path.splitext(name)[0]] = name
    leaves = [by_stem[s] for s in stems if s in by_stem]
    if not leaves:
        return True   # already moved (nothing left in src) — treat as done
    rclone("mkdir", f"{SRC}/{dest}")
    inc = []
    for leaf in leaves:
        inc += ["--include", leaf]
    r = rclone("move", f"{SRC}/{src}", f"{SRC}/{dest}",
               *inc, "--transfers", "16", "--checkers", "32",
               "--retries", "5", "--low-level-retries", "10")
    tinc = []
    for s in stems:
        tinc += ["--include", f"{s}.jpg"]
    rclone("move", f"{REMOTE}thumbs/{src}", f"{REMOTE}thumbs/{dest}",
           *tinc, "--transfers", "16", "--checkers", "32",
           "--retries", "3", "--low-level-retries", "5")
    rclone("rmdirs", f"{SRC}/{src}", "--leave-root")
    return r.returncode == 0

# ─── Coalesced manifest rebuild ────────────────────────────────────────────
# Uploads set a dirty flag; a single background worker rebuilds at most once per
# DEBOUNCE window. Thousands of uploads => a few rebuilds, never a thundering
# herd of one-per-request.
_dirty = threading.Event()
# set alongside _dirty by STRUCTURAL ops (rename/rmdir/move) to skip the upload
# debounce and rebuild the manifest immediately, so the change survives a refresh.
_rebuild_now = threading.Event()
_last_rebuild = [0.0]
_last_build_start = [0.0]   # monotonic(); paces rebuild STARTS (MIN_REBUILD_GAP)
_uploads_total = [0]
_pending_count = [0]


def _pusher_worker():
    """Background GDrive push: periodically rclone-move PENDING/<folder>/* to
    gcrypt:by-chat/<folder>/, then arm a manifest rebuild. Decouples the client
    upload (local write) from the slow GDrive transfer. rclone 'move' is
    copy-then-delete, so a crash mid-push just re-pushes next cycle (idempotent
    by stem). New files landing mid-push are caught on the following cycle."""
    while True:
        time.sleep(PUSH_INTERVAL)
        try:
            folders = [d for d in PENDING_ROOT.iterdir() if d.is_dir()]
        except OSError:
            continue
        pushed_any = False
        for fdir in folders:
            # only fully-renamed files (no .tmp); snapshot the list
            files = [f for f in fdir.iterdir()
                     if f.is_file() and not f.name.endswith(".tmp")]
            if not files:
                continue
            folder = fdir.name
            r = rclone("move", str(fdir), f"{SRC}/{folder}",
                       "--transfers", "8", "--checkers", "16",
                       "--retries", "5", "--low-level-retries", "10",
                       "--no-traverse", "--exclude", "*.tmp")
            if r.returncode == 0:
                pushed_any = True
                with _push_lock:
                    _pending_count[0] = max(0, _pending_count[0] - len(files))
                # Cosmetic cleanup: after a successful move the per-folder
                # staging dir is empty but lingers (461 had accumulated by
                # 2026-10-08). rmdir only AFTER the move succeeded, and only
                # THIS folder — never a sweep of all empties, which would race
                # a concurrent request that just created its dir. ENOENT and
                # ENOTEMPTY are both fine (a new file landed mid-rmdir).
                try:
                    fdir.rmdir()
                except OSError:
                    pass
            # on failure, files stay in PENDING and retry next cycle
        if pushed_any:
            _dirty.set()  # rebuild only after files are actually in GDrive


def _rebuild_worker():
    here = os.path.dirname(os.path.abspath(__file__))
    py = os.path.join(here, "venv", "bin", "python")
    if not os.path.exists(py):
        py = "python3"
    while True:
        _dirty.wait()
        # Structural ops (rename/rmdir/move) set _rebuild_now so the manifest is
        # regenerated IMMEDIATELY — they're one-off and the user expects the change
        # to survive a refresh right away. Uploads leave it clear and get the
        # debounce, so a burst of N uploads still coalesces into one rebuild.
        if _rebuild_now.is_set():
            _rebuild_now.clear()
        else:
            time.sleep(DEBOUNCE)      # let an upload burst accumulate
        _dirty.clear()                # anything after this re-arms for next pass
        env = dict(os.environ)
        env.setdefault("RCLONE_CONFIG", RCLONE_CONF)
        env.setdefault("TG_RCLONE_REMOTE", REMOTE)
        # Serialize with the 30-min timer run (manifest_publish.sh holds the
        # same flock). Without this the two builds overlap and a push can be
        # published from a listing taken before its object landed — then the
        # item only shows up on the timer's *next* pass, half an hour later.
        # Blocking (not LOCK_NB) on purpose: the timer's build is already in
        # flight, and we must not drop the wake-up or the item waits for the
        # next upload to arm it again. No "already covered" shortcut: a build
        # that *published* after this push may still have listed the store
        # before it landed, so the only safe answer is to build again.
        wait = MIN_REBUILD_GAP - (time.monotonic() - _last_build_start[0])
        if wait > 0:
            time.sleep(wait)
        try:
            with open("/var/lock/media-gallery-manifest.lock", "w") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                _last_build_start[0] = time.monotonic()
                subprocess.run([py, os.path.join(here, "build_manifest.py")],
                               env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                _last_rebuild[0] = time.time()
        except Exception as e:  # noqa: BLE001
            print(f"[upload] manifest rebuild failed: {e}", flush=True)


def rclone(*args):
    return subprocess.run(["rclone", "--config", RCLONE_CONF, *args],
                          capture_output=True, text=True)


def sanitize_folder(name: str) -> str:
    keep = "".join(c if c.isalnum() or c in " -_" else "" for c in (name or "")).strip()
    return keep.replace(" ", "-")


def safe_ext(filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    return ext if ext in (IMAGE_EXT | VIDEO_EXT) else ".bin"


def sniff_media_ext(path: Path):
    """Best-effort real-content fallback for files safe_ext() couldn't resolve
    from the filename (fell back to .bin). Checks magic bytes directly against
    the actual staged file -- stdlib only, no new dependency.

    WHY THIS EXISTS (2026-09-15): found live, 8568 files fleet-wide staged as
    <stem>.bin because the collector/scraper's source filename carried no
    (or an unrecognized) extension. Two compounding, previously-unnoticed
    effects: (1) build_manifest.py only recognizes IMAGE_EXT|VIDEO_EXT, so
    every .bin item is silently excluded from the gallery manifest --
    invisible in the UI, not merely un-hashed; (2) dedup_live.py's ingest
    hasher decides "is this a video, skip it" purely from the extension, so a
    .bin video was WRONGLY handed to dhash() as if it were a photo, which
    threw UnidentifiedImageError on every ingest (the log flood that led to
    finding this). Root cause of the .bin files themselves: media_ingest_02's
    scraper_wrapper.py names some downloads "..._tempaudio_..."/"..._tempvid_..."
    with no real suffix, and other sources sometimes deliver no extension at
    all -- content-sniffing after the bytes are already on disk is the fix
    that works regardless of which upstream naming quirk caused it.

    Deliberately conservative: only returns a value for signatures we can
    identify with certainty from the first few bytes; anything else (a
    genuine audio-only file, e.g.) returns None and stays .bin exactly as
    before -- this must never MISidentify something, only recover the cases
    that were previously guaranteed-wrong.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        return None
    if len(head) < 12:
        return None
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[:4] == b"RIFF":
        if head[8:12] == b"WEBP":
            return ".webp"
        if head[8:12] == b"AVI ":
            return ".avi"
        return None
    if head[4:8] == b"ftyp":
        # ISO-base-media container (MP4/MOV/M4V/3GP family). The only brand
        # that means "audio, not video" is Apple's M4A; every other brand
        # observed live (isom/iso2/mp41/mp42/avc1/qt /3gp...) was confirmed
        # against real staged files to be actual playable video -- treat
        # those as video rather than leave them permanently mis-filed.
        if head[8:12] in (b"M4A ", b"M4B "):
            return None
        return ".mp4"
    if head[:4] == b"\x1aE\xdf\xa3":
        return ".webm"
    return None


def exif_date(path: Path):
    try:
        with Image.open(path) as im:
            ex = im.getexif()
            for tag in (36867, 306):  # DateTimeOriginal, DateTime
                v = ex.get(tag)
                if v:
                    return dt.datetime.strptime(str(v), "%Y:%m:%d %H:%M:%S").isoformat()
    except Exception as e:  # noqa: BLE001
        print(f"[upload] exif_date read failed for {path}: {e}", flush=True)
    return None


def update_datemap(entries: dict):
    with _dm_lock:
        try:
            m = json.loads(DATEMAP_CACHE.read_text())
        except (OSError, ValueError):
            m = {}
        m.update(entries)
        tmp = str(DATEMAP_CACHE) + ".tmp"
        Path(tmp).write_text(json.dumps(m))
        os.replace(tmp, DATEMAP_CACHE)


def new_stem() -> str:
    import secrets
    return f"up_{int(time.time()*1000)}_{secrets.token_hex(4)}"


def merge_folder(meta, from_folder, to_folder, list_originals_fn, move_fn, delete_fn, purge_fn):
    """Pure-ish core of POST /merge/<from>/<to> — all filesystem/remote side
    effects go through the injected callbacks so the logic is unit-testable
    without rclone/network.

    Args:
      meta: parsed folder_meta dict ({folder: {cover, chat_ids}, "redirects": {...}})
      from_folder / to_folder: sanitized, non-equal folder names
      list_originals_fn(folder) -> list[str] of LEAF filenames in by-chat/<folder>
                                  (stems derived via splitext; [] if absent,
                                  None if the listing itself failed)
      move_fn(from_folder, to_folder, leaf)   — relocate one original + its
                                  thumb; returns False on failure
      delete_fn(from_folder, leaf)            — delete one original (a dupe of
                                  to); returns False on failure
      purge_fn(folder)                        — purge by-chat/<folder> originals + thumbs

    Safety: the source folder is purged ONLY when every per-file op succeeded
    AND a fresh re-list confirms it is exactly empty. A failed move, a
    transient listing error, or a file arriving mid-merge all leave the folder
    intact — the merge is idempotent, so re-running finishes the job; a
    purged non-empty folder would be data loss. When the source cannot be
    listed at all (unknown state), no file is touched and nothing is purged.

    Idempotent: if by-chat/from doesn't exist, no files move/delete, but the
    redirects + chat_ids are still registered and the meta entry removed, so a
    re-run collapses to just the redirect bookkeeping. Returns
    (new_meta, moved, removed_dupes, chat_ids, purged, failed). `meta` is NOT
    mutated (a copy is returned)."""
    meta = dict(meta or {})
    redirects = dict(meta.get("redirects", {}))

    # chat ids = cover stem + all original-file stems in by-chat/from
    cover_stems = []
    entry_from = meta.get(from_folder, {})
    if entry_from.get("cover"):
        cover_stems = [str(entry_from["cover"])]
    from_leaves = list_originals_fn(from_folder)  # [] absent; None = listing failed
    enum_failed = from_leaves is None
    if enum_failed:
        from_leaves = []  # unknown source state -> touch nothing, never purge
    stem_from = [os.path.splitext(l)[0] for l in from_leaves]
    chat_ids = set(entry_from.get("chat_ids") or [])
    chat_ids |= set(folder_redirect.extract_chat_ids(cover_stems + stem_from))
    chat_ids = sorted(chat_ids)

    # redirects (name/user/chat -> to), chain-collapsed
    redirects = folder_redirect.merge_redirects(redirects, from_folder, to_folder, chat_ids)
    meta["redirects"] = redirects

    # merge chat_ids into the survivor's entry (keep existing cover)
    entry_to = dict(meta.get(to_folder, {}))
    entry_to["chat_ids"] = sorted(set(entry_to.get("chat_ids") or []) | set(chat_ids))
    meta[to_folder] = entry_to
    meta.pop(from_folder, None)

    # per-file: same stem already in to -> dupe (delete), else move. A callback
    # returning False (or raising) marks that ONE file failed — the merge
    # continues with the rest, and failed files are never purged.
    to_leaves = set(os.path.splitext(l)[0] for l in (list_originals_fn(to_folder) or []))
    moved = removed_dupes = 0
    failed = []
    for leaf in from_leaves:
        try:
            if os.path.splitext(leaf)[0] in to_leaves:
                ok = delete_fn(from_folder, leaf)
                if ok is False:
                    failed.append(leaf)
                else:
                    removed_dupes += 1
            else:
                ok = move_fn(from_folder, to_folder, leaf)
                if ok is False:
                    failed.append(leaf)
                else:
                    moved += 1
        except Exception:  # noqa: BLE001 — a raising callback is a failed file
            failed.append(leaf)
    # Purge the source ONLY on positive confirmation that nothing remains:
    # (a) the source was enumerable, (b) no per-file op failed, and (c) a
    # fresh error-checked re-list comes back exactly empty. Anything else —
    # a transient listing error, one failed move, or a file that arrived
    # mid-merge — leaves the folder in place; the merge is idempotent and
    # re-runnable, so a surviving folder is safe. Skipped purge -> thumbs kept.
    purged = False
    if not enum_failed and not failed:
        remaining = list_originals_fn(from_folder)
        if remaining == []:
            purge_fn(from_folder)
            purged = True
    return meta, moved, removed_dupes, chat_ids, purged, failed



class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        # Never let the browser cache API responses — /foldermeta especially must
        # reflect the latest covers/chat-ids on every load, or a refresh shows a
        # stale (pre-edit) copy and covers appear to reset.
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _key_ok(self) -> bool:
        """True if the request carries a valid Authentik-issued Bearer JWT
        (the collector's OAuth2 client_credentials token). Browser requests won't
        have it (and don't need it — gated by Authentik SSO at lb-01)."""
        return validate_bearer(self.headers.get("Authorization", ""))

    def do_GET(self):
        # strip any ?query (cache-bust ts=, etc.) before matching exact routes
        p = unquote(self.path.split("?", 1)[0])
        # /ingest/* GETs (collector reads, e.g. /excluded) require a valid Bearer
        # JWT — the exclusion ledger is sensitive (message IDs). Browser GETs
        # don't hit this service (rclone serves them, gated by Authentik).
        if p.startswith("/ingest/"):
            if not self._key_ok():
                return self._json(401, {"error": "unauthorized"})
            p = p[len("/ingest"):]
        if p == "/status":
            return self._json(200, {
                "pending_rebuild": _dirty.is_set(),
                "last_rebuild": _last_rebuild[0],
                "uploads_total": _uploads_total[0],
                "pending_gdrive_push": _pending_count[0],
            })
        if p == "/excluded":
            # The collector fetches this to skip trashed/purged items before
            # spending upstream source bandwidth re-capturing them.
            ex = sorted(load_excluded_cached())
            return self._json(200, {"excluded": ex, "count": len(ex)})
        if p == "/movequeue":
            with _mvqlock:
                depth = len(_load_move_queue())
            return self._json(200, {
                "queued": depth,
                "moved": _mover_state["moved"],
                "failed": _mover_state["failed"],
            })
        if p == "/foldermeta":
            # browser reads this to render covers; collector reads chat_ids to route
            return self._json(200, load_folder_meta())
        if p == "/notdup":
            # "these are different files" verdicts — server-side so they follow
            # the owner between devices (they used to live in localStorage)
            return self._json(200, {"sigs": sorted(load_notdup())})
        if p == "/favs":
            # starred folders — server-side so mobile and desktop agree
            return self._json(200, {"folders": load_favs().get(self._fav_user(), []),
                                    "user": self._fav_user()})
        if p == "/merges":
            # merged folders (a view-level grouping) — same reason as /favs.
            # `auto` is the free/VIP auto-merge switch: a setting, but it rides
            # this ledger so one device's change reaches the other.
            st = load_groups().get(self._fav_user(), {"auto": True, "groups": []})
            why = {}
            try:
                import auto_merge as _am
                _prof = load_profiles()
                for g in st["groups"]:
                    gid = g.get("id") or ""
                    if g.get("del") or not gid.startswith("auto:"):
                        continue
                    fs = g.get("folders") or []
                    if gid.startswith("auto:" + "id:"):
                        why[gid] = _am.explain(fs, _prof) or ["identity match"]
                    else:
                        why[gid] = ["folder names"]
            except Exception:  # noqa: BLE001 — the list must render without reasons
                why = {}
            return self._json(200, {"groups": st["groups"], "auto": st["auto"],
                                    "why": why, "user": self._fav_user()})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        p = unquote(self.path)
        # /ingest/* is the collector path (routed by lb-01 WITHOUT Authentik SSO;
        # this service validates the Bearer JWT itself). Strip the prefix so
        # /ingest/upload/X == /upload/X. The metadata override still requires a
        # valid token via _key_ok(), so the prefix alone grants nothing.
        if p.startswith("/ingest/"):
            # collector-only path: require a valid Bearer JWT for ALL operations
            # (not just metadata override). Browser uploads use /upload directly
            # behind Authentik SSO; /ingest is exclusively the keyed collector.
            if not self._key_ok():
                return self._json(401, {"error": "unauthorized"})
            p = p[len("/ingest"):]
        try:
            if p.startswith("/mkdir/"):
                return self._mkdir(p[len("/mkdir/"):])
            if p.startswith("/upload/"):
                return self._upload(p[len("/upload/"):])
            if p.startswith("/rename/"):
                return self._rename(p[len("/rename/"):])
            if p.startswith("/renamefile/"):
                return self._renamefile(p[len("/renamefile/"):])
            if p.startswith("/dedupscan"):
                return self._dedupscan()
            if p.startswith("/setcover"):
                return self._setcover()
            if p.startswith("/setchatids"):
                return self._setchatids()
            if p.startswith("/movemark"):
                return self._movemark()
            if p.startswith("/movebatch"):
                return self._movebatch()
            if p.startswith("/move/"):
                return self._move(p[len("/move/"):])
            if p.startswith("/rmdir/"):
                return self._rmdir(p[len("/rmdir/"):])
            if p.startswith("/merge/"):
                return self._merge(p[len("/merge/"):])
            if p.startswith("/sethidden"):
                return self._sethidden()
            if p == "/have":
                return self._have()
            if p == "/notdup":
                return self._notdup()
            if p == "/favs":
                return self._favs()
            if p == "/merges":
                return self._merges()
            if p == "/profiles":
                return self._profiles()
            self._json(404, {"error": "not found"})
        except Exception as e:  # noqa: BLE001 — surface the real error, don't bare-500
            import traceback
            tb = traceback.format_exc()
            print(f"[ERROR] {p}: {type(e).__name__}: {e}\n{tb}", flush=True)
            try:
                self._json(500, {"error": f"{type(e).__name__}: {e}", "path": p})
            except Exception as e2:  # noqa: BLE001 — response already partially sent
                print(f"[ERROR] {p}: failed to send 500 response: {e2}", flush=True)

    def _rmdir(self, raw):
        """POST /rmdir/<folder> — delete a gallery folder AND its contents
        (originals + thumbnails). Refuses the safety-sensitive known person
        folders only if non-empty? No — Finder lets you delete non-empty folders;
        we mirror that but the UI confirms first. Purges originals + thumbs,
        and drops the folder's folder_meta entry (no redirect is registered —
        rmdir doesn't know the canonical target)."""
        folder = sanitize_folder(raw)
        if not folder:
            return self._json(400, {"error": "bad folder name"})
        # purge originals + thumbnail cache for the folder
        r = rclone("purge", f"{SRC}/{folder}")
        # purge may fail if the dir doesn't exist; treat 'directory not found' as ok
        if r.returncode != 0 and "directory not found" not in (r.stderr or "").lower():
            return self._json(500, {"error": "rmdir failed", "detail": r.stderr[:200]})
        rclone("purge", f"{REMOTE}thumbs/{folder}")
        # drop metadata so the folder's chat_ids/cover don't linger as a dead key
        with _fmeta_lock:
            m = load_folder_meta()
            if folder in m:
                m.pop(folder, None)
                save_folder_meta(m)
        _dirty.set()
        _rebuild_now.set()  # structural change -> rebuild now, skip debounce
        self._json(200, {"removed": folder})

    def _merge(self, raw):
        """POST /merge/<from>/<to> — durably merge folder <from> into <to>.

        Moves every non-duplicate original + thumb from by-chat/<from> to
        by-chat/<to>, deletes within-folder dupes (same stem already present in
        <to> — identical content), then purges <from> originals + thumbs. Registers
        durable redirects (chat:CID, name:<from>, user:<from> -> <to>) in
        folder_meta so every future ingest of that chat/name routes permanently to
        <to> (the authoritative backstop at ingest time re-applies the same
        resolve). Idempotent: if <from> no longer exists, redirects + chat_ids
        are still merged/removed and a rebuild is armed — safe to re-run.
        Safety: <from> is purged only after every file op succeeded AND a
        fresh re-list confirms it is empty; any failure leaves it intact.
        """
        parts = [s for s in raw.split("/") if s]
        if len(parts) != 2:
            return self._json(400, {"error": "want /merge/<from>/<to>"})
        from_folder = sanitize_folder(parts[0])
        to_folder = sanitize_folder(parts[1])
        if not from_folder or not to_folder:
            return self._json(400, {"error": "bad folder name"})
        if from_folder == to_folder:
            return self._json(400, {"error": "source and destination are the same"})

        with _fmeta_lock:
            meta = load_folder_meta()

            def _list_originals(folder):
                """Leaf filenames in by-chat/<folder>; [] when the folder is
                absent (idempotent re-run) and None when the listing itself
                failed (UNKNOWN state — merge_folder must then touch nothing)."""
                ls = rclone("lsf", f"{SRC}/{folder}/")
                if ls.returncode != 0:
                    if "directory not found" in (ls.stderr or "").lower():
                        return []
                    print(f"[merge] list {folder} failed: {ls.stderr[:200]}", flush=True)
                    return None
                return [l.strip() for l in ls.stdout.splitlines() if l.strip()]

            def _move(from_f, to_f, leaf):
                rclone("mkdir", f"{SRC}/{to_f}")
                r = rclone("moveto", f"{SRC}/{from_f}/{leaf}", f"{SRC}/{to_f}/{leaf}",
                           "--retries", "5", "--low-level-retries", "10")
                if r.returncode != 0:
                    print(f"[merge] move {from_f}/{leaf} failed: {r.stderr[:200]}", flush=True)
                    return False
                stem = os.path.splitext(leaf)[0]
                # thumbs are best-effort: a missing thumb is regenerated on
                # first view by thumb_service.py, so it never fails a merge
                rclone("move", f"{REMOTE}thumbs/{from_f}", f"{REMOTE}thumbs/{to_f}",
                       "--include", f"{stem}.jpg", "--retries", "3",
                       "--low-level-retries", "5")
                return True

            def _delete(from_f, leaf):
                r = rclone("delete", f"{SRC}/{from_f}/{leaf}",
                           "--retries", "5", "--low-level-retries", "10")
                if r.returncode != 0:
                    print(f"[merge] delete dupe {from_f}/{leaf} failed: {r.stderr[:200]}", flush=True)
                    return False
                return True

            def _purge(folder):
                r = rclone("purge", f"{SRC}/{folder}")
                # treat an already-gone folder as success (idempotent re-runs)
                if r.returncode != 0 and "directory not found" not in (r.stderr or "").lower():
                    print(f"[merge] purge {folder} originals failed: {r.stderr[:200]}", flush=True)
                rclone("purge", f"{REMOTE}thumbs/{folder}")

            new_meta, moved, removed_dupes, chat_ids, purged, failed = merge_folder(
                meta, from_folder, to_folder,
                _list_originals, _move, _delete, _purge)
            save_folder_meta(new_meta)

        _dirty.set()
        _rebuild_now.set()  # structural change -> rebuild now, skip debounce
        redirects = new_meta.get("redirects") or {}
        self._json(200, {
            "merged": from_folder, "into": to_folder,
            "moved": moved, "removed_dupes": removed_dupes,
            "purged": purged, "failed": failed,
            "chat_ids": chat_ids, "redirects": redirects})


    def _renamefile(self, raw):
        """POST /renamefile/<chat>/<oldstem>/<newstem> — rename a single item's
        stem (original + thumbnail), keeping it in the same folder. Refuses if a
        file with the new stem already exists in that folder."""
        parts = [s for s in raw.split("/") if s]
        if len(parts) != 3:
            return self._json(400, {"error": "want /renamefile/<chat>/<oldstem>/<newstem>"})
        chat = sanitize_folder(parts[0])
        old = parts[1]
        new = parts[2]
        if not chat or not old or not new:
            return self._json(400, {"error": "bad chat or stem"})
        # disallow path separators / weird chars in the new stem
        if "/" in new or "\\" in new or new in (".", ".."):
            return self._json(400, {"error": "bad new name"})
        ls = rclone("lsf", f"{SRC}/{chat}/")
        if ls.returncode != 0:
            return self._json(404, {"error": f"folder '{chat}' not found"})
        leaf = None
        names = [l.strip() for l in ls.stdout.splitlines() if l.strip()]
        for name in names:
            if os.path.splitext(name)[0] == old:
                leaf = name
                break
        if not leaf:
            return self._json(404, {"error": f"item '{old}' not in '{chat}'"})
        ext = os.path.splitext(leaf)[1]
        # refuse if destination stem already exists
        for name in names:
            if os.path.splitext(name)[0] == new:
                return self._json(409, {"error": f"'{new}' already exists"})
        r = rclone("moveto", f"{SRC}/{chat}/{leaf}", f"{SRC}/{chat}/{new}{ext}",
                   "--retries", "5", "--low-level-retries", "10")
        if r.returncode != 0:
            return self._json(500, {"error": "rename failed", "detail": r.stderr[:200]})
        # move the thumbnail too (best effort)
        rclone("moveto", f"{REMOTE}thumbs/{chat}/{old}.jpg",
               f"{REMOTE}thumbs/{chat}/{new}.jpg",
               "--retries", "3", "--low-level-retries", "5")
        # carry the datemap entry over to the new stem if present
        try:
            dm = json.loads(DATEMAP_CACHE.read_text()) if DATEMAP_CACHE.exists() else {}
            if old in dm:
                dm[new] = dm.pop(old)
                DATEMAP_CACHE.write_text(json.dumps(dm))
        except (OSError, ValueError, NameError):
            pass
        _dirty.set()
        _rebuild_now.set()  # structural change -> rebuild now, skip debounce
        self._json(200, {"renamed": old, "to": new, "folder": chat})

    def _mkdir(self, raw):
        folder = sanitize_folder(raw)
        if not folder:
            return self._json(400, {"error": "bad folder name"})
        r = rclone("mkdir", f"{SRC}/{folder}")
        self._json(200 if r.returncode == 0 else 500,
                   {"created": folder} if r.returncode == 0 else {"error": r.stderr[:200]})

    def _rename(self, raw):
        """POST /ingest/rename/<old>/<new>[?merge=1] — rename a gallery folder.
        Moves the original media AND its thumbnail cache, so posters survive the
        rename. The manifest rebuild then re-keys every item's `chat`/`file`/`thumb`
        to the new name (the manifest is derived from the folder listing, so a
        rebuild is enough).

        If <new> already exists:
          * without ?merge=1 -> 409 {"can_merge": true, "existing": N} so the UI
            can ask the user whether to merge (a silent merge would be surprising);
          * with ?merge=1 -> the merge path (unique files move, same-stem
            duplicates are deleted from the source, source is purged, redirects
            are registered). Nothing is ever overwritten — merge_folder treats a
            same-stem destination file as canonical.
        A plain rename also registers name:/user: redirects now, so the ingest
        lanes that still push under the OLD folder name land in the new one
        instead of recreating the folder (that gap is what produced duplicate
        folders in the first place).
        """
        merge_mode = False
        if "?" in raw:
            raw, _, qs = raw.partition("?")
            merge_mode = "merge=1" in qs
        parts = [s for s in raw.split("/") if s]
        if len(parts) != 2:
            return self._json(400, {"error": "want /rename/<old>/<new>"})
        old = sanitize_folder(parts[0])
        new = sanitize_folder(parts[1])
        if not old or not new:
            return self._json(400, {"error": "bad folder name"})
        if old == new:
            return self._json(200, {"renamed": old, "to": new, "noop": True})
        # destination already exists?
        chk = rclone("lsf", f"{SRC}/{new}/")
        existing = [l for l in (chk.stdout or "").splitlines() if l.strip()] if chk.returncode == 0 else []
        if existing:
            if not merge_mode:
                return self._json(409, {
                    "error": f"folder '{new}' already exists",
                    "can_merge": True,
                    "existing": len(existing),
                })
            # merge old -> new (same code path as POST /ingest/merge/<old>/<new>)
            return self._merge("%s/%s" % (old, new))
        # move the originals
        r = rclone("move", f"{SRC}/{old}", f"{SRC}/{new}",
                   "--transfers", "8", "--checkers", "16",
                   "--retries", "5", "--low-level-retries", "10")
        if r.returncode != 0:
            return self._json(500, {"error": "rename failed", "detail": r.stderr[:200]})
        # move the thumbnail cache too (best effort — posters regenerate if missing)
        rclone("move", f"{REMOTE}thumbs/{old}", f"{REMOTE}thumbs/{new}",
               "--retries", "3", "--low-level-retries", "5")
        # clean up the now-empty source dirs
        rclone("rmdir", f"{SRC}/{old}")
        rclone("rmdir", f"{REMOTE}thumbs/{old}")
        # carry folder metadata (cover + chat_ids) to the new name — this is what
        # makes renaming rename-safe for collector routing.
        with _fmeta_lock:
            meta = load_folder_meta()
            if old in meta:
                meta[new] = {**meta.get(new, {}), **meta.pop(old)}
            # register name:/user:(+chat:) redirects so pushes under the OLD name
            # (the collector keeps using its own folder/user name) land here.
            chat_ids = sorted(set(meta.get(new, {}).get("chat_ids") or []))
            meta["redirects"] = folder_redirect.merge_redirects(
                meta.get("redirects", {}), old, new, chat_ids)
            save_folder_meta(meta)
        _dirty.set()  # rebuild manifest -> items re-keyed to <new>
        _rebuild_now.set()  # structural change -> rebuild now, skip debounce
        self._json(200, {"renamed": old, "to": new})

    def _dedupscan(self):
        """POST /dedupscan — kick off the tier-1 perceptual-hash duplicate scan in
        the background. It writes gcrypt:gallery/dedup.json, which the SPA's
        "Find duplicates" view polls for. Fire-and-forget; returns immediately."""
        here = os.path.dirname(os.path.abspath(__file__))
        py = os.path.join(here, "venv", "bin", "python")
        if not os.path.exists(py):
            py = "python3"
        env = dict(os.environ)
        env.setdefault("RCLONE_CONFIG", RCLONE_CONF)
        env.setdefault("TG_RCLONE_REMOTE", REMOTE)
        try:
            subprocess.Popen([py, os.path.join(here, "dedup_scan.py")],
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._json(200, {"started": True})
        except Exception as e:  # noqa: BLE001
            self._json(500, {"error": f"{type(e).__name__}: {e}"})

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(length) or "{}")
        except (ValueError, OSError):
            return None

    def _setcover(self):
        """POST /setcover  body: {"folder": "...", "stem": "..."}  (stem="" clears)
        Pin a specific item's thumbnail as the folder's cover image."""
        body = self._read_json_body()
        if body is None:
            return self._json(400, {"error": "bad json body"})
        folder = sanitize_folder(str(body.get("folder", "")))
        stem = str(body.get("stem") or "").strip()   # coerce: stem may arrive as int
        if not folder:
            return self._json(400, {"error": "want {folder, stem}"})
        if "/" in stem or ".." in stem:
            return self._json(400, {"error": "bad stem"})
        with _fmeta_lock:
            meta = load_folder_meta()
            entry = meta.get(folder, {})
            if stem:
                entry["cover"] = stem
            else:
                entry.pop("cover", None)
            if entry:
                meta[folder] = entry
            elif folder in meta:
                del meta[folder]
            save_folder_meta(meta)
        return self._json(200, {"folder": folder, "cover": stem or None})

    def _setchatids(self):
        """POST /setchatids  body: {"folder": "...", "chat_ids": ["123", ...]}
        Map source chat-ids to this folder so the collector routes them here
        regardless of the folder's display name (rename-safe routing)."""
        body = self._read_json_body()
        if body is None:
            return self._json(400, {"error": "bad json body"})
        folder = sanitize_folder(body.get("folder", ""))
        chat_ids = body.get("chat_ids")
        if not folder or not isinstance(chat_ids, list):
            return self._json(400, {"error": "want {folder, chat_ids[]}"})
        # normalize to strings, drop blanks
        chat_ids = [str(c).strip() for c in chat_ids if str(c).strip()]
        with _fmeta_lock:
            meta = load_folder_meta()
            # a chat-id can only map to ONE folder — remove it from any others
            for fname, entry in list(meta.items()):
                if fname == folder:
                    continue
                cur = entry.get("chat_ids") or []
                pruned = [c for c in cur if c not in chat_ids]
                if pruned:
                    entry["chat_ids"] = pruned
                else:
                    entry.pop("chat_ids", None)
                if not entry:
                    del meta[fname]
            entry = meta.get(folder, {})
            if chat_ids:
                entry["chat_ids"] = chat_ids
            else:
                entry.pop("chat_ids", None)
            if entry:
                meta[folder] = entry
            elif folder in meta:
                del meta[folder]
            save_folder_meta(meta)
        return self._json(200, {"folder": folder, "chat_ids": chat_ids})

    def _movemark(self):
        """POST /movemark  body: {"src": "...", "dest": "...", "stems": [...]}
        INSTANT move: queue the relocation for the background mover and return at
        once. The SPA re-keys the items to <dest> locally (but keeps loading their
        thumbs/originals from the OLD path until the mover relocates them), so the
        destination folder always renders correctly while the move runs."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or "{}")
        except (ValueError, OSError):
            return self._json(400, {"error": "bad json body"})
        srcf = sanitize_folder(body.get("src", ""))
        destf = sanitize_folder(body.get("dest", ""))
        stems = body.get("stems") or []
        if not srcf or not destf or not isinstance(stems, list) or not stems:
            return self._json(400, {"error": "want {src, dest, stems[]}"})
        if srcf == destf:
            return self._json(200, {"queued_added": 0, "noop": True})
        # make sure the destination exists so a fresh page load / rebuild is happy
        rclone("mkdir", f"{SRC}/{destf}")
        added = _enqueue_moves(srcf, destf, stems)
        with _mvqlock:
            depth = len(_load_move_queue())
        return self._json(200, {"marked": len(stems), "queued_added": added,
                                "queue_depth": depth})

    def _movebatch(self):
        """POST /movebatch  body: {"src": "...", "dest": "...", "stems": [...]}
        Move MANY items from one folder to another in a SINGLE rclone process
        (parallel transfers) instead of N sequential moveto calls. A 10-file move
        drops from ~50s (10 x 2 sequential ~2.5s round-trips) to a few seconds.
        Originals and thumbnails are each moved in one filtered `rclone move`."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or "{}")
        except (ValueError, OSError):
            return self._json(400, {"error": "bad json body"})
        srcf = sanitize_folder(body.get("src", ""))
        destf = sanitize_folder(body.get("dest", ""))
        stems = body.get("stems") or []
        if not srcf or not destf or not isinstance(stems, list) or not stems:
            return self._json(400, {"error": "want {src, dest, stems[]}"})
        if srcf == destf:
            return self._json(200, {"moved": 0, "noop": True})
        # resolve each stem -> its real leaf (stem + ext) in the source folder
        ls = rclone("lsf", f"{SRC}/{srcf}/")
        if ls.returncode != 0:
            return self._json(404, {"error": f"source folder '{srcf}' not found"})
        by_stem = {}
        for line in ls.stdout.splitlines():
            name = line.strip()
            if name:
                by_stem[os.path.splitext(name)[0]] = name
        leaves = [by_stem[s] for s in stems if s in by_stem]
        if not leaves:
            return self._json(404, {"error": "none of the stems were found in src"})
        rclone("mkdir", f"{SRC}/{destf}")
        # one rclone move for the originals, restricted to just our leaves
        inc = []
        for leaf in leaves:
            inc += ["--include", leaf]
        r = rclone("move", f"{SRC}/{srcf}", f"{SRC}/{destf}",
                   *inc, "--transfers", "16", "--checkers", "32",
                   "--retries", "5", "--low-level-retries", "10")
        if r.returncode != 0:
            return self._json(500, {"error": "batch move failed", "detail": r.stderr[:300]})
        # one rclone move for the thumbnails (best effort)
        tinc = []
        for s in stems:
            tinc += ["--include", f"{s}.jpg"]
        rclone("move", f"{REMOTE}thumbs/{srcf}", f"{REMOTE}thumbs/{destf}",
               *tinc, "--transfers", "16", "--checkers", "32",
               "--retries", "3", "--low-level-retries", "5")
        # clean up now-empty source dirs (best effort)
        rclone("rmdirs", f"{SRC}/{srcf}", "--leave-root")
        _dirty.set()
        _rebuild_now.set()  # structural change -> rebuild now, skip debounce
        self._json(200, {"moved": len(leaves), "from": srcf, "to": destf})

    def _move(self, raw):
        """POST /move/<srcfolder>/<stem>/<destfolder> — move ONE item (its
        original + thumbnail) between folders. Used by the UI to drag a photo
        into the right person's folder. The stem keeps its identity; only the
        containing folder changes."""
        parts = [s for s in raw.split("/") if s]
        if len(parts) != 3:
            return self._json(400, {"error": "want /move/<srcfolder>/<stem>/<destfolder>"})
        srcf = sanitize_folder(parts[0])
        stem = parts[1]
        destf = sanitize_folder(parts[2])
        if not srcf or not destf or not stem:
            return self._json(400, {"error": "bad folder or stem"})
        if srcf == destf:
            return self._json(200, {"moved": stem, "to": destf, "noop": True})
        # find the original's leaf (stem + real extension) in the source folder
        ls = rclone("lsf", f"{SRC}/{srcf}/")
        if ls.returncode != 0:
            return self._json(404, {"error": f"source folder '{srcf}' not found"})
        leaf = None
        for line in ls.stdout.splitlines():
            name = line.strip()
            if name and os.path.splitext(name)[0] == stem:
                leaf = name
                break
        if not leaf:
            return self._json(404, {"error": f"item '{stem}' not in '{srcf}'"})
        # ensure dest exists
        rclone("mkdir", f"{SRC}/{destf}")
        # move the original
        r = rclone("moveto", f"{SRC}/{srcf}/{leaf}", f"{SRC}/{destf}/{leaf}",
                   "--retries", "5", "--low-level-retries", "10")
        if r.returncode != 0:
            return self._json(500, {"error": "move failed", "detail": r.stderr[:200]})
        # move the thumbnail too (best effort — regenerates if missing)
        rclone("moveto", f"{REMOTE}thumbs/{srcf}/{stem}.jpg",
               f"{REMOTE}thumbs/{destf}/{stem}.jpg",
               "--retries", "3", "--low-level-retries", "5")
        _dirty.set()  # rebuild manifest -> item re-keyed to <destf>
        _rebuild_now.set()  # structural change -> rebuild now, skip debounce
        self._json(200, {"moved": stem, "from": srcf, "to": destf,
                         "file": f"by-chat/{destf}/{leaf}"})

    def _have(self):
        """POST /have  body {"stems": [...]} -> {"have": [...]}

        Answers "which of these stems does the gallery already account for?"
        for the collector's reconcile sweep, so it can skip re-downloading
        and re-uploading media the gallery has held for months. 'Accounted
        for' = present in the ingest datemap (every stem ever ingested)
        UNION the exclusion ledger (deliberately deleted — re-pushing those
        is waste too, and the ledger must stay authoritative). Chunks the
        lookup so a large batch (history replay after collector downtime)
        stays within sane request sizes; a caller sending a huge list in one
        body is bounded to HAVE_MAX_STEMS."""
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError) as e:
            return self._json(400, {"error": f"bad json body: {e}"})
        stems = body.get("stems")
        if not isinstance(stems, list) or not stems:
            return self._json(400, {"error": "want non-empty 'stems' list"})
        stems = stems[:HAVE_MAX_STEMS]
        for s in stems:
            if not isinstance(s, str) or not s or "/" in s or ".." in s:
                return self._json(400, {"error": "invalid stem in list"})
        have = load_have_cached()
        return self._json(200, {"have": [s for s in stems if s in have]})

    def _fav_user(self) -> str:
        """Who owns this favorites list.

        lb-01's forward-auth sets X-authentik-username on the upstream request;
        if that ever stops being forwarded every client shares one list, which
        is correct for a single-owner gallery and keeps favorites working
        rather than silently dropping them.
        """
        u = (self.headers.get("X-authentik-username")
             or self.headers.get("X-Forwarded-User") or "").strip()
        return (u[:64] or "shared")

    def _favs(self):
        """POST /favs  body {"folders": ["name", ...]}

        Replaces this user's whole favorites list (the SPA sends the full set;
        merging per-folder would make removals ambiguous). Names are validated
        as plain folder names — no separators, no traversal.
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError) as e:
            return self._json(400, {"error": f"bad json body: {e}"})
        folders = body.get("folders")
        if not isinstance(folders, list):
            return self._json(400, {"error": "want 'folders' list"})
        if len(folders) > 5000:
            return self._json(400, {"error": "too many folders"})
        clean = []
        for n in folders:
            if not isinstance(n, str) or not n or len(n) > 200:
                return self._json(400, {"error": "invalid folder name in list"})
            if "/" in n or ".." in n or "\x00" in n:
                return self._json(400, {"error": "invalid folder name in list"})
            clean.append(n)
        user = self._fav_user()
        with _favs_lock:
            data = load_favs()
            data[user] = clean
            save_favs(data)
        return self._json(200, {"ok": True, "count": len(clean), "user": user})

    def _merges(self):
        """POST /merges  body {"groups": [{id,name,folders,ts,del}, ...], "auto": bool}

        Replaces this user's whole group list (the SPA sends the merged set; it
        reconciles per id on `ts` itself, so a partial write would make the next
        load re-add what it just removed). `auto` is the free/VIP auto-merge
        switch, optional so an older client cannot fail here. Names/ids/folders
        are validated as plain values — no separators, no traversal — because a
        member name is used as a folder key in the SPA's fetch paths.
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError) as e:
            return self._json(400, {"error": f"bad json body: {e}"})
        gs = body.get("groups")
        if not isinstance(gs, list):
            return self._json(400, {"error": "want 'groups' list"})
        auto = body.get("auto")
        if auto is not None and not isinstance(auto, bool):
            return self._json(400, {"error": "want bool 'auto'"})
        # Ungrouping a free/VIP pair must stop the BACKEND deriving it again. The
        # browser sends the folders it just ungrouped; the pairing rule (shared
        # with auto_merge.py) says which derived id that pair would have, and a
        # tombstone for it is written with the same write as the group list.
        unpair = body.get("unpair")
        if unpair is not None:
            if not isinstance(unpair, list) or len(unpair) > 200:
                return self._json(400, {"error": "want 'unpair' list"})
            for n in unpair:
                if not isinstance(n, str) or not n or len(n) > 200:
                    return self._json(400, {"error": "invalid folder in unpair"})
                if "/" in n or ".." in n or "\x00" in n:
                    return self._json(400, {"error": "invalid folder in unpair"})
        if len(gs) > 500:
            return self._json(400, {"error": "too many groups"})
        clean = []
        for g in gs:
            if not isinstance(g, dict):
                return self._json(400, {"error": "group must be an object"})
            gid = g.get("id")
            # ':' is part of the SPA's derived ids (`auto:<base>` for a free/VIP
            # pair); an id is an opaque string inside this JSON, never a path, so
            # the charset only has to exclude separators and traversal.
            if not isinstance(gid, str) or not re.fullmatch(r"[A-Za-z0-9_:-]{1,64}", gid):
                return self._json(400, {"error": "bad group id"})
            name = g.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > 120:
                return self._json(400, {"error": "bad group name"})
            folders = g.get("folders")
            if folders is None:
                folders = []
            if not isinstance(folders, list) or len(folders) > 200:
                return self._json(400, {"error": "bad group folders"})
            fclean = []
            for n in folders:
                if not isinstance(n, str) or not n or len(n) > 200:
                    return self._json(400, {"error": "invalid folder name in group"})
                if "/" in n or ".." in n or "\x00" in n:
                    return self._json(400, {"error": "invalid folder name in group"})
                fclean.append(n)
            try:
                ts = int(g.get("ts") or 0)
            except (TypeError, ValueError):
                return self._json(400, {"error": "bad group ts"})
            out = {"id": gid, "name": name.strip()[:120], "folders": fclean, "ts": ts}
            if g.get("del"):
                out["del"] = 1
            clean.append(out)
        user = self._fav_user()
        with _groups_lock:
            data = load_groups()
            prev = data.get(user) or {"auto": True, "groups": []}
            merged_groups = clean
            if unpair and (_pair_bases or _identity_bases):
                now = int(time.time() * 1000)
                by_id = {g["id"]: g for g in merged_groups}
                keys = list(_pair_bases(unpair)) if _pair_bases else []
                if _identity_bases:
                    # identity pairs have no name marker: ask the same rule that
                    # creates them, using the profile ledger
                    keys += list(_identity_bases(list(unpair), load_profiles()))
                for base in keys:
                    aid = "auto:" + base
                    if aid in by_id:
                        by_id[aid]["del"] = 1
                        by_id[aid]["ts"] = now
                    else:
                        merged_groups.append({"id": aid, "name": base, "folders": [],
                                              "ts": now, "del": 1})
            data[user] = {"auto": prev["auto"] if auto is None else bool(auto),
                          "groups": merged_groups}
            save_groups(data)
        return self._json(200, {"ok": True, "count": len(merged_groups),
                                "auto": data[user]["auto"], "user": user})

    def _profiles(self):
        """POST /ingest/profiles  body {"profiles": {folder: {...}, ...}}

        MERGES rather than replaces: the scraper's cache only holds the accounts it
        has touched recently, so a replace would drop every profile it didn't
        export this run. Fields are hashed by the producer; only names we can
        validate are accepted.
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError) as e:
            return self._json(400, {"error": f"bad json body: {e}"})
        incoming = body.get("profiles")
        if not isinstance(incoming, dict) or len(incoming) > 5000:
            return self._json(400, {"error": "want 'profiles' object"})
        clean = {}
        for folder, p in incoming.items():
            if not isinstance(folder, str) or not folder or len(folder) > 200:
                return self._json(400, {"error": "bad folder in profiles"})
            if "/" in folder or ".." in folder or "\x00" in folder:
                return self._json(400, {"error": "bad folder in profiles"})
            if not isinstance(p, dict):
                return self._json(400, {"error": "profile must be an object"})
            src = str(p.get("source_id") or "")[:64]
            name = str(p.get("name") or "")[:128]
            avatar = str(p.get("avatar") or "")[:64]
            mentions = [str(m)[:40] for m in (p.get("mentions") or []) if isinstance(m, str)][:50]
            try:
                price = float(p.get("price") or 0)
            except (TypeError, ValueError):
                price = 0.0
            try:
                exported = int(p.get("exported") or 0)
            except (TypeError, ValueError):
                exported = 0
            clean[folder] = {"source_id": src, "name": name, "avatar": avatar,
                             "mentions": mentions, "price": price, "exported": exported}
        with _profiles_lock:
            profiles = load_profiles()
            profiles.update(clean)
            save_profiles(profiles)
        return self._json(200, {"ok": True, "merged": len(clean), "total": len(profiles)})

    def _notdup(self):
        """POST /notdup  body {"sig": "<group signature>", "undo": bool}

        Records (or clears) a "these are different files" verdict for a
        duplicate group. Keyed by the group SIGNATURE (sorted member stems),
        never by a group index — indices shift on every rescan. Stored in a
        file the hourly refresh never rewrites, so it survives rebuilds.
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError) as e:
            return self._json(400, {"error": f"bad json body: {e}"})
        sig = str(body.get("sig") or "").strip()
        if not sig:
            return self._json(400, {"error": "want non-empty 'sig'"})
        undo = bool(body.get("undo"))
        with _notdup_lock:
            sigs = load_notdup()
            if undo:
                sigs.discard(sig)
            else:
                sigs.add(sig)
            save_notdup(sigs)
        return self._json(200, {"ok": True, "count": len(sigs), "undo": undo})

    def _sethidden(self):
        """POST /sethidden  body {"stems": [...], "hidden": bool}

        Mark stems as hidden from normal browsing (hidden=true) or explicitly
        kept/visible (hidden=false). Updates the shared hidden.json ledger under
        the fcntl hidden lock, then triggers an immediate manifest rebuild so the
        change goes live without waiting on the hourly cycle. Returns the number
        of stems applied.
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError) as e:
            return self._json(400, {"error": f"bad json body: {e}"})
        stems = body.get("stems")
        hidden = body.get("hidden")
        if not isinstance(stems, list) or not stems:
            return self._json(400, {"error": "want non-empty 'stems' list"})
        if not isinstance(hidden, bool):
            return self._json(400, {"error": "want boolean 'hidden'"})
        # reject anything that could escape the ledger / path semantics
        for s in stems:
            if not isinstance(s, str) or not s or "/" in s or ".." in s:
                return self._json(400, {"error": "invalid stem in list"})
        from dedup_live import HIDDEN_LOCK, load_hidden, save_hidden
        HIDDEN_LOCK.parent.mkdir(parents=True, exist_ok=True)
        with open(HIDDEN_LOCK, "w") as hf:
            fcntl.flock(hf, fcntl.LOCK_EX)
            h = load_hidden()
            for s in stems:
                if hidden:
                    h["hidden"].add(s)
                    h["keep"].discard(s)
                else:
                    h["keep"].add(s)
                    h["hidden"].discard(s)
            save_hidden(h)
        _dirty.set()
        _rebuild_now.set()  # structural change -> rebuild now, skip debounce
        return self._json(200, {"stems": len(stems), "hidden": hidden})

    def _upload(self, raw):
        folder = sanitize_folder(raw)
        if not folder:
            return self._json(400, {"error": "bad folder name"})
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return self._json(400, {"error": "expected multipart/form-data"})
        # cgi.FieldStorage streams large parts to spooled temp files itself; we
        # then move each into a per-request staging dir under their final name.
        fs = cgi.FieldStorage(
            fp=self.rfile, headers=self.headers,
            environ={"REQUEST_METHOD": "POST", "CONTENT_TYPE": ctype},
        )
        items = fs["files"] if "files" in fs else []
        if not isinstance(items, list):
            items = [items]

        # Optional metadata (collector push). Browser uploads omit these.
        # stem_override: preserve source <chatid>_<msgid> identity (enables
        #   dedup + incremental manifest date-fetch).
        # date_override / out_override: keep real message date + received flag.
        # These require the ingest key (a browser session must NOT be able to
        # forge a source stem / out flag).
        keyed = self._key_ok()

        def field(name):
            try:
                v = fs.getfirst(name)
                return v if v else None
            except Exception:  # noqa: BLE001
                return None

        stem_override = field("stem") if keyed else None
        date_override = field("date") if keyed else None
        out_override = (field("out") == "1") if keyed else False
        src_tag = "source" if keyed else "upload"

        # ─── Durable-merge backstop (authoritative): resolve the folder through
        # the redirect map BEFORE writing anything, so even a stale collector
        # cache (a chat_id with no chat_ids mapping that would sanitize back to a
        # merged-away name) cannot recreate a merged-away folder. chat_id is
        # recovered from the collector stem's numeric prefix (CHATID_MSGID) when
        # present; browser uploads (up_*) have none and rely on the name redirect.
        try:
            redirects = load_folder_meta().get("redirects", {}) or {}
            ingest_chat_id = None
            if stem_override:
                ingest_chat_id = (folder_redirect.extract_chat_ids([stem_override]) or [None])[0]
            folder = folder_redirect.resolve_folder(redirects, folder, ingest_chat_id)
        except Exception as e:  # noqa: BLE001 — redirect must never break an upload
            print(f"[upload] redirect resolve failed, using raw folder: {e}", flush=True)

        # Stream each file straight into PENDING/<folder>/ (local disk, LAN
        # speed) and return immediately. The _pusher_worker copies to GDrive
        # out-of-band. We write to <stem><ext>.tmp then atomically rename, so the
        # pusher never grabs a half-written file.
        pdir = PENDING_ROOT / folder
        pdir.mkdir(parents=True, exist_ok=True)
        stored, errors, datemap_add, staged = [], [], {}, []
        excl = load_excluded_cached() if stem_override else set()
        for item in items:
            if not getattr(item, "filename", None):
                continue
            ext = safe_ext(item.filename)
            # honor a provided stem (single-file collector push); else generate
            stem = stem_override if (stem_override and len(items) == 1) else new_stem()
            # Server-side exclusion backstop: a stem the user deleted/deduped
            # must never be re-added by ANY client, however stale. Reject before
            # writing anything. (Browser uploads use generated up_* stems that
            # are never in the ledger; only the stem_override path can collide,
            # hence the `excl` short-circuit above.)
            if excl and (stem in excl):
                errors.append(f"{item.filename}: excluded stem (deleted in gallery)")
                print(f"[upload] rejected excluded stem={stem}", flush=True)
                continue
            # Unique tmp name per request: two concurrent pushes of the SAME
            # stem (the OF wrapper re-pushes a file every 5s while it is still
            # being written) used to collide on one path, so the loser's
            # replace()/stat() hit FileNotFoundError and reported stored=0 —
            # which the wrapper treats as a failed push and parks a recovery
            # copy of media the gallery already had.
            tmp = pdir / f".{stem}{ext}.{os.getpid()}.{time.time_ns()}.tmp"
            try:
                # chunked stream copy — never load whole file in RAM
                with open(tmp, "wb") as out:
                    shutil.copyfileobj(item.file, out, CHUNK)
                sz = tmp.stat().st_size
                if sz == 0:
                    errors.append(f"{item.filename}: empty")
                    tmp.unlink()
                    continue
                if sz > MAX_BYTES:
                    errors.append(f"{item.filename}: too large")
                    tmp.unlink()
                    continue
                # Content-sniff fallback: the source filename didn't carry a
                # recognized extension (safe_ext already gave up -> .bin), but
                # now that the real bytes are on disk we can often recover the
                # true type from its magic header. See sniff_media_ext's
                # docstring for why this matters (manifest visibility +
                # correct video/image classification), not just cosmetics.
                if ext == ".bin":
                    sniffed = sniff_media_ext(tmp)
                    if sniffed:
                        ext = sniffed
                dest = pdir / f"{stem}{ext}"
                date = date_override or exif_date(tmp) or \
                    dt.datetime.fromtimestamp(tmp.stat().st_mtime).isoformat()
                os.replace(tmp, dest)  # atomic; now visible to the pusher
                datemap_add[stem] = {"date": date, "out": out_override, "src": src_tag}
                staged.append((stem, str(dest), ext in VIDEO_EXT))
                stored.append({"stem": stem, "file": f"by-chat/{folder}/{stem}{ext}",
                               "orig": item.filename})
            except Exception as e:  # noqa: BLE001
                errors.append(f"{getattr(item,'filename','?')}: {type(e).__name__}")
                try:
                    tmp.unlink()
                except OSError:
                    pass

        # Record dates now so the manifest is correct once the pusher lands the
        # files in GDrive. The pusher arms the rebuild after the actual push.
        if stored:
            update_datemap(datemap_add)
            _uploads_total[0] += len(stored)
            with _push_lock:
                _pending_count[0] += len(stored)
        # Ingest-time duplicate detection: hash each just-staged non-video file
        # against the shared dedup hash cache and hide any within-HAMMING match
        # via hidden.json. Runs AFTER update_datemap above so the shared datemap
        # already contains the new stems (dates are resolved from it inside the
        # checker). MUST never break the upload response — any failure is logged
        # and swallowed so the client still gets its 200.
        if staged:
            try:
                from dedup_live import check_ingest_batch
                check_ingest_batch(staged,
                                   {s: datemap_add[s]["date"] for s in datemap_add})
            except Exception as e:  # noqa: BLE001 — dedup must never fail an upload
                print(f"[upload] ingest dedup check failed: {e}", flush=True)
        # 'queued' = accepted to local staging, GDrive push is async.
        self._json(200, {"folder": folder, "stored": len(stored),
                         "queued": len(stored), "items": stored,
                         "errors": errors, "async": True})


def _drain_pending_on_start():
    """On startup, re-arm any files left in PENDING from a previous run/crash so
    the pusher flushes them (and clean up orphaned .tmp partials)."""
    try:
        for fdir in PENDING_ROOT.iterdir():
            if not fdir.is_dir():
                continue
            for f in fdir.iterdir():
                if f.name.endswith(".tmp"):
                    try:
                        f.unlink()
                    except OSError:
                        pass
                elif f.is_file():
                    with _push_lock:
                        _pending_count[0] += 1
    except OSError:
        pass


def main():
    _drain_pending_on_start()
    threading.Thread(target=_rebuild_worker, daemon=True).start()
    threading.Thread(target=_pusher_worker, daemon=True).start()
    threading.Thread(target=_mover_worker, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"upload service on {BIND}:{PORT} (debounce {DEBOUNCE}s, async GDrive push)", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
