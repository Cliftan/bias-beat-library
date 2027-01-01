"""Bias Beat Beatmap Library — Flask app.

Catalog, accounts, uploads, favourites, reports and admin moderation.
Postgres when DATABASE_URL is set (Neon), SQLite otherwise.
Uploaded packages are stored as DB blobs (Render's disk is ephemeral).
When Cloudflare R2 is enabled (see R2-MIGRATION.md) new/replaced
packages are dual-written to R2 and downloads redirect to a short-lived
presigned URL; the DB blob stays as fallback until explicitly dropped.
"""
import gc
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
import urllib.request
import zipfile
from collections import defaultdict
from datetime import date, datetime, timezone
from functools import wraps

from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash
import io

from db import DB
from parsing import (ALLOWED_EXTS, CONTENT_TYPES, MAX_UPLOAD_BYTES, UploadError,
                     build_package_cover, extract_package_audio,
                     fallback_max_score, find_package_audio,
                     make_preview_clip, parse_upload)
from r2_guard import GuardConfig, R2Guard
from r2_migrate import migrate_batch, migration_status
from r2_storage import R2Client, R2Config, R2Error, package_key
from seed import seed_catalog
from upload_guard import UploadGuard, UploadGuardConfig

CATEGORIES = ["K-Pop", "Community", "Other"]
DIFFICULTY_FILTERS = ["Trainee", "Debut", "Comeback", "Encore"]
PAGE_SIZE = 12
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,24}$")
# Bulk upload caps: per-file cap stays MAX_UPLOAD_BYTES (25 MB).
MAX_BULK_FILES = 20
MAX_BULK_BYTES = 250 * 1024 * 1024
# A .zip bundle in a bulk upload: entries inspected, beatmap packages
# extracted, everything else ignored.
MAX_BUNDLE_ENTRIES = 100
# Uploads allowed per user per hour, counted per file (a 14-map batch
# plus a duplicate-safe re-run fits comfortably).
UPLOAD_LIMIT_PER_HOUR = 60
# Score submissions allowed per user per hour (game client).
SCORE_LIMIT_PER_HOUR = 120
# Judgement accuracy weights, identical to the game's logic.js
# JUDGEMENTS. Grade thresholds likewise (grade() never returns F).
JUDGEMENT_WEIGHTS = {"Marvelous": 1.0, "Perfect": 0.95, "Great": 0.65,
                     "Good": 0.35, "Bad": 0.15, "Miss": 0.0}
# Judgements that score and grow combo in the game (renderer/game.js
# applyJudgement): Bad/Miss reset combo to 0 and add no score, even
# though Bad still counts 0.15 toward accuracy.
SCORING_JUDGEMENTS = ("Marvelous", "Perfect", "Great", "Good")
# Mods the game reports (core/leaderboard.js sanitizeMods sends
# {mirror, random, noFail} booleans; "no_fail" is accepted as a
# spelling variant and a legacy list of names is tolerated).
KNOWN_MODS = {"mirror", "random", "noFail", "no_fail"}
# Mirror/Random change the chart itself, so those plays never submit
# (the game already withholds them; this is the server-side check).
CHART_ALTERING_MODS = {"mirror", "random"}


def _mods_error(mods):
    """Error string when a score submission's mods are not a shape the
    game can send, else None. No-fail must be a boolean (or listed);
    mirror/random enabled, unknown mods and non-boolean values are
    rejected."""
    if isinstance(mods, dict):
        for name, value in mods.items():
            if name not in KNOWN_MODS:
                return f"Unknown mod: {name}."
            if not isinstance(value, bool):
                return "mods values must be booleans."
            if value and name in CHART_ALTERING_MODS:
                return ("Mirror / Random plays do not submit — "
                        "leaderboards use the original chart.")
        return None
    if isinstance(mods, list):
        for name in mods:
            if not isinstance(name, str) or name not in KNOWN_MODS:
                return "Unknown mod in mods list."
            if name in CHART_ALTERING_MODS:
                return ("Mirror / Random plays do not submit — "
                        "leaderboards use the original chart.")
        return None
    return "mods must be a list or object."


def _counts_score_range(counts, max_combo, note_count, hold_count,
                        chart_max_score):
    """(floor, ceiling) for score given the judgement counts.

    Mirrors the game's scoring (renderer/game.js): a scoring judgement
    adds round(weight * 1000 * (1 + min(combo, 500) / 500)) with combo
    incremented first; Bad/Miss add nothing; a completed hold adds
    +500 and combo+1; holding adds +30 per 120 ms tick.

    Ceiling: the best ordering of the submitted counts (largest
    weights at the largest combos), bounding the combo at the k-th
    scoring hit by k + hold_count (every hold already completed —
    generous, as in parsing._score_bounds) and by the submitted
    max_combo, plus the chart's hold completion/tick allowance.
    That allowance is chart_max_score minus its all-Marvelous
    judgement part (= 500*holds + 30*ticks), so the counts ceiling
    never exceeds the chart ceiling. A legacy chart whose hold_count
    is unknown (-1, unparseable package) assumes every note is a
    ~10 s hold, mirroring parsing.fallback_max_score. An all-Miss
    play held and completed nothing, so its allowance is 0.

    Floor: deliberately loose — half the no-combo base sum. The true
    minimum is near that base sum, but scores only rank upward (a
    too-low score harms nobody) and queued submissions can come from
    an older client, so the floor only rejects absurd combinations
    (e.g. a near-zero score with all-Marvelous counts) rather than
    risking a legit play."""
    weights = sorted(
        JUDGEMENT_WEIGHTS[name]
        for name in SCORING_JUDGEMENTS for _ in range(counts[name]))
    base = sum(weight * 1000 for weight in weights)
    if hold_count is None or hold_count < 0:
        holds = note_count
        allowance = 500 * holds + 30 * 83 * holds
    else:
        holds = min(hold_count, note_count)
        all_marvelous = sum(
            round(1000 * (1 + min(i + holds, 500) / 500))
            for i in range(1, note_count + 1))
        allowance = max(0, (chart_max_score or 0) - all_marvelous)
    if counts["Miss"] >= note_count:
        allowance = 0
    combo_cap = max(1, max_combo)
    judgement_ceiling = sum(
        # JS Math.round is half-up; Python round() is banker's and
        # could put the ceiling a point under a legit score.
        math.floor(weight * 1000
                   * (1 + min(k + holds, combo_cap, 500) / 500) + 0.5)
        for k, weight in enumerate(weights, start=1))
    return int(base // 2), judgement_ceiling + allowance


# Every beatmaps column except file_blob. Listing/detail queries must
# use this: SELECT b.* dragged each ~7 MB package blob into memory on
# every catalog page (12 rows = ~84 MB per request), which OOM-killed
# the 512 MB free-tier worker when it coincided with a bulk upload.
BEATMAP_COLUMNS = (
    "id", "owner_id", "mapper_name", "title", "artist", "genre",
    "category", "tags", "description", "bpm", "length_sec", "file_name",
    "file_size", "file_hash", "content_type", "has_audio", "audio_name",
    "audio_mime", "audio_size", "audio_checked", "preview_size",
    # Cover metadata only — cover_blob itself is never selected in
    # listings (same memory lesson as file_blob/preview_blob).
    "cover_mime", "cover_size", "cover_hash",
    "external_url",
    "seed_key", "hidden", "downloads", "created_at", "updated_at",
)


# ---------- latest game download ----------
# The Download Game button must always land on the newest release
# without manual link updates: /download-game resolves the newest
# installer and redirects to it. Primary source is the electron-updater
# manifest (latest.yml) attached to every release, fetched via
# releases/latest/download/latest.yml — a plain release-asset download
# with no API quota. (The unauthenticated GitHub API allows only
# 60 req/hour per IP, which a shared hosting egress IP can exhaust;
# it is kept only as a secondary source.) Results are cached in
# memory. Any failure falls back to the releases/latest page, which
# GitHub itself resolves to the newest release — the button never
# breaks. Version and filename from the manifest are validated
# strictly and the redirect URL is constructed locally, so a malformed
# or hostile manifest cannot turn this into an open redirect.
GITHUB_LATEST_YML_URL = (
    "https://github.com/Cliftan/bias-beat/releases/latest/download/"
    "latest.yml")
GITHUB_LATEST_RELEASE_API = (
    "https://api.github.com/repos/Cliftan/bias-beat/releases/latest")
RELEASES_LATEST_URL = "https://github.com/Cliftan/bias-beat/releases/latest"
_RELEASE_DOWNLOAD_PREFIX = (
    "https://github.com/Cliftan/bias-beat/releases/download/")
_INSTALLER_RE = re.compile(r"^BiasBeat-Setup-[0-9A-Za-z.+\-]+\.exe$")
_VERSION_RE = re.compile(
    r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.\-]+)?(?:\+[0-9A-Za-z.\-]+)?$")
_release_cache = {"url": None, "expires": 0.0}
_release_cache_lock = threading.Lock()


def _installer_url_from_latest_yml(text):
    """Installer URL from a latest.yml manifest body, or None.

    Parses only the top-level `version:` and `path:` lines and
    requires them to agree (BiasBeat-Setup-<version>.exe).
    """
    version = None
    path = None
    for line in text.splitlines():
        if line.startswith("version:"):
            version = line.split(":", 1)[1].strip().strip("'\"")
        elif line.startswith("path:"):
            path = line.split(":", 1)[1].strip().strip("'\"")
    if not version or not path:
        return None
    if not _VERSION_RE.match(version):
        return None
    if path != f"BiasBeat-Setup-{version}.exe":
        return None
    if not _INSTALLER_RE.match(path):
        return None
    return f"{_RELEASE_DOWNLOAD_PREFIX}v{version}/{path}"


def _fetch_installer_url_via_latest_yml():
    req = urllib.request.Request(GITHUB_LATEST_YML_URL, headers={
        "User-Agent": "bias-beat-library",
    })
    with urllib.request.urlopen(req, timeout=3) as resp:
        # Manifest is ~350 bytes; cap the read defensively.
        body = resp.read(65536)
    return _installer_url_from_latest_yml(body.decode("utf-8", "replace"))


def _fetch_installer_url_via_api():
    req = urllib.request.Request(GITHUB_LATEST_RELEASE_API, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "bias-beat-library",
    })
    with urllib.request.urlopen(req, timeout=3) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    for asset in payload.get("assets") or []:
        name = asset.get("name") or ""
        url = asset.get("browser_download_url") or ""
        if _INSTALLER_RE.match(name) and url.startswith(
                _RELEASE_DOWNLOAD_PREFIX):
            return url
    return None


def _fetch_latest_installer_url():
    """Newest installer URL: latest.yml first, API second, else None."""
    for fetch in (_fetch_installer_url_via_latest_yml,
                  _fetch_installer_url_via_api):
        try:
            url = fetch()
        except Exception:
            url = None
        if url:
            return url
    return None


def latest_game_download_url():
    now = time.time()
    with _release_cache_lock:
        if _release_cache["url"] and now < _release_cache["expires"]:
            return _release_cache["url"]
    try:
        url = _fetch_latest_installer_url()
    except Exception:
        url = None
    if url:
        ttl = 3600  # newest installer: refresh hourly
    else:
        url = RELEASES_LATEST_URL
        ttl = 300  # failure fallback: retry resolution in 5 minutes
    with _release_cache_lock:
        _release_cache.update(url=url, expires=now + ttl)
    return url


def beatmap_columns(alias="b"):
    prefix = f"{alias}." if alias else ""
    return ", ".join(prefix + c for c in BEATMAP_COLUMNS)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fmt_length(sec):
    sec = int(sec or 0)
    return f"{sec // 60}:{sec % 60:02d}" if sec else "—"


def cover_hue(title, artist):
    digest = hashlib.md5(f"{artist}-{title}".encode()).hexdigest()
    return int(digest[:4], 16) % 360


class RateLimiter:
    """Tiny in-memory limiter (single-instance free tier is fine)."""
    def __init__(self):
        self.hits = defaultdict(list)

    def allow(self, key, limit, window_sec, cost=1):
        now = time.time()
        bucket = [t for t in self.hits[key] if now - t < window_sec]
        if len(bucket) + cost > limit:
            self.hits[key] = bucket
            return False
        bucket.extend([now] * cost)
        self.hits[key] = bucket
        return True


def backfill_audio_metadata(db):
    """Fill has_audio/audio_* for rows stored before previews existed
    (audio_checked = 0) by inspecting the package blob. Charts-only
    packages correctly end up has_audio = 0. Idempotent; each row is
    inspected once."""
    # One blob at a time: selecting every unchecked package at once
    # would hold the whole catalog in memory on boot.
    ids = [r["id"] for r in db.query(
        "SELECT id FROM beatmaps WHERE audio_checked = 0")]
    for bid in ids:
        row = db.query_one(
            "SELECT file_blob FROM beatmaps WHERE id = ?", (bid,))
        blob = row["file_blob"] if row else None
        audio = find_package_audio(blob) if blob else None
        del blob, row
        if audio:
            db.execute(
                "UPDATE beatmaps SET has_audio = 1, audio_name = ?, audio_mime = ?,"
                " audio_size = ?, audio_checked = 1 WHERE id = ?",
                (audio["name"], audio["mime"], audio["size"], bid))
        else:
            db.execute(
                "UPDATE beatmaps SET has_audio = 0, audio_name = NULL,"
                " audio_mime = NULL, audio_size = 0, audio_checked = 1 WHERE id = ?",
                (bid,))
    return len(ids)


def build_preview_clip(data, audio, length_sec):
    """Pre-cut preview clip bytes for a package, or None."""
    if not data or not audio:
        return None
    raw = extract_package_audio(data, audio["name"])
    if not raw:
        return None
    return make_preview_clip(raw, audio.get("mime"), length_sec)


def backfill_preview_clips(db):
    """Cut preview clips for rows stored before clips existed.

    One package blob at a time; each row is inspected once
    (preview_checked). Runs in a background thread on boot so a
    catalog of large packages cannot delay startup/health checks —
    the preview endpoint falls back to the full audio until a
    row's clip lands.
    """
    ids = [r["id"] for r in db.query(
        "SELECT id FROM beatmaps WHERE has_audio = 1"
        " AND preview_checked = 0")]
    for bid in ids:
        row = db.query_one(
            "SELECT file_blob, audio_name, audio_mime, length_sec"
            " FROM beatmaps WHERE id = ?", (bid,))
        clip = None
        if row and row["file_blob"] and row["audio_name"]:
            clip = build_preview_clip(
                row["file_blob"],
                {"name": row["audio_name"], "mime": row["audio_mime"]},
                row["length_sec"])
        del row
        db.execute(
            "UPDATE beatmaps SET preview_blob = ?, preview_size = ?,"
            " preview_checked = 1 WHERE id = ?",
            (db.blob(clip) if clip else None,
             len(clip) if clip else 0, bid))
    return len(ids)


def cover_columns(db, data):
    """(blob, mime, size, hash) SQL params for a package's cover.

    All-None/0 when the package has no usable background image —
    the catalog then falls back to the gradient cover.
    """
    cover = build_package_cover(data) if data else None
    if not cover:
        return None, None, 0, None
    return (db.blob(cover["blob"]), cover["mime"], cover["size"],
            hashlib.sha256(cover["blob"]).hexdigest())


def backfill_covers(db):
    """Extract covers for rows stored before covers existed.

    One package blob at a time; each row inspected once
    (cover_checked). Background thread on boot, like preview clips:
    cards show the gradient until a row's cover lands.
    """
    ids = [r["id"] for r in db.query(
        "SELECT id FROM beatmaps WHERE cover_checked = 0")]
    for bid in ids:
        row = db.query_one(
            "SELECT file_blob FROM beatmaps WHERE id = ?", (bid,))
        blob = row["file_blob"] if row else None
        cover = build_package_cover(blob) if blob else None
        del blob, row
        if cover:
            db.execute(
                "UPDATE beatmaps SET cover_blob = ?, cover_mime = ?,"
                " cover_size = ?, cover_hash = ?, cover_checked = 1"
                " WHERE id = ?",
                (db.blob(cover["blob"]), cover["mime"], cover["size"],
                 hashlib.sha256(cover["blob"]).hexdigest(), bid))
        else:
            db.execute(
                "UPDATE beatmaps SET cover_blob = NULL, cover_mime = NULL,"
                " cover_size = 0, cover_hash = NULL, cover_checked = 1"
                " WHERE id = ?", (bid,))
    return len(ids)


def backfill_ratings_once(db):
    """One-time recompute of stored star ratings with the standardized
    formula (parsing._rating, identical to the game). Marker-gated so
    it runs once; new uploads already use the new formula. One package
    blob at a time, difficulties matched by name+keys."""
    db.execute("CREATE TABLE IF NOT EXISTS app_meta"
               " (key TEXT PRIMARY KEY, value TEXT)")
    done = db.query_one("SELECT value FROM app_meta WHERE key = ?",
                        ("rating_standardized_2026_12_24",))
    if done:
        return 0
    ids = [r["id"] for r in db.query(
        "SELECT id FROM beatmaps WHERE file_blob IS NOT NULL")]
    updated = 0
    for bid in ids:
        row = db.query_one(
            "SELECT file_blob, file_name FROM beatmaps WHERE id = ?",
            (bid,))
        if not row or not row["file_blob"]:
            continue
        try:
            parsed = parse_upload(row["file_name"] or "map.biasbeatset",
                                  bytes(row["file_blob"]))
        except Exception:
            continue
        del row
        for d in parsed.get("difficulties") or []:
            db.execute(
                "UPDATE difficulties SET star_rating = ?"
                " WHERE beatmap_id = ? AND name = ? AND keys = ?",
                (d["star_rating"], bid, d["name"], d["keys"]))
            updated += 1
    db.execute("INSERT INTO app_meta (key, value) VALUES (?, ?)"
               " ON CONFLICT (key) DO NOTHING",
               ("rating_standardized_2026_12_24",
                datetime.now(timezone.utc).isoformat()))
    return updated


def backfill_media(db):
    """Boot backfills that inspect package blobs, run sequentially in
    one background thread so two of them never hold large packages
    (plus a decoded image) in memory at the same time."""
    try:
        backfill_ratings_once(db)
    except Exception:
        pass  # never let rating recompute block preview/cover backfills
    backfill_preview_clips(db)
    backfill_covers(db)


def backfill_file_hashes(db):
    """SHA-256 for rows stored before bulk-upload duplicate detection.
    Idempotent; each legacy row is hashed once."""
    ids = [r["id"] for r in db.query(
        "SELECT id FROM beatmaps"
        " WHERE file_hash IS NULL AND file_blob IS NOT NULL")]
    for bid in ids:
        row = db.query_one(
            "SELECT file_blob FROM beatmaps WHERE id = ?", (bid,))
        if row and row["file_blob"]:
            digest = hashlib.sha256(row["file_blob"]).hexdigest()
            db.execute("UPDATE beatmaps SET file_hash = ? WHERE id = ?",
                       (digest, bid))
        del row
    return len(ids)


def merge_tags(*tag_strings):
    """Join comma-separated tag lists, de-duplicated case-insensitively."""
    seen, out = set(), []
    for tags in tag_strings:
        for tag in (tags or "").split(","):
            tag = tag.strip()
            if tag and tag.lower() not in seen:
                seen.add(tag.lower())
                out.append(tag)
    return ", ".join(out)[:300]


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        # Bulk posts can carry a whole batch; per-file and per-batch
        # caps are enforced in the upload views.
        MAX_CONTENT_LENGTH=MAX_BULK_BYTES + 1024 * 1024,
        # Multipart file parts spool to temp files on disk past this
        # size instead of RAM (a 59 MB bundle must not sit in memory).
        MAX_FORM_MEMORY_SIZE=512 * 1024,
        MAX_FORM_PARTS=100,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER_EXTERNAL_URL", "").startswith("https")),
        ADMIN_USERNAME=os.environ.get("ADMIN_USERNAME", ""),
        # Cloudflare R2 package storage (R2-MIGRATION.md). Off unless
        # R2_ENABLED is truthy AND all credentials are set; with R2
        # off every path below is the original DB-blob behaviour.
        R2_ACCOUNT_ID=os.environ.get("R2_ACCOUNT_ID", ""),
        R2_ACCESS_KEY_ID=os.environ.get("R2_ACCESS_KEY_ID", ""),
        R2_SECRET_ACCESS_KEY=os.environ.get("R2_SECRET_ACCESS_KEY", ""),
        R2_BUCKET=os.environ.get("R2_BUCKET", ""),
        R2_ENABLED=os.environ.get("R2_ENABLED", ""),
        R2_PRESIGN_TTL=os.environ.get("R2_PRESIGN_TTL", "300"),
        # Default 0: keep the DB blob as fallback/rollback even after
        # a verified R2 upload. See R2-MIGRATION.md before enabling.
        R2_DROP_BLOB_AFTER_UPLOAD=os.environ.get(
            "R2_DROP_BLOB_AFTER_UPLOAD", "0"),
        # Free-tier guardrails (r2_guard.py): hard caps at 90% of
        # the R2 free allowance, warnings at 70%. Blocked R2 writes/
        # downloads fall back to DB blobs. Keep enabled.
        R2_GUARD_ENABLED=os.environ.get("R2_GUARD_ENABLED", "1"),
        R2_GUARD_STORAGE_WARN_BYTES=os.environ.get(
            "R2_GUARD_STORAGE_WARN_BYTES", ""),
        R2_GUARD_STORAGE_HARD_BYTES=os.environ.get(
            "R2_GUARD_STORAGE_HARD_BYTES", ""),
        R2_GUARD_CLASS_A_WARN=os.environ.get("R2_GUARD_CLASS_A_WARN", ""),
        R2_GUARD_CLASS_A_HARD=os.environ.get("R2_GUARD_CLASS_A_HARD", ""),
        R2_GUARD_CLASS_B_WARN=os.environ.get("R2_GUARD_CLASS_B_WARN", ""),
        R2_GUARD_CLASS_B_HARD=os.environ.get("R2_GUARD_CLASS_B_HARD", ""),
        # Upload abuse protections (upload_guard.py).
        UPLOAD_DAILY_COUNT=os.environ.get("UPLOAD_DAILY_COUNT", ""),
        UPLOAD_DAILY_BYTES=os.environ.get("UPLOAD_DAILY_BYTES", ""),
        UPLOAD_NEW_ACCOUNT_DAYS=os.environ.get(
            "UPLOAD_NEW_ACCOUNT_DAYS", ""),
        UPLOAD_NEW_DAILY_COUNT=os.environ.get(
            "UPLOAD_NEW_DAILY_COUNT", ""),
        UPLOAD_NEW_DAILY_BYTES=os.environ.get(
            "UPLOAD_NEW_DAILY_BYTES", ""),
        UPLOAD_HOURLY_COUNT=os.environ.get("UPLOAD_HOURLY_COUNT", ""),
        UPLOAD_NEW_HOURLY_COUNT=os.environ.get(
            "UPLOAD_NEW_HOURLY_COUNT", ""),
        UPLOAD_MAX_DURATION_SEC=os.environ.get(
            "UPLOAD_MAX_DURATION_SEC", ""),
        UPLOAD_GLOBAL_WARN_BYTES=os.environ.get(
            "UPLOAD_GLOBAL_WARN_BYTES", ""),
        UPLOAD_GLOBAL_HARD_BYTES=os.environ.get(
            "UPLOAD_GLOBAL_HARD_BYTES", ""),
        # Injectable client for tests; None = build from the env above.
        R2_CLIENT=None,
        # None = decide from SEED_STARTER_CATALOG env (default off).
        SEED_STARTER_CATALOG=None,
        TESTING=False,
    )
    if config:
        app.config.update(config)

    _r2_boot = R2Config(
        account_id=app.config.get("R2_ACCOUNT_ID"),
        access_key_id=app.config.get("R2_ACCESS_KEY_ID"),
        secret_access_key=app.config.get("R2_SECRET_ACCESS_KEY"),
        bucket=app.config.get("R2_BUCKET"),
        enabled=app.config.get("R2_ENABLED"))
    if (_r2_boot.enabled_flag and not _r2_boot.configured
            and app.config.get("R2_CLIENT") is None):
        app.logger.warning(
            "R2_ENABLED is set but %s missing; serving DB blobs only",
            ", ".join(_r2_boot.missing()))
    db = DB(database_url=app.config.get("DATABASE_URL"),
            sqlite_path=app.config.get("SQLITE_PATH"))
    app.extensions["db"] = db
    limiter = RateLimiter()
    db.init_schema()
    # Deletes legacy in-game rows always, and the seeded starter rows
    # unless starter seeding is explicitly enabled (SEED_STARTER_CATALOG=1).
    seed_catalog(db, include_starters=app.config.get("SEED_STARTER_CATALOG"))
    backfill_audio_metadata(db)
    backfill_file_hashes(db)
    clip_thread = threading.Thread(
        target=backfill_media, args=(db,), daemon=True,
        name="media-backfill")
    clip_thread.start()
    app.extensions["preview_clip_thread"] = clip_thread

    # ---------- helpers ----------
    @app.before_request
    def load_user():
        g.user = None
        uid = session.get("user_id")
        if uid:
            g.user = db.query_one("SELECT * FROM users WHERE id = ?", (uid,))
            if not g.user:
                session.clear()
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)

    @app.context_processor
    def inject():
        return {"current_user": g.get("user"), "csrf_token": session.get("csrf", ""),
                "release_url": url_for("download_game"),
                "fmt_length": fmt_length,
                "cover_hue": cover_hue, "categories": CATEGORIES,
                "max_bulk_files": MAX_BULK_FILES,
                "max_bulk_mb": MAX_BULK_BYTES // (1024 * 1024)}

    @app.after_request
    def security_headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; base-uri 'self'; form-action 'self'")
        if request.path.startswith("/api/"):
            # Game client (Electron renderer) is cross-origin. Bearer
            # tokens only — no cookies — so a wildcard origin is safe
            # and preflight (automatic OPTIONS) gets these too.
            resp.headers["Access-Control-Allow-Origin"] = "*"
            resp.headers["Access-Control-Allow-Headers"] = \
                "Authorization, Content-Type"
            resp.headers["Access-Control-Allow-Methods"] = \
                "GET, POST, DELETE, OPTIONS"
        return resp

    def check_csrf():
        token = request.form.get("csrf_token", "")
        if not token or not secrets.compare_digest(token, session.get("csrf", "")):
            abort(400, "Invalid form token. Go back and try again.")

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not g.user:
                flash("Log in to do that.", "error")
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)
        return wrapped

    def admin_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not g.user or not g.user["is_admin"]:
                abort(403)
            return view(*args, **kwargs)
        return wrapped

    def maybe_promote_admin(user):
        admin_name = (app.config.get("ADMIN_USERNAME") or "").strip().lower()
        if admin_name and user["username_lower"] == admin_name:
            if not user["is_admin"]:
                db.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (user["id"],))
                user["is_admin"] = 1
            # Claim any seeded listings (only present if starter
            # seeding was explicitly enabled).
            db.execute("UPDATE beatmaps SET owner_id = ? WHERE seed_key IS NOT NULL"
                       " AND owner_id IS NULL", (user["id"],))

    def beatmap_row(bid):
        return db.query_one(
            f"SELECT {beatmap_columns()},"
            " (SELECT COUNT(*) FROM favourites f WHERE f.beatmap_id = b.id)"
            " AS fav_count FROM beatmaps b WHERE b.id = ?", (bid,))

    def visible_or_404(bm):
        if not bm:
            abort(404)
        if bm["hidden"] and not (g.user and (g.user["is_admin"] or g.user["id"] == bm["owner_id"])):
            abort(404)
        return bm

    def attach_difficulties(rows):
        if not rows:
            return rows
        ids = [r["id"] for r in rows]
        marks = ", ".join("?" for _ in ids)
        diffs = db.query(f"SELECT * FROM difficulties WHERE beatmap_id IN ({marks})"
                         " ORDER BY star_rating ASC, id ASC", ids)
        by_map = defaultdict(list)
        for d in diffs:
            d["key_count"] = d["keys"]  # Jinja would resolve .keys to dict.keys
            by_map[d["beatmap_id"]].append(d)
        for r in rows:
            r["difficulties"] = by_map.get(r["id"], [])
        return rows

    def daily_spotlight_row(day=None):
        """Daily Spotlight pick: rotate through visible catalog rows
        ordered by id, index = ordinal(date) % count. Single source
        of truth for the homepage hero AND GET /api/daily-spotlight
        (the game client fetches it so its tile shows the same pick;
        favourites/bias never influence it). Blob-free columns."""
        day = day or date.today()
        count = db.query_one(
            "SELECT COUNT(*) AS n FROM beatmaps WHERE hidden = 0")["n"]
        if not count:
            return None
        offset = day.toordinal() % count
        row = db.query_one(
            f"SELECT {beatmap_columns()},"
            " (SELECT COUNT(*) FROM favourites f WHERE f.beatmap_id = b.id)"
            " AS fav_count FROM beatmaps b WHERE b.hidden = 0"
            " ORDER BY b.id ASC LIMIT 1 OFFSET ?", (offset,))
        if row:
            attach_difficulties([row])
        return row

    def insert_difficulties(beatmap_id, difficulties):
        """Store parsed difficulties incl. leaderboard score bounds.

        max_score/hold_count default to the legacy sentinels (0/-1)
        for pending uploads parsed before they existed; the first
        score submission backfills them from the stored package.
        """
        for d in difficulties:
            db.execute("INSERT INTO difficulties (beatmap_id, name, keys, star_rating,"
                       " note_count, max_score, hold_count)"
                       " VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (beatmap_id, d["name"], d["keys"], d["star_rating"],
                        d["note_count"], d.get("max_score", 0),
                        d.get("hold_count", -1)))

    def r2_settings():
        """Current R2 config from app.config (read per-request so a
        config flip / test injection takes effect without rebuild)."""
        return R2Config(
            account_id=app.config.get("R2_ACCOUNT_ID"),
            access_key_id=app.config.get("R2_ACCESS_KEY_ID"),
            secret_access_key=app.config.get("R2_SECRET_ACCESS_KEY"),
            bucket=app.config.get("R2_BUCKET"),
            enabled=app.config.get("R2_ENABLED"),
            presign_ttl=app.config.get("R2_PRESIGN_TTL"),
            drop_blob_after_upload=app.config.get(
                "R2_DROP_BLOB_AFTER_UPLOAD"))

    def r2_client(settings=None):
        """The R2 client to use, or None when R2 is off/misconfigured.
        Returning None always means 'use the DB blob' — R2 problems
        must never break uploads or downloads."""
        settings = settings or r2_settings()
        injected = app.config.get("R2_CLIENT")
        if injected is not None:
            return injected if settings.enabled_flag else None
        if not settings.enabled:
            return None
        return R2Client(settings)

    def r2_guard():
        return R2Guard(db, GuardConfig.from_mapping(app.config))

    def r2_guard_log(context):
        """Log warn/hard guard levels so Render logs show approach."""
        try:
            status = r2_guard().status()
        except Exception:
            return
        if status["level"] != "ok":
            upload_guard().alert(
                f"r2_guard_{status['level']}",
                f"R2 guard {status['level']} ({context}): storage "
                f"{status['storage_bytes_catalogued']}/"
                f"{status['storage_hard_bytes']}, Class A "
                f"{status['class_a_ops']}/{status['class_a_hard']}, "
                f"Class B {status['class_b_ops']}/"
                f"{status['class_b_hard']}.")
            app.logger.warning(
                "R2 guard %s (%s): storage=%s/%s class_a=%s/%s "
                "class_b=%s/%s blocked_writes=%s blocked_downloads=%s",
                status["level"], context,
                status["storage_bytes_catalogued"],
                status["storage_hard_bytes"], status["class_a_ops"],
                status["class_a_hard"], status["class_b_ops"],
                status["class_b_hard"], status["blocked_writes"],
                status["blocked_downloads"])

    def upload_guard():
        return UploadGuard(db, UploadGuardConfig.from_mapping(app.config))

    def upload_rate_ok():
        """Hourly rate limit; admins exempt, new accounts tighter."""
        limits = upload_guard().limits_for(g.user)
        if limits["admin_exempt"]:
            return True
        return limiter.allow(f"upload:{g.user['id']}",
                             limits["hourly_count"], 3600)

    def validate_package(parsed, data, digest, replacing_id=None):
        """Duration + exact-duplicate checks. Error string or None."""
        max_dur = upload_guard().config.max_duration_sec
        if int(parsed.get("length_sec") or 0) > max_dur:
            return (f"That song is too long ({parsed['length_sec']}s; "
                    f"{max_dur}s max).")
        # Exact duplicate by the same owner is rejected; another
        # mapper may legitimately list the identical package (the
        # leaderboard disambiguates by mapper), and content-addressed
        # R2 storage dedupes the bytes either way.
        row = db.query_one(
            "SELECT id FROM beatmaps WHERE file_hash = ?"
            " AND owner_id = ? ORDER BY id ASC LIMIT 1",
            (digest, g.user["id"]))
        if row and row["id"] != replacing_id:
            return "You already uploaded that exact package."
        return None

    def store_package_r2(data, digest, content_type):
        """Dual-write a package to R2 when enabled.

        Returns (file_r2_key, blob_bytes_to_store). On any R2 failure
        returns (None, data): the upload still succeeds blob-only and
        downloads keep working. The blob is dropped only when
        R2_DROP_BLOB_AFTER_UPLOAD is on AND the object verified
        (HEAD size + sha256 metadata) after the PUT.
        """
        settings = r2_settings()
        client = r2_client(settings)
        if client is None:
            return None, data
        key = package_key(digest)
        allowed, reason = r2_guard().reserve_write(key, len(data))
        if not allowed:
            app.logger.warning(
                "R2 guard blocked dual-write (%s); storing DB blob only",
                reason)
            r2_guard_log("blocked write")
            return None, data
        try:
            client.put_object(key, data, content_type=content_type,
                              sha256_hex=digest)
            if not client.verify_object(key, len(data), digest):
                raise R2Error(f"R2 verify failed for {key}")
        except Exception as exc:  # R2 must never fail an upload
            app.logger.warning(
                "R2 dual-write failed (%s); storing DB blob only", exc)
            return None, data
        r2_guard_log("after write")
        return key, (None if settings.drop_blob_after_upload else data)

    def publish_beatmap(owner_id, mapper_name, parsed, file_name, data,
                        title, artist, genre, category, tags, description="",
                        digest=None):
        """Insert a listing + difficulties from a parsed upload."""
        audio = parsed.get("audio")
        if audio is None and "audio" not in parsed:
            # Pending upload parsed before previews existed.
            audio = find_package_audio(data)
        clip = build_preview_clip(data, audio, parsed["length_sec"])
        cover_blob, cover_mime, cover_size, cover_hash = cover_columns(db, data)
        digest = digest or hashlib.sha256(data).hexdigest()
        content_type = CONTENT_TYPES.get(parsed["ext"],
                                         "application/octet-stream")
        r2_key, blob_data = store_package_r2(data, digest, content_type)
        bid = db.insert(
            "INSERT INTO beatmaps (owner_id, mapper_name, title, artist, genre, category,"
            " tags, description, bpm, length_sec, file_name, file_blob, file_size,"
            " file_hash, file_r2_key, content_type, has_audio, audio_name, audio_mime, audio_size,"
            " audio_checked, preview_blob, preview_size, preview_checked,"
            " cover_blob, cover_mime, cover_size, cover_hash, cover_checked,"
            " external_url, seed_key, hidden, downloads,"
            " created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1,"
            " ?, ?, 1, ?, ?, ?, ?, 1, NULL, NULL, 0, 0, ?, ?)",
            (owner_id, mapper_name, title, artist, genre, category, tags,
             description, parsed["bpm"], parsed["length_sec"], file_name,
             db.blob(blob_data), len(data),
             digest, r2_key, content_type,
             1 if audio else 0,
             audio["name"] if audio else None,
             audio["mime"] if audio else None,
             audio["size"] if audio else 0,
             db.blob(clip) if clip else None,
             len(clip) if clip else 0,
             cover_blob, cover_mime, cover_size, cover_hash,
             now_iso(), now_iso()))
        insert_difficulties(bid, parsed["difficulties"])
        return bid

    def normalize_identity(value):
        """Case/whitespace-insensitive identity for duplicate matching."""
        return " ".join(str(value or "").split()).casefold()

    def prune_scores(beatmap_id, new_difficulties):
        """Drop leaderboard scores whose difficulty changed or vanished.

        Called when a listing's package is replaced/updated in place:
        a score only survives if a new difficulty still has the same
        normalized name + keys + note_count it was set on.
        """
        keep = {(normalize_identity(d["name"]), d["keys"], d["note_count"])
                for d in new_difficulties}
        rows = db.query(
            "SELECT id, difficulty_name, keys, note_count FROM scores"
            " WHERE beatmap_id = ?", (beatmap_id,))
        for row in rows:
            if (normalize_identity(row["difficulty_name"]), row["keys"],
                    row["note_count"]) not in keep:
                db.execute("DELETE FROM scores WHERE id = ?", (row["id"],))

    # ---------- leaderboard / game API helpers ----------
    def match_difficulty(title, artist, mapper, difficulty, keys, note_count):
        """Match a played chart to a visible library difficulty.

        Identity is normalized title+artist+difficulty name, plus exact
        keys+note_count. Mapper is only a tiebreak: a single candidate
        matches even if its mapper credit differs (single uploads are
        credited to the uploader, not the chart's creator), while
        several candidates need exactly one mapper_name match or the
        play is ambiguous and matches nothing. Returns a candidate
        dict or None. Identity columns only — never package blobs.
        """
        rows = db.query(
            "SELECT b.id AS beatmap_id, b.title, b.artist, b.mapper_name,"
            " d.id AS diff_id, d.name AS diff_name, d.keys, d.note_count,"
            " d.max_score, d.hold_count"
            " FROM beatmaps b JOIN difficulties d ON d.beatmap_id = b.id"
            " WHERE b.hidden = 0 AND d.keys = ? AND d.note_count = ?",
            (keys, note_count))
        want = (normalize_identity(title), normalize_identity(artist),
                normalize_identity(difficulty))
        candidates = [r for r in rows
                      if (normalize_identity(r["title"]),
                          normalize_identity(r["artist"]),
                          normalize_identity(r["diff_name"])) == want]
        if not candidates:
            return None
        # Duplicate difficulty rows on one listing are one match;
        # keep the most generous score bound among them.
        by_map = {}
        for r in candidates:
            current = by_map.get(r["beatmap_id"])
            if current is None or (r["max_score"] or 0) > (current["max_score"] or 0):
                by_map[r["beatmap_id"]] = r
        candidates = list(by_map.values())
        if len(candidates) == 1:
            return candidates[0]
        mapper_norm = normalize_identity(mapper)
        if mapper_norm:
            preferred = [r for r in candidates
                         if normalize_identity(r["mapper_name"]) == mapper_norm]
            if len(preferred) == 1:
                return preferred[0]
        return None  # ambiguous

    def score_entry(row, rank):
        try:
            counts = json.loads(row.get("counts_json") or "{}")
        except ValueError:
            counts = {}
        try:
            mods = json.loads(row.get("mods_json") or "[]")
        except ValueError:
            mods = []
        return {"id": row["id"], "rank": rank, "username": row["username"],
                "score": row["score"], "accuracy": row["accuracy"],
                "max_combo": row["max_combo"], "grade": row["grade"],
                "counts": counts, "rate": row["rate"], "mods": mods,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"]}

    def leaderboard_rows(beatmap_id, difficulty_name, keys, note_count):
        return db.query(
            "SELECT s.*, u.username FROM scores s"
            " JOIN users u ON u.id = s.user_id"
            " WHERE s.beatmap_id = ? AND LOWER(s.difficulty_name) = LOWER(?)"
            " AND s.keys = ? AND s.note_count = ?"
            " ORDER BY s.score DESC, s.accuracy DESC,"
            " s.updated_at ASC, s.id ASC",
            (beatmap_id, difficulty_name, keys, note_count))

    def leaderboard_payload(candidate, user):
        rows = leaderboard_rows(candidate["beatmap_id"],
                                candidate["diff_name"], candidate["keys"],
                                candidate["note_count"])
        entries = [score_entry(r, i + 1) for i, r in enumerate(rows[:10])]
        me = None
        if user:
            for i, r in enumerate(rows):
                if r["user_id"] == user["id"]:
                    me = score_entry(r, i + 1)
                    break
        return {
            "matched": True,
            "beatmap": {"id": candidate["beatmap_id"],
                        "title": candidate["title"],
                        "artist": candidate["artist"],
                        "mapper": candidate["mapper_name"]},
            "difficulty": {"name": candidate["diff_name"],
                           "keys": candidate["keys"],
                           "note_count": candidate["note_count"],
                           "max_score": candidate["max_score"]},
            "entries": entries, "total": len(rows), "me": me,
        }

    def ensure_max_score(candidate):
        """Fill a legacy difficulty's max_score (0) before validating.

        Parses the stored package once and backfills every difficulty
        of the listing that matches by name+keys+note_count. Any
        failure (no blob, unparseable package, difficulty gone)
        stores the generous note_count fallback instead, so the blob
        is never re-loaded on later submissions. Mutates candidate.
        """
        if candidate["max_score"]:
            return candidate["max_score"]
        parsed = None
        row = db.query_one(
            "SELECT file_name, file_blob FROM beatmaps WHERE id = ?",
            (candidate["beatmap_id"],))
        if row and row["file_blob"]:
            try:
                parsed = parse_upload(row["file_name"] or "map.biasbeatset",
                                      bytes(row["file_blob"]))
            except Exception:
                parsed = None
        del row
        matched = None
        if parsed:
            for d in parsed.get("difficulties") or []:
                db.execute(
                    "UPDATE difficulties SET max_score = ?, hold_count = ?"
                    " WHERE beatmap_id = ? AND LOWER(name) = LOWER(?)"
                    " AND keys = ? AND note_count = ? AND max_score = 0",
                    (d.get("max_score", 0), d.get("hold_count", -1),
                     candidate["beatmap_id"], d["name"], d["keys"],
                     d["note_count"]))
                if (normalize_identity(d["name"])
                        == normalize_identity(candidate["diff_name"])
                        and d["keys"] == candidate["keys"]
                        and d["note_count"] == candidate["note_count"]):
                    # Most generous bound if the package somehow
                    # carries duplicate difficulties.
                    if matched is None or (d.get("max_score", 0)
                                           > matched.get("max_score", 0)):
                        matched = d
        if matched and matched.get("max_score"):
            candidate["max_score"] = matched["max_score"]
            candidate["hold_count"] = matched.get("hold_count", -1)
        else:
            candidate["max_score"] = fallback_max_score(candidate["note_count"])
            db.execute(
                "UPDATE difficulties SET max_score = ? WHERE id = ?"
                " AND max_score = 0",
                (candidate["max_score"], candidate["diff_id"]))
        return candidate["max_score"]

    def bearer_user():
        """(user, token_hash) from an Authorization: Bearer header."""
        header = request.headers.get("Authorization") or ""
        scheme, _, token = header.partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            return None, None
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        user = db.query_one(
            "SELECT u.* FROM api_tokens t JOIN users u ON u.id = t.user_id"
            " WHERE t.token_hash = ?", (token_hash,))
        return user, token_hash

    def find_bulk_match(owner_id, parsed, mapper_name, digest):
        """Classify a bulk-uploaded package against existing listings.

        Returns (kind, row): "exact" for an identical file hash
        (any owner — re-running a batch is a no-op), "own" for the
        uploader's own listing with the same normalized
        title+artist+mapper but a different hash (updated in place),
        "other" for someone else's listing with that identity
        (skipped, never updated — admins included), or (None, None)
        for a genuinely new map. Identity columns only, never blobs.
        """
        exact = db.query(
            "SELECT id, owner_id, hidden, title FROM beatmaps"
            " WHERE file_hash = ? ORDER BY id ASC", (digest,))
        if exact:
            # Prefer the uploader's own row for the result link.
            own_exact = [r for r in exact if r["owner_id"] == owner_id]
            return "exact", (own_exact or exact)[0]
        identity = (normalize_identity(parsed["title"]),
                    normalize_identity(parsed["artist"]),
                    normalize_identity(mapper_name))
        # Normalized matching (collapsed whitespace, casefold) can't
        # be expressed portably in SQLite+Postgres SQL, so scan the
        # blob-free identity columns; the catalog is small and each
        # row here is a few short strings.
        rows = db.query(
            "SELECT id, owner_id, hidden, title, artist, mapper_name,"
            " genre, tags FROM beatmaps ORDER BY id ASC")
        other = None
        for row in rows:
            if (normalize_identity(row["title"]),
                    normalize_identity(row["artist"]),
                    normalize_identity(row["mapper_name"])) != identity:
                continue
            if row["owner_id"] == owner_id:
                return "own", row
            other = other or row
        return ("other", other) if other else (None, None)

    def update_listing_in_place(existing, owner_id, mapper_name, parsed,
                                file_name, data, digest, category,
                                shared_tags):
        """Refresh the uploader's own listing from a re-uploaded package.

        Replaces the package blob (new background/audio included),
        hash, difficulties, BPM/length and preview-audio metadata,
        plus genre/tags/category where the package/upload provides
        them. Preserves the listing id, owner, description, hidden
        state, download count, favourites, reports and created date
        (none of those columns are touched); bumps updated_at.
        """
        audio = parsed.get("audio")
        clip = build_preview_clip(data, audio, parsed["length_sec"])
        cover_blob, cover_mime, cover_size, cover_hash = cover_columns(db, data)
        genre = parsed["genre"][:60] or existing["genre"]
        tags = merge_tags(parsed["tags"], shared_tags) or existing["tags"]
        content_type = CONTENT_TYPES.get(parsed["ext"],
                                         "application/octet-stream")
        # On R2 failure r2_key is None and the new blob is stored, so
        # downloads never point at the previous package's object.
        r2_key, blob_data = store_package_r2(data, digest, content_type)
        db.execute(
            "UPDATE beatmaps SET mapper_name = ?, title = ?, artist = ?,"
            " genre = ?, category = ?, tags = ?, bpm = ?, length_sec = ?,"
            " file_name = ?, file_blob = ?, file_size = ?, file_hash = ?,"
            " file_r2_key = ?, content_type = ?, has_audio = ?, audio_name = ?,"
            " audio_mime = ?, audio_size = ?, audio_checked = 1,"
            " preview_blob = ?, preview_size = ?, preview_checked = 1,"
            " cover_blob = ?, cover_mime = ?, cover_size = ?,"
            " cover_hash = ?, cover_checked = 1,"
            " updated_at = ? WHERE id = ? AND owner_id = ?",
            (mapper_name, parsed["title"][:200] or "Untitled",
             parsed["artist"][:200], genre, category, tags,
             parsed["bpm"], parsed["length_sec"], file_name,
             db.blob(blob_data), len(data), digest, r2_key, content_type,
             1 if audio else 0,
             audio["name"] if audio else None,
             audio["mime"] if audio else None,
             audio["size"] if audio else 0,
             db.blob(clip) if clip else None,
             len(clip) if clip else 0,
             cover_blob, cover_mime, cover_size, cover_hash,
             now_iso(), existing["id"], owner_id))
        db.execute("DELETE FROM difficulties WHERE beatmap_id = ?",
                   (existing["id"],))
        insert_difficulties(existing["id"], parsed["difficulties"])
        prune_scores(existing["id"], parsed["difficulties"])
        return existing["id"]

    # ---------- catalog ----------
    @app.route("/")
    def index():
        q = (request.args.get("q") or "").strip()
        mode = request.args.get("mode") or ""
        category = request.args.get("category") or ""
        difficulty = request.args.get("difficulty") or ""
        sort = request.args.get("sort") or "featured"
        try:
            page = max(1, int(request.args.get("page", 1)))
        except ValueError:
            page = 1

        where = ["b.hidden = 0"]
        params = []
        if q:
            like = f"%{q.lower()}%"
            where.append("(LOWER(b.title) LIKE ? OR LOWER(b.artist) LIKE ?"
                         " OR LOWER(b.mapper_name) LIKE ? OR LOWER(b.tags) LIKE ?)")
            params += [like] * 4
        if category in CATEGORIES:
            where.append("b.category = ?")
            params.append(category)
        if mode in ("4", "7"):
            where.append("EXISTS (SELECT 1 FROM difficulties d WHERE d.beatmap_id = b.id"
                         " AND d.keys = ?)")
            params.append(int(mode))
        if difficulty in DIFFICULTY_FILTERS:
            where.append("EXISTS (SELECT 1 FROM difficulties d WHERE d.beatmap_id = b.id"
                         " AND LOWER(d.name) LIKE ?)")
            params.append(f"%{difficulty.lower()}%")
        order = {
            "featured": "CASE b.category WHEN 'K-Pop' THEN 0 ELSE 1 END,"
                        " b.downloads DESC, b.id ASC",
            "newest": "b.created_at DESC, b.id DESC",
            "downloads": "b.downloads DESC, b.id DESC",
            "favourites": "fav_count DESC, b.id DESC",
            "difficulty": "(SELECT COALESCE(MAX(star_rating),0) FROM difficulties d"
                          " WHERE d.beatmap_id = b.id) DESC, b.id DESC",
        }.get(sort, "b.created_at DESC, b.id DESC")
        where_sql = " AND ".join(where)
        total = db.query_one(f"SELECT COUNT(*) AS n FROM beatmaps b WHERE {where_sql}",
                             params)["n"]
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, pages)
        rows = db.query(
            f"SELECT {beatmap_columns()},"
            " (SELECT COUNT(*) FROM favourites f WHERE f.beatmap_id = b.id)"
            f" AS fav_count FROM beatmaps b WHERE {where_sql} ORDER BY {order}"
            " LIMIT ? OFFSET ?",
            params + [PAGE_SIZE, (page - 1) * PAGE_SIZE])
        attach_difficulties(rows)
        stats = db.query_one(
            "SELECT COUNT(*) AS maps, COALESCE(SUM(downloads),0) AS downloads"
            " FROM beatmaps WHERE hidden = 0")
        # Daily Spotlight: deterministic per calendar day; the game
        # client fetches the same pick from /api/daily-spotlight.
        spotlight = None
        if stats["maps"] and not (q or mode or category or difficulty) and page == 1:
            spotlight = daily_spotlight_row()
        return render_template("index.html", beatmaps=rows, q=q, mode=mode,
                               category=category, difficulty=difficulty, sort=sort,
                               page=page, pages=pages, total=total, stats=stats,
                               spotlight=spotlight,
                               difficulty_filters=DIFFICULTY_FILTERS)

    @app.route("/beatmaps/<int:bid>")
    def beatmap_detail(bid):
        bm = visible_or_404(beatmap_row(bid))
        attach_difficulties([bm])
        # Leaderboard per difficulty: one query for the whole listing,
        # grouped by normalized name+keys+note_count. Top 10, plus the
        # viewer's own row (highlighted) even when it ranks below 10.
        score_rows = db.query(
            "SELECT s.*, u.username FROM scores s"
            " JOIN users u ON u.id = s.user_id WHERE s.beatmap_id = ?"
            " ORDER BY s.score DESC, s.accuracy DESC,"
            " s.updated_at ASC, s.id ASC", (bid,))
        boards = defaultdict(list)
        for r in score_rows:
            boards[(normalize_identity(r["difficulty_name"]), r["keys"],
                    r["note_count"])].append(r)
        for d in bm["difficulties"]:
            rows = boards.get((normalize_identity(d["name"]), d["keys"],
                               d["note_count"]), [])
            d["leaderboard_total"] = len(rows)
            entries = []
            for i, r in enumerate(rows):
                entry = score_entry(r, i + 1)
                entry["is_me"] = bool(g.user and r["user_id"] == g.user["id"])
                if i < 10 or entry["is_me"]:
                    entries.append(entry)
            d["leaderboard"] = entries
        is_fav = False
        if g.user:
            is_fav = bool(db.query_one(
                "SELECT 1 AS x FROM favourites WHERE user_id = ? AND beatmap_id = ?",
                (g.user["id"], bid)))
        return render_template("detail.html", bm=bm, is_fav=is_fav)

    def blob_response(data, mimetype, download_name, as_attachment):
        """Serve package/audio bytes in bounded chunks.

        Each chunk is a 256 KB bytes slice of the one object fetched
        from the DB (transient copy per chunk, freed as it is sent);
        send_file(BytesIO(bytes(blob))) held three full copies.
        Chunks MUST be bytes: yielding memoryview slices passed the
        Flask test client but gunicorn raises TypeError ("<memory>
        is not a byte") mid-response, which Render's proxy surfaced
        as a 502 on every download/preview body (HEAD still worked).
        Single-range requests (preview seeking) supported.
        """
        total = len(data)
        start, end, status = 0, total - 1, 200
        range_header = request.headers.get("Range", "")
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if match and total:
            first, last = match.groups()
            if first:
                start = int(first)
                end = int(last) if last else total - 1
            elif last:  # suffix range: last N bytes
                start = max(0, total - int(last))
            if start > end or start >= total:
                resp = Response(status=416)
                resp.headers["Content-Range"] = f"bytes */{total}"
                return resp
            end = min(end, total - 1)
            status = 206
        if not isinstance(data, (bytes, bytearray)):
            data = bytes(data)

        def chunks():
            pos = start
            while pos <= end:
                nxt = min(pos + 256 * 1024, end + 1)
                yield bytes(data[pos:nxt])
                pos = nxt

        resp = Response(chunks(), status=status, mimetype=mimetype)
        resp.headers["Content-Length"] = str(end - start + 1) if total else "0"
        resp.headers["Accept-Ranges"] = "bytes"
        if status == 206:
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        disposition = "attachment" if as_attachment else "inline"
        safe_name = os.path.basename(download_name or "beatmap.biasbeatset")
        resp.headers["Content-Disposition"] = (
            f'{disposition}; filename="{safe_name}"')
        return resp

    @app.route("/beatmaps/<int:bid>/download")
    def beatmap_download(bid):
        # Metadata only first: when R2 serves the file the ~7 MB blob
        # is never loaded, and the hidden/visibility check always
        # runs before any presigned URL is minted.
        bm = visible_or_404(db.query_one(
            "SELECT id, owner_id, hidden, file_name, content_type,"
            " file_r2_key FROM beatmaps WHERE id = ?", (bid,)))
        name = bm["file_name"] or "beatmap.biasbeatset"
        mime = bm["content_type"] or "application/octet-stream"
        client = r2_client() if bm["file_r2_key"] else None
        if client is not None:
            allowed, reason = r2_guard().reserve_download()
            if not allowed:
                app.logger.warning(
                    "R2 guard blocked presigned download (%s); "
                    "serving DB blob", reason)
                r2_guard_log("blocked download")
                client = None
        if client is not None:
            try:
                url = client.presigned_get_url(
                    bm["file_r2_key"], download_name=name,
                    content_type=mime)
            except Exception as exc:
                # Signing is local; failure means bad config. Fall
                # through to the blob rather than erroring.
                app.logger.warning(
                    "R2 presign failed (%s); falling back to DB blob",
                    exc)
                url = None
            if url:
                db.execute(
                    "UPDATE beatmaps SET downloads = downloads + 1"
                    " WHERE id = ?", (bid,))
                resp = redirect(url, code=302)
                # The presigned URL is a bearer credential until it
                # expires (and may be for a hidden map): never let a
                # shared cache store the redirect.
                resp.headers["Cache-Control"] = "private, no-store"
                return resp
        row = db.query_one(
            "SELECT file_blob FROM beatmaps WHERE id = ?", (bid,))
        if not row or not row["file_blob"]:
            abort(404)
        db.execute("UPDATE beatmaps SET downloads = downloads + 1 WHERE id = ?", (bid,))
        data = row["file_blob"]
        del row, bm
        return blob_response(data, mime, name, True)

    @app.route("/beatmaps/<int:bid>/preview")
    def beatmap_preview(bid):
        """Stream the song audio embedded in the uploaded package.

        The full audio entry is served (byte-range slicing an mp3 into
        a clip server-side is unreliable without transcoding); the
        player UI starts ~25% in and stops after 30 seconds, like an
        osu! preview. Only the stored audio entry is reachable.
        """
        # Metadata + pre-cut clip only. Selecting file_blob here dragged
        # the whole ~7 MB package out of Neon on every preview play even
        # when the clip existed and the package was never touched — that
        # egress is what burned the free-tier transfer allowance. The
        # package is fetched only on the no-clip fallback below.
        bm = visible_or_404(db.query_one(
            "SELECT id, owner_id, hidden, has_audio, audio_name, audio_mime,"
            " preview_blob FROM beatmaps WHERE id = ?", (bid,)))
        if not bm["has_audio"] or not bm["audio_name"]:
            abort(404)
        if bm["preview_blob"]:
            # Pre-cut clip: no package fetch/extract, no seeking.
            resp = blob_response(
                bm["preview_blob"], bm["audio_mime"] or "audio/mpeg",
                os.path.basename(bm["audio_name"]), False)
            resp.headers["Cache-Control"] = "private, max-age=3600"
            return resp
        row = db.query_one(
            "SELECT file_blob FROM beatmaps WHERE id = ?", (bid,))
        if not row or not row["file_blob"]:
            abort(404)
        audio = extract_package_audio(row["file_blob"], bm["audio_name"])
        del row
        name, mime = bm["audio_name"], bm["audio_mime"]
        del bm  # release the package blob; only the audio is served
        if audio is None:
            abort(404)
        resp = blob_response(audio, mime or "application/octet-stream",
                             os.path.basename(name), False)
        # Private: a hidden map's preview must not sit in shared caches.
        resp.headers["Cache-Control"] = "private, max-age=3600"
        return resp

    @app.route("/beatmaps/<int:bid>/cover")
    def beatmap_cover(bid):
        """Serve the normalized background image extracted from the
        package. 404 (gradient fallback in the UI) when the package
        has no usable image or the boot backfill has not reached the
        row yet. Same visibility rules as preview/download."""
        # Hash/metadata first so a 304 revalidation never pulls the
        # image blob out of Neon; fetch the blob only on a cache miss.
        bm = visible_or_404(db.query_one(
            "SELECT id, owner_id, hidden, cover_mime, cover_size,"
            " cover_hash FROM beatmaps WHERE id = ?", (bid,)))
        if not bm["cover_size"] and not bm["cover_hash"]:
            abort(404)
        etag = bm["cover_hash"]
        if etag and request.headers.get(
                "If-None-Match", "").strip('"') == etag:
            resp = Response(status=304)
        else:
            row = db.query_one(
                "SELECT cover_blob FROM beatmaps WHERE id = ?", (bid,))
            if not row or not row["cover_blob"]:
                abort(404)
            if not etag:
                etag = hashlib.sha256(
                    bytes(row["cover_blob"])).hexdigest()
            resp = blob_response(row["cover_blob"],
                                 bm["cover_mime"] or "image/jpeg",
                                 "cover.jpg", False)
        resp.headers["ETag"] = f'"{etag}"'
        # Private: a hidden map's cover must not sit in shared caches.
        # The ?v=<hash> in template URLs makes long caching safe —
        # a replaced cover gets a new URL.
        resp.headers["Cache-Control"] = "private, max-age=86400, immutable"
        return resp

    # ---------- auth ----------
    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            check_csrf()
            if not limiter.allow(f"auth:{request.remote_addr}", 20, 600):
                flash("Too many attempts. Try again in a few minutes.", "error")
                return render_template("register.html"), 429
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            if not USERNAME_RE.match(username):
                flash("Username must be 3–24 characters: letters, numbers, underscores.", "error")
            elif len(password) < 8:
                flash("Password must be at least 8 characters.", "error")
            elif db.query_one("SELECT id FROM users WHERE username_lower = ?",
                              (username.lower(),)):
                flash("That username is taken.", "error")
            else:
                uid = db.insert(
                    "INSERT INTO users (username, username_lower, password_hash, is_admin,"
                    " created_at) VALUES (?, ?, ?, 0, ?)",
                    (username, username.lower(), generate_password_hash(password), now_iso()))
                user = db.query_one("SELECT * FROM users WHERE id = ?", (uid,))
                maybe_promote_admin(user)
                session.clear()
                session["user_id"] = uid
                session["csrf"] = secrets.token_hex(16)
                flash(f"Welcome to Bias Beat, {username}!", "ok")
                return redirect(url_for("index"))
        return render_template("register.html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            check_csrf()
            if not limiter.allow(f"auth:{request.remote_addr}", 20, 600):
                flash("Too many attempts. Try again in a few minutes.", "error")
                return render_template("login.html"), 429
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            user = db.query_one("SELECT * FROM users WHERE username_lower = ?",
                                (username.lower(),))
            if user and check_password_hash(user["password_hash"], password):
                maybe_promote_admin(user)
                session.clear()
                session["user_id"] = user["id"]
                session["csrf"] = secrets.token_hex(16)
                nxt = request.args.get("next") or ""
                if nxt.startswith("/") and not nxt.startswith("//"):
                    return redirect(nxt)
                return redirect(url_for("index"))
            flash("Wrong username or password.", "error")
        return render_template("login.html")

    @app.route("/logout", methods=["POST"])
    def logout():
        check_csrf()
        session.clear()
        flash("Logged out.", "ok")
        return redirect(url_for("index"))

    # ---------- upload ----------
    @app.route("/upload", methods=["GET", "POST"])
    @login_required
    def upload():
        if request.method == "POST":
            check_csrf()
            if not upload_rate_ok():
                flash("Upload limit reached for now. Try again later.", "error")
                return render_template("upload.html"), 429
            file = request.files.get("file")
            if not file or not file.filename:
                flash("Choose a beatmap file to upload.", "error")
                return render_template("upload.html")
            # Single upload stays 25 MB even though bulk requests may
            # be larger; check before reading the body into memory.
            file.stream.seek(0, io.SEEK_END)
            size = file.stream.tell()
            file.stream.seek(0)
            if size > MAX_UPLOAD_BYTES:
                flash("That file is too large for single upload (25 MB max). "
                      "Use bulk upload above for a .zip bundle of beatmaps.", "error")
                return render_template("upload.html")
            data = file.read()
            try:
                parsed = parse_upload(file.filename, data)
            except UploadError as exc:
                flash(str(exc), "error")
                return render_template("upload.html")
            error = validate_package(
                parsed, data, hashlib.sha256(data).hexdigest())
            if error:
                flash(error, "error")
                return render_template("upload.html")
            token = secrets.token_urlsafe(24)
            db.execute("DELETE FROM pending_uploads WHERE user_id = ?", (g.user["id"],))
            db.insert("INSERT INTO pending_uploads (token, user_id, file_name, file_blob,"
                      " parsed_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (token, g.user["id"], os.path.basename(file.filename),
                       db.blob(data), json.dumps(parsed), now_iso()))
            return redirect(url_for("upload_confirm", token=token))
        return render_template("upload.html")

    @app.route("/upload/confirm/<token>", methods=["GET", "POST"])
    @login_required
    def upload_confirm(token):
        pending = db.query_one(
            "SELECT * FROM pending_uploads WHERE token = ? AND user_id = ?",
            (token, g.user["id"]))
        if not pending:
            abort(404)
        parsed = json.loads(pending["parsed_json"])
        for d in parsed["difficulties"]:
            d["key_count"] = d["keys"]
        if request.method == "POST":
            check_csrf()
            if not request.form.get("rights"):
                flash("Please confirm you have the rights to share this content.", "error")
                return render_template("confirm.html", parsed=parsed, token=token,
                                       file_name=pending["file_name"])
            title = (request.form.get("title") or parsed["title"]).strip()[:200] or "Untitled"
            artist = (request.form.get("artist") or parsed["artist"]).strip()[:200]
            genre = (request.form.get("genre") or parsed["genre"]).strip()[:60]
            tags = (request.form.get("tags") or parsed["tags"]).strip()[:300]
            description = (request.form.get("description") or "").strip()[:2000]
            category = request.form.get("category") or "Community"
            if category not in CATEGORIES:
                category = "Community"
            allowed, reason = upload_guard().reserve(
                g.user, len(pending["file_blob"]),
                digest=hashlib.sha256(
                    bytes(pending["file_blob"])).hexdigest())
            if not allowed:
                flash(reason, "error")
                return render_template("confirm.html", parsed=parsed,
                                       token=token,
                                       file_name=pending["file_name"]), 429
            bid = publish_beatmap(
                g.user["id"], g.user["username"], parsed, pending["file_name"],
                pending["file_blob"], title, artist, genre, category,
                tags, description)
            db.execute("DELETE FROM pending_uploads WHERE id = ?", (pending["id"],))
            flash("Beatmap published!", "ok")
            return redirect(url_for("beatmap_detail", bid=bid))
        return render_template("confirm.html", parsed=parsed, token=token,
                               file_name=pending["file_name"])

    @app.route("/upload/bulk", methods=["POST"])
    @login_required
    def upload_bulk():
        """Publish many beatmaps in one go from their parsed metadata.

        Each file is validated/published independently — one bad file
        never fails the batch. Re-running a batch is safe: an identical
        file (same hash) is skipped, a changed package matching the
        uploader's own listing (title+artist+mapper) updates that
        listing in place, and a package matching someone else's
        listing is skipped. A .zip bundle expands to the beatmap
        packages inside it. The
        upload page's JS sends files one request at a time (progress +
        no giant request body); a plain multi-file form post works too
        and gets an HTML results page instead of JSON.
        """
        check_csrf()
        wants_json = "application/json" in (request.headers.get("Accept") or "")

        def fail(message, status=400):
            if wants_json:
                return jsonify({"error": message, "results": []}), status
            flash(message, "error")
            return render_template("upload.html"), status

        if not request.form.get("rights"):
            return fail("Please confirm you have the rights to share this content.")
        files = [f for f in request.files.getlist("files") if f and f.filename]
        if not files:
            return fail("Choose at least one beatmap file to upload.")
        category = request.form.get("category") or "K-Pop"
        if category not in CATEGORIES:
            category = "K-Pop"
        shared_tags = (request.form.get("tags") or "").strip()[:300]

        # Expand inputs into individual beatmaps. A .zip bundle (e.g.
        # a folder of .biasbeatset packages zipped up) contributes one
        # item per beatmap package inside it; other entries are
        # ignored. Bundle-level problems become one error result and
        # never block the rest of the batch.
        def unsafe_entry(name):
            parts = name.replace("\\", "/").split("/")
            return name.startswith(("/", "\\")) or ".." in parts or ":" in parts[0]

        plan, results, open_zips = [], [], []
        for file in files:
            name = os.path.basename(file.filename)
            if os.path.splitext(name)[1].lower() != ".zip":
                file.stream.seek(0, io.SEEK_END)
                size = file.stream.tell()
                file.stream.seek(0)
                plan.append({"name": name, "file": file, "zip": None,
                             "entry": None, "size": size})
                continue
            bundle_error = None
            try:
                zf = zipfile.ZipFile(file.stream)
                infos = zf.infolist()
                if len(infos) > MAX_BUNDLE_ENTRIES:
                    bundle_error = (f"That bundle has too many files in it "
                                    f"({len(infos)}; {MAX_BUNDLE_ENTRIES} max).")
                elif any(unsafe_entry(i.filename) for i in infos):
                    bundle_error = "That bundle contains an unsafe file path."
                elif sum(i.file_size for i in infos) > MAX_BULK_BYTES:
                    bundle_error = (f"That bundle expands to more than "
                                    f"{MAX_BULK_BYTES // (1024 * 1024)} MB.")
                else:
                    entries = [i for i in infos if not i.filename.endswith("/")
                               and os.path.splitext(i.filename)[1].lower()
                               in ALLOWED_EXTS]
                    if not entries:
                        bundle_error = ("No beatmap packages found inside "
                                        "that .zip bundle.")
                    else:
                        open_zips.append(zf)
                        for info in entries:
                            plan.append({"name": os.path.basename(info.filename),
                                         "file": None, "zip": zf,
                                         "entry": info.filename,
                                         "size": info.file_size})
            except zipfile.BadZipFile:
                bundle_error = "That .zip bundle is not a valid zip file."
            if bundle_error:
                results.append({"file_name": name, "status": "error",
                                "message": bundle_error, "title": "",
                                "artist": "", "beatmap_id": None, "url": None})

        try:
            if len(plan) > MAX_BULK_FILES:
                return fail(f"Too many beatmaps in one batch ({len(plan)}). "
                            f"Upload at most {MAX_BULK_FILES} at a time.")
            if sum(item["size"] for item in plan) > MAX_BULK_BYTES:
                return fail(f"Batch exceeds the {MAX_BULK_BYTES // (1024 * 1024)}"
                            " MB total limit — split it into smaller batches.")
            _limits = upload_guard().limits_for(g.user)
            if plan and not _limits["admin_exempt"] and not limiter.allow(
                    f"upload:{g.user['id']}", _limits["hourly_count"],
                    3600, cost=len(plan)):
                return fail("Upload limit reached for now. Try again later.", 429)

            for item in plan:
                name = item["name"]
                result = {"file_name": name, "status": "error", "message": "",
                          "title": "", "artist": "", "beatmap_id": None,
                          "url": None}
                data = parsed = None
                try:
                    # One package in memory at a time; the bundle zip
                    # itself stays spooled on disk (see
                    # MAX_FORM_MEMORY_SIZE) and entries are read
                    # individually, never all extracted at once.
                    data = (item["zip"].read(item["entry"]) if item["zip"]
                            else item["file"].read())
                    digest = hashlib.sha256(data).hexdigest()
                    parsed = parse_upload(name, data)
                    # Preserve the package's own mapper credit (e.g.
                    # human maps shared by someone else); fall back
                    # to the uploader.
                    mapper = parsed["mapper"] or g.user["username"]
                    result["title"] = parsed["title"]
                    result["artist"] = parsed["artist"]
                    max_dur = upload_guard().config.max_duration_sec
                    if int(parsed.get("length_sec") or 0) > max_dur:
                        raise UploadError(
                            f"Song too long ({parsed['length_sec']}s; "
                            f"{max_dur}s max).")
                    kind, existing = find_bulk_match(
                        g.user["id"], parsed, mapper, digest)
                    if kind == "own" or kind is None:
                        allowed, reason = upload_guard().reserve(
                            g.user, len(data), digest=digest,
                            replacing_id=(existing["id"]
                                          if kind == "own" else None))
                        if not allowed:
                            raise UploadError(reason)
                    if kind in ("exact", "other"):
                        # Identical file, or someone else's listing:
                        # never touch it (admins included). Link only
                        # when the uploader may actually view it — a
                        # hidden listing of someone else's stays
                        # unlinked for non-admins.
                        viewable = (not existing["hidden"]
                                    or existing["owner_id"] == g.user["id"]
                                    or g.user["is_admin"])
                        result.update(
                            status="skipped", beatmap_id=existing["id"],
                            url=(url_for("beatmap_detail", bid=existing["id"])
                                 if viewable else None),
                            message="Already in the library — skipped.")
                    elif kind == "own":
                        bid = update_listing_in_place(
                            existing, g.user["id"], mapper, parsed, name,
                            data, digest, category, shared_tags)
                        result.update(
                            status="updated", beatmap_id=bid,
                            url=url_for("beatmap_detail", bid=bid),
                            message="Updated existing listing.")
                    else:
                        bid = publish_beatmap(
                            g.user["id"], mapper, parsed, name, data,
                            parsed["title"][:200] or "Untitled",
                            parsed["artist"][:200],
                            parsed["genre"][:60] or "K-Pop",
                            category, merge_tags(parsed["tags"], shared_tags),
                            digest=digest)
                        result.update(
                            status="published", beatmap_id=bid,
                            url=url_for("beatmap_detail", bid=bid),
                            message="Published.")
                except UploadError as exc:
                    result["message"] = str(exc)
                except Exception:  # one bad file must not fail the batch
                    app.logger.exception("Bulk upload failed for %s", name)
                    result["message"] = "Could not process that file."
                finally:
                    # Release this package before reading the next so
                    # peak memory is one package, not the bundle.
                    del data, parsed
                results.append(result)
            gc.collect()
        finally:
            for zf in open_zips:
                zf.close()

        summary = {status: sum(1 for r in results if r["status"] == status)
                   for status in ("published", "updated", "skipped", "error")}
        if wants_json:
            return jsonify({"results": results, "summary": summary})
        return render_template("bulk_results.html", results=results, summary=summary)

    @app.route("/beatmaps/<int:bid>/replace", methods=["GET", "POST"])
    @login_required
    def replace_package(bid):
        """Swap the package file behind an existing listing (owner/admin).

        Keeps the listing id, download/favourite counts and favourites;
        file, BPM/length, difficulties and preview-audio metadata are
        re-parsed from the new package. This is how a charts-only
        listing gains its song: replace it with the audio package.
        """
        bm = visible_or_404(beatmap_row(bid))
        if not (g.user["is_admin"] or g.user["id"] == bm["owner_id"]):
            abort(403)
        if request.method == "POST":
            check_csrf()
            if not upload_rate_ok():
                flash("Upload limit reached for now. Try again later.", "error")
                return render_template("replace.html", bm=bm), 429
            if not request.form.get("rights"):
                flash("Please confirm you have the rights to share this content.", "error")
                return render_template("replace.html", bm=bm)
            file = request.files.get("file")
            if not file or not file.filename:
                flash("Choose a beatmap file to upload.", "error")
                return render_template("replace.html", bm=bm)
            data = file.read()
            try:
                parsed = parse_upload(file.filename, data)
            except UploadError as exc:
                flash(str(exc), "error")
                return render_template("replace.html", bm=bm)
            digest = hashlib.sha256(data).hexdigest()
            error = validate_package(parsed, data, digest,
                                     replacing_id=bid)
            if error:
                flash(error, "error")
                return render_template("replace.html", bm=bm)
            allowed, reason = upload_guard().reserve(
                g.user, len(data), digest=digest, replacing_id=bid)
            if not allowed:
                flash(reason, "error")
                return render_template("replace.html", bm=bm), 429
            audio = parsed.get("audio")
            clip = build_preview_clip(data, audio, parsed["length_sec"])
            cover_blob, cover_mime, cover_size, cover_hash = \
                cover_columns(db, data)
            content_type = CONTENT_TYPES.get(
                parsed["ext"], "application/octet-stream")
            # As in bulk update: R2 failure clears the key and stores
            # the new blob, never leaving the old object referenced.
            r2_key, blob_data = store_package_r2(data, digest,
                                                 content_type)
            db.execute(
                "UPDATE beatmaps SET file_name = ?, file_blob = ?, file_size = ?,"
                " file_hash = ?, file_r2_key = ?, content_type = ?, bpm = ?, length_sec = ?, has_audio = ?,"
                " audio_name = ?, audio_mime = ?, audio_size = ?, audio_checked = 1,"
                " preview_blob = ?, preview_size = ?, preview_checked = 1,"
                " cover_blob = ?, cover_mime = ?, cover_size = ?,"
                " cover_hash = ?, cover_checked = 1,"
                " updated_at = ? WHERE id = ?",
                (os.path.basename(file.filename), db.blob(blob_data),
                 len(data), digest, r2_key, content_type,
                 parsed["bpm"], parsed["length_sec"],
                 1 if audio else 0,
                 audio["name"] if audio else None,
                 audio["mime"] if audio else None,
                 audio["size"] if audio else 0,
                 db.blob(clip) if clip else None,
                 len(clip) if clip else 0,
                 cover_blob, cover_mime, cover_size, cover_hash,
                 now_iso(), bid))
            db.execute("DELETE FROM difficulties WHERE beatmap_id = ?", (bid,))
            insert_difficulties(bid, parsed["difficulties"])
            prune_scores(bid, parsed["difficulties"])
            flash("Package replaced — downloads now include the new file"
                  + (" with its song preview." if audio else "."), "ok")
            return redirect(url_for("beatmap_detail", bid=bid))
        return render_template("replace.html", bm=bm)

    # ---------- favourites / reports ----------
    @app.route("/beatmaps/<int:bid>/favourite", methods=["POST"])
    @login_required
    def favourite(bid):
        check_csrf()
        visible_or_404(beatmap_row(bid))
        existing = db.query_one(
            "SELECT 1 AS x FROM favourites WHERE user_id = ? AND beatmap_id = ?",
            (g.user["id"], bid))
        if existing:
            db.execute("DELETE FROM favourites WHERE user_id = ? AND beatmap_id = ?",
                       (g.user["id"], bid))
        else:
            db.execute("INSERT INTO favourites (user_id, beatmap_id, created_at)"
                       " VALUES (?, ?, ?)", (g.user["id"], bid, now_iso()))
        return redirect(url_for("beatmap_detail", bid=bid))

    @app.route("/beatmaps/<int:bid>/report", methods=["POST"])
    @login_required
    def report(bid):
        check_csrf()
        visible_or_404(beatmap_row(bid))
        reason = (request.form.get("reason") or "").strip()[:1000]
        if not reason:
            flash("Tell us what's wrong with this beatmap.", "error")
        else:
            db.insert("INSERT INTO reports (beatmap_id, reporter_id, reason, status, created_at)"
                      " VALUES (?, ?, ?, 'open', ?)", (bid, g.user["id"], reason, now_iso()))
            flash("Report sent. Thanks — a moderator will take a look.", "ok")
        return redirect(url_for("beatmap_detail", bid=bid))

    # ---------- profiles / account ----------
    @app.route("/users/<username>")
    def profile(username):
        user = db.query_one("SELECT * FROM users WHERE username_lower = ?",
                            (username.lower(),))
        if not user:
            abort(404)
        maps = db.query(
            f"SELECT {beatmap_columns()},"
            " (SELECT COUNT(*) FROM favourites f WHERE f.beatmap_id = b.id)"
            " AS fav_count FROM beatmaps b WHERE b.owner_id = ? AND b.hidden = 0"
            " ORDER BY b.created_at DESC", (user["id"],))
        attach_difficulties(maps)
        favs = []
        if g.user and g.user["id"] == user["id"]:
            favs = db.query(
                f"SELECT {beatmap_columns()},"
                " (SELECT COUNT(*) FROM favourites f2 WHERE f2.beatmap_id = b.id)"
                " AS fav_count FROM favourites f JOIN beatmaps b ON b.id = f.beatmap_id"
                " WHERE f.user_id = ? AND b.hidden = 0 ORDER BY f.created_at DESC",
                (user["id"],))
            attach_difficulties(favs)
        return render_template("profile.html", profile_user=user, maps=maps, favs=favs)

    @app.route("/account")
    @login_required
    def account():
        maps = db.query(
            f"SELECT {beatmap_columns('')} FROM beatmaps"
            " WHERE owner_id = ? ORDER BY created_at DESC",
                        (g.user["id"],))
        attach_difficulties(maps)
        return render_template("account.html", maps=maps)

    @app.route("/beatmaps/<int:bid>/delete", methods=["POST"])
    @login_required
    def delete_beatmap(bid):
        check_csrf()
        bm = db.query_one("SELECT id, owner_id, hidden FROM beatmaps WHERE id = ?", (bid,))
        if not bm:
            abort(404)
        if not (g.user["is_admin"] or g.user["id"] == bm["owner_id"]):
            abort(403)
        db.execute("DELETE FROM beatmaps WHERE id = ?", (bid,))
        flash("Beatmap deleted.", "ok")
        return redirect(url_for("account") if not g.user["is_admin"] else url_for("admin"))

    # ---------- admin ----------
    @app.route("/admin")
    @admin_required
    def admin():
        reports = db.query(
            "SELECT r.*, b.title AS map_title, u.username AS reporter FROM reports r"
            " JOIN beatmaps b ON b.id = r.beatmap_id"
            " LEFT JOIN users u ON u.id = r.reporter_id"
            " ORDER BY CASE WHEN r.status = 'open' THEN 0 ELSE 1 END, r.created_at DESC")
        maps = db.query(
            f"SELECT {beatmap_columns('')} FROM beatmaps"
            " ORDER BY created_at DESC LIMIT 100")
        recent_scores = db.query(
            "SELECT s.*, u.username, b.title AS map_title,"
            " b.artist AS map_artist FROM scores s"
            " JOIN users u ON u.id = s.user_id"
            " JOIN beatmaps b ON b.id = s.beatmap_id"
            " ORDER BY s.updated_at DESC, s.id DESC LIMIT 20")
        return render_template("admin.html", reports=reports, maps=maps,
                               recent_scores=recent_scores,
                               r2_usage=r2_guard().status(),
                               upload_usage=upload_guard().status(),
                               r2_migration=migration_status(db),
                               r2_enabled=r2_settings().enabled_flag)

    @app.route("/admin/r2-usage.json")
    @admin_required
    def admin_r2_usage():
        """Internal R2 counters vs free-tier guard caps (admin)."""
        status = r2_guard().status()
        status["r2_enabled_flag"] = r2_settings().enabled_flag
        status["r2_configured"] = r2_settings().configured
        status["migration"] = migration_status(db)
        resp = jsonify(status)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp


    @app.route("/admin/r2-migrate", methods=["POST"])
    @admin_required
    def admin_r2_migrate():
        """Migrate a small batch of blob-only packages to R2.

        Runs server-side with the service's own R2_* env vars, so
        existing packages can move without copying credentials to a
        laptop. Batch size is clamped small (each package is several
        MB: PUT + verify HEAD); the admin page loops this endpoint
        until ``remaining`` is 0. Idempotent and blob-preserving —
        see r2_migrate.py. JSON when asked (``format=json`` or an
        Accept: application/json header), else flash + redirect.
        """
        check_csrf()
        wants_json = (request.form.get("format") == "json"
                      or request.accept_mimetypes.best
                      == "application/json")
        settings = r2_settings()
        client = r2_client(settings)
        if client is None:
            msg = ("R2 is not enabled/configured on this service; "
                   "nothing migrated.")
            if wants_json:
                resp = jsonify({"error": msg,
                                "migration": migration_status(db)})
                resp.headers["Cache-Control"] = "private, no-store"
                return resp, 409
            flash(msg, "error")
            return redirect(url_for("admin"))
        try:
            limit = int(request.form.get("limit") or 3)
        except (TypeError, ValueError):
            limit = 3
        limit = max(1, min(limit, 5))
        lines = []
        stats = migrate_batch(db, client, r2_guard(), limit=limit,
                              log=lines.append)
        for line in lines:
            app.logger.info("r2-migrate %s", line)
        r2_guard_log("after admin migration batch")
        if wants_json:
            resp = jsonify(stats)
            resp.headers["Cache-Control"] = "private, no-store"
            return resp
        flash(
            "R2 migration batch: {uploaded} uploaded, {already_ok} "
            "already in R2, {errors} errors, {blocked} blocked; "
            "{remaining} package(s) still blob-only.".format(**stats),
            "error" if stats["errors"] or stats["blocked"] else "ok")
        return redirect(url_for("admin"))

    @app.route("/admin/alerts/<int:aid>/resolve", methods=["POST"])
    @admin_required
    def resolve_alert(aid):
        check_csrf()
        db.execute("UPDATE admin_alerts SET resolved = 1 WHERE id = ?",
                   (aid,))
        return redirect(url_for("admin"))

    @app.route("/admin/beatmaps/<int:bid>/toggle-hidden", methods=["POST"])
    @admin_required
    def toggle_hidden(bid):
        check_csrf()
        bm = db.query_one("SELECT id, owner_id, hidden FROM beatmaps WHERE id = ?", (bid,))
        if not bm:
            abort(404)
        db.execute("UPDATE beatmaps SET hidden = ?, updated_at = ? WHERE id = ?",
                   (0 if bm["hidden"] else 1, now_iso(), bid))
        flash("Beatmap hidden." if not bm["hidden"] else "Beatmap unhidden.", "ok")
        return redirect(request.referrer or url_for("admin"))

    @app.route("/admin/reports/<int:rid>/resolve", methods=["POST"])
    @admin_required
    def resolve_report(rid):
        check_csrf()
        db.execute("UPDATE reports SET status = 'resolved' WHERE id = ?", (rid,))
        flash("Report resolved.", "ok")
        return redirect(url_for("admin"))

    @app.route("/admin/scores/<int:sid>/delete", methods=["POST"])
    @admin_required
    def admin_delete_score(sid):
        check_csrf()
        if not db.query_one("SELECT id FROM scores WHERE id = ?", (sid,)):
            abort(404)
        db.execute("DELETE FROM scores WHERE id = ?", (sid,))
        flash("Score deleted.", "ok")
        referrer = request.referrer or ""
        if referrer.startswith(request.host_url):
            return redirect(referrer)
        return redirect(url_for("admin"))

    # ---------- game API (Bearer tokens + leaderboards) ----------
    @app.route("/api/auth/login", methods=["POST"])
    def api_login():
        if not limiter.allow(f"auth:{request.remote_addr}", 20, 600):
            return jsonify({"error": "Too many attempts. Try again in a few minutes."}), 429
        try:
            data = request.get_json(silent=True)
        except RecursionError:  # absurdly nested JSON body
            data = None
        if not isinstance(data, dict):
            return jsonify({"error": "Expected a JSON login."}), 422
        username = data.get("username")
        password = data.get("password")
        user = None
        if isinstance(username, str) and isinstance(password, str):
            user = db.query_one("SELECT * FROM users WHERE username_lower = ?",
                                (username.strip().lower(),))
        if not user or not check_password_hash(user["password_hash"], password):
            return jsonify({"error": "Wrong username or password."}), 401
        maybe_promote_admin(user)
        token = secrets.token_urlsafe(32)
        db.insert("INSERT INTO api_tokens (user_id, token_hash, created_at)"
                  " VALUES (?, ?, ?)",
                  (user["id"], hashlib.sha256(token.encode()).hexdigest(),
                   now_iso()))
        return jsonify({"token": token, "username": user["username"],
                        "is_admin": bool(user["is_admin"])})

    @app.route("/api/auth/logout", methods=["POST"])
    def api_logout():
        user, token_hash = bearer_user()
        if not user:
            return jsonify({"error": "Not logged in."}), 401
        db.execute("DELETE FROM api_tokens WHERE token_hash = ?", (token_hash,))
        return jsonify({"ok": True})

    @app.route("/api/me")
    def api_me():
        user, _ = bearer_user()
        if not user:
            return jsonify({"error": "Not logged in."}), 401
        return jsonify({"username": user["username"],
                        "is_admin": bool(user["is_admin"])})

    @app.route("/api/daily-spotlight")
    def api_daily_spotlight():
        """Guest-readable Daily Spotlight for the game client: the
        exact pick the homepage hero shows today (server date)."""
        today = date.today()
        row = daily_spotlight_row(today)
        if not row:
            return jsonify({"date": today.isoformat(), "beatmap": None})
        return jsonify({
            "date": today.isoformat(),
            "beatmap": {
                "id": row["id"], "title": row["title"],
                "artist": row["artist"],
                "mapper_name": row["mapper_name"],
                "difficulties": [
                    {"name": d["name"], "keys": d["keys"],
                     "note_count": d["note_count"]}
                    for d in row.get("difficulties", [])],
            }})

    @app.route("/api/leaderboard")
    def api_leaderboard():
        user, _ = bearer_user()  # optional: guests get me = null
        try:
            keys = int(request.args.get("keys"))
            note_count = int(request.args.get("note_count"))
        except (TypeError, ValueError):
            keys = note_count = None
        candidate = None
        if keys is not None and note_count is not None:
            candidate = match_difficulty(
                request.args.get("title") or "",
                request.args.get("artist") or "",
                request.args.get("mapper") or "",
                request.args.get("difficulty") or "",
                keys, note_count)
        if not candidate:
            return jsonify({"matched": False, "entries": [], "total": 0,
                            "me": None})
        return jsonify(leaderboard_payload(candidate, user))

    @app.route("/api/scores", methods=["POST"])
    def api_submit_score():
        user, _ = bearer_user()
        if not user:
            return jsonify({"error": "Not logged in."}), 401
        if not limiter.allow(f"scores:{user['id']}",
                             SCORE_LIMIT_PER_HOUR, 3600):
            return jsonify({"error": "Too many score submissions. "
                                     "Try again later."}), 429
        try:
            data = request.get_json(silent=True)
        except RecursionError:  # absurdly nested JSON body
            data = None
        if not isinstance(data, dict):
            return jsonify({"matched": False,
                            "error": "Expected a JSON score submission."}), 422

        def invalid(message, matched=False):
            return jsonify({"matched": matched, "accepted": False,
                            "improved": False, "error": message}), 422

        def is_int(value):
            return isinstance(value, int) and not isinstance(value, bool)

        title = data.get("title")
        artist = data.get("artist", "")
        mapper = data.get("mapper", "")
        difficulty = data.get("difficulty")
        if not isinstance(title, str) or not title.strip() \
                or not isinstance(artist, str) \
                or not isinstance(mapper, str) \
                or not isinstance(difficulty, str) or not difficulty.strip():
            return invalid("Missing chart identity (title/artist/mapper/difficulty).")
        keys, note_count = data.get("keys"), data.get("note_count")
        score, max_combo = data.get("score"), data.get("max_combo")
        accuracy, grade = data.get("accuracy"), data.get("grade")
        counts = data.get("counts")
        rate = data.get("rate", 1)
        mods = data.get("mods", [])
        if not is_int(keys) or not is_int(note_count) or note_count <= 0 \
                or not is_int(score) or score < 0 \
                or not is_int(max_combo) or max_combo < 0:
            return invalid("keys/note_count/score/max_combo must be integers.")
        if isinstance(accuracy, bool) \
                or not isinstance(accuracy, (int, float)) \
                or not math.isfinite(accuracy) \
                or not 0 <= accuracy <= 100:
            return invalid("accuracy must be a number between 0 and 100.")
        if not isinstance(grade, str) or grade not in ("SS", "S", "A", "B", "C", "D"):
            return invalid("grade must be one of SS/S/A/B/C/D.")
        if not isinstance(counts, dict) \
                or any(name not in JUDGEMENT_WEIGHTS for name in counts) \
                or any(not is_int(counts.get(name, 0))
                       or counts.get(name, 0) < 0
                       for name in JUDGEMENT_WEIGHTS):
            return invalid("counts must map each judgement to a count.")
        counts = {name: counts.get(name, 0) for name in JUDGEMENT_WEIGHTS}
        # Leaderboards are 1.00x only; the game withholds other rates
        # client-side, this is the server-side check.
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) \
                or not math.isfinite(rate) or abs(rate - 1.0) > 1e-9:
            return invalid("Only 1.00x plays submit — rate must be 1.0.")
        if not isinstance(mods, (list, dict)) \
                or len(json.dumps(mods)) > 2000:
            return invalid("mods must be a list or object.")
        mods_error = _mods_error(mods)
        if mods_error:
            return invalid(mods_error)

        candidate = match_difficulty(title, artist, mapper, difficulty,
                                     keys, note_count)
        if not candidate:
            return jsonify({"matched": False, "accepted": False,
                            "improved": False, "best": None, "rank": None,
                            "total": 0, "entries": []}), 404

        # Anti-cheat: recompute everything derivable from counts and
        # bound the rest by the chart's theoretical ceiling.
        if sum(counts.values()) != candidate["note_count"]:
            return invalid("Judgement counts do not add up to the "
                           "chart's note count.", matched=True)
        recomputed_accuracy = 100.0 * sum(
            counts[name] * weight
            for name, weight in JUDGEMENT_WEIGHTS.items()) \
            / candidate["note_count"]
        if abs(accuracy - recomputed_accuracy) > 0.02:
            return invalid("accuracy does not match the judgement counts.",
                           matched=True)
        if recomputed_accuracy >= 98.5 and counts["Miss"] == 0:
            expected_grade = "SS"
        elif recomputed_accuracy >= 95:
            expected_grade = "S"
        elif recomputed_accuracy >= 90:
            expected_grade = "A"
        elif recomputed_accuracy >= 80:
            expected_grade = "B"
        elif recomputed_accuracy >= 70:
            expected_grade = "C"
        else:
            expected_grade = "D"
        if grade != expected_grade:
            return invalid("grade does not match the accuracy/counts.",
                           matched=True)
        # Backfill a legacy difficulty's max_score/hold_count first:
        # the bounds below need the real hold count.
        chart_max_score = ensure_max_score(candidate)
        hold_count = candidate["hold_count"]
        holds = hold_count if hold_count is not None and hold_count >= 0 \
            else candidate["note_count"]  # unknown: assume all holds
        # Combo grows only on scoring judgements and completed holds
        # (a completed hold's head was not a Miss; Bad heads can still
        # complete), and resets on every Bad/Miss and hold break (at
        # most one break per hold). So max_combo is bounded above by
        # scoring hits + completable holds — a full combo therefore
        # requires 0 Bad/Miss — and below by the longest run the
        # breaks can split the scoring hits into.
        scoring_hits = sum(counts[name] for name in SCORING_JUDGEMENTS)
        non_miss = candidate["note_count"] - counts["Miss"]
        if max_combo > scoring_hits + min(holds, non_miss):
            return invalid("max_combo does not match the judgement "
                           "counts.", matched=True)
        breaks = counts["Bad"] + counts["Miss"] + holds
        if scoring_hits and max_combo < -(-scoring_hits // (breaks + 1)):
            return invalid("max_combo does not match the judgement "
                           "counts.", matched=True)
        score_floor, score_ceiling = _counts_score_range(
            counts, max_combo, candidate["note_count"], hold_count,
            chart_max_score)
        if not score_floor <= score <= score_ceiling:
            return invalid("score does not match the judgement counts.",
                           matched=True)
        if score > chart_max_score:
            return invalid("score is higher than this chart allows.",
                           matched=True)

        # Best-only upsert per user+beatmap+difficulty+keys.
        existing = db.query_one(
            "SELECT * FROM scores WHERE user_id = ? AND beatmap_id = ?"
            " AND LOWER(difficulty_name) = LOWER(?) AND keys = ?",
            (user["id"], candidate["beatmap_id"],
             candidate["diff_name"], keys))
        improved = False
        if existing is None:
            db.insert(
                "INSERT INTO scores (user_id, beatmap_id, difficulty_name,"
                " keys, note_count, score, accuracy, max_combo, grade,"
                " counts_json, rate, mods_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (user["id"], candidate["beatmap_id"],
                 candidate["diff_name"], keys, note_count, score,
                 float(accuracy), max_combo, grade, json.dumps(counts),
                 float(rate), json.dumps(mods), now_iso(), now_iso()))
            improved = True
        elif score > existing["score"]:
            db.execute(
                "UPDATE scores SET difficulty_name = ?, note_count = ?,"
                " score = ?, accuracy = ?, max_combo = ?, grade = ?,"
                " counts_json = ?, rate = ?, mods_json = ?,"
                " updated_at = ? WHERE id = ?",
                (candidate["diff_name"], note_count, score,
                 float(accuracy), max_combo, grade, json.dumps(counts),
                 float(rate), json.dumps(mods), now_iso(), existing["id"]))
            improved = True
        payload = leaderboard_payload(candidate, user)
        return jsonify({"matched": True, "accepted": True,
                        "improved": improved, "best": payload["me"],
                        "rank": payload["me"]["rank"] if payload["me"] else None,
                        "total": payload["total"],
                        "entries": payload["entries"],
                        "beatmap": payload["beatmap"],
                        "difficulty": payload["difficulty"]})

    @app.route("/api/admin/scores/<int:sid>", methods=["DELETE"])
    def api_admin_delete_score(sid):
        user, _ = bearer_user()
        if user is None:
            user = g.user  # web session admin also allowed
        if not user:
            return jsonify({"error": "Not logged in."}), 401
        if not user["is_admin"]:
            return jsonify({"error": "Admins only."}), 403
        if not db.query_one("SELECT id FROM scores WHERE id = ?", (sid,)):
            return jsonify({"ok": False, "error": "No such score."}), 404
        db.execute("DELETE FROM scores WHERE id = ?", (sid,))
        return jsonify({"ok": True})

    # ---------- misc ----------
    @app.route("/terms")
    def terms():
        return render_template("terms.html")

    @app.route("/download-game")
    def download_game():
        """Redirect to the newest Bias Beat installer on GitHub."""
        return redirect(latest_game_download_url(), code=302)

    @app.route("/healthz")
    def healthz():
        db.query_one("SELECT COUNT(*) AS n FROM beatmaps")
        return {"status": "ok"}

    @app.errorhandler(404)
    def not_found(_):
        return render_template("404.html"), 404

    @app.errorhandler(413)
    def too_large(_):
        message = (f"Upload too large (25 MB per file, "
                   f"{MAX_BULK_BYTES // (1024 * 1024)} MB per batch).")
        if "application/json" in (request.headers.get("Accept") or ""):
            return jsonify({"error": message, "results": []}), 413
        flash(message, "error")
        return redirect(url_for("upload"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
