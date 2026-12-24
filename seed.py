"""Idempotent seed catalog: the 6 K-pop starter sets (real charts from
seed_data/charts, packaged as .biasbeatset).

The library previously also seeded the game's built-in tutorials and
original stages as "in game" listings. Those were removed at the owner's
request; cleanup_ingame_listings() deletes any such legacy rows on boot.
"""
import glob
import os
from datetime import datetime, timezone

from parsing import build_biasbeatset, parse_biasbeat

RELEASE_URL = "https://github.com/Cliftan/bias-beat/releases/tag/v1.1.0"
CHARTS_DIR = os.path.join(os.path.dirname(__file__), "seed_data", "charts")

# Seed keys of the removed in-game listings (3 tutorials + 5 originals).
# Only rows carrying one of these exact seed keys are deleted, so user
# uploads (seed_key NULL) and the starter sets (seed_key 'starter-*')
# are never touched.
REMOVED_INGAME_SEED_KEYS = (
    "tutorial-1", "tutorial-2", "tutorial-3",
    "neon-comeback", "encore-stage", "bubble-heart",
    "mirrorball-seoul", "lightstick-ocean",
)


def cleanup_ingame_listings(db):
    """Delete legacy seeded in-game listings. Idempotent; safe every boot."""
    marks = ", ".join("?" for _ in REMOVED_INGAME_SEED_KEYS)
    rows = db.query(
        f"SELECT id FROM beatmaps WHERE seed_key IN ({marks})",
        REMOVED_INGAME_SEED_KEYS)
    if not rows:
        return 0
    ids = [r["id"] for r in rows]
    id_marks = ", ".join("?" for _ in ids)
    # Delete children explicitly rather than relying on FK cascade
    # (SQLite only cascades when foreign_keys pragma is on).
    for table in ("difficulties", "favourites", "reports"):
        db.execute(f"DELETE FROM {table} WHERE beatmap_id IN ({id_marks})", ids)
    db.execute(f"DELETE FROM beatmaps WHERE id IN ({id_marks})", ids)
    return len(ids)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _insert(db, **kw):
    cols = ["owner_id", "mapper_name", "title", "artist", "genre", "category", "tags",
            "description", "bpm", "length_sec", "file_name", "file_blob", "file_size",
            "content_type", "has_audio", "audio_name", "audio_mime", "audio_size",
            "audio_checked", "external_url", "seed_key", "hidden", "downloads",
            "created_at", "updated_at"]
    # Seeded starter sets are charts-only packages: no preview audio.
    defaults = {"owner_id": None, "mapper_name": "Cliftan", "genre": "", "category": "Community",
                "tags": "", "description": "", "bpm": 0, "length_sec": 0, "file_name": None,
                "file_blob": None, "file_size": 0, "content_type": "application/octet-stream",
                "has_audio": 0, "audio_name": None, "audio_mime": None, "audio_size": 0,
                "audio_checked": 1,
                "external_url": None, "hidden": 0, "downloads": 0}
    values = {**defaults, **kw, "created_at": _now(), "updated_at": _now()}
    if values["file_blob"] is not None:
        values["file_size"] = len(values["file_blob"])
        values["file_blob"] = db.blob(values["file_blob"])
    placeholders = ", ".join("?" for _ in cols)
    return db.insert(f"INSERT INTO beatmaps ({', '.join(cols)}) VALUES ({placeholders})",
                     [values[c] for c in cols])


def _add_difficulties(db, beatmap_id, difficulties):
    for d in difficulties:
        db.execute("INSERT INTO difficulties (beatmap_id, name, keys, star_rating, note_count)"
                   " VALUES (?, ?, ?, ?, ?)",
                   (beatmap_id, d["name"], d["keys"], d["star_rating"], d["note_count"]))


def seed_catalog(db):
    """Remove legacy in-game listings, then insert any missing seed
    listings. Safe to run on every boot."""
    cleanup_ingame_listings(db)
    existing = {r["seed_key"] for r in db.query(
        "SELECT seed_key FROM beatmaps WHERE seed_key IS NOT NULL")}

    # --- 6 K-pop starter sets from the real chart files ---
    groups = {}
    for path in sorted(glob.glob(os.path.join(CHARTS_DIR, "*.biasbeat"))):
        with open(path, "rb") as fh:
            raw = fh.read()
        meta = parse_biasbeat(raw.decode("utf-8"))
        key = (meta["artist"], meta["title"])
        groups.setdefault(key, []).append((os.path.basename(path), raw, meta))
    for (artist, title), charts in sorted(groups.items()):
        seed_key = "starter-" + "-".join(
            "".join(c if c.isalnum() else "-" for c in f"{artist}-{title}".lower()).split("-"))
        seed_key = "-".join(p for p in seed_key.split("-") if p)
        if seed_key in existing:
            continue
        charts.sort(key=lambda c: c[2]["difficulty"]["star_rating"])
        package = build_biasbeatset([(n, raw) for n, raw, _ in charts], title, artist)
        file_name = f"{artist} - {title}.biasbeatset"
        first = charts[0][2]
        bid = _insert(
            db, title=title, artist=artist, genre=first["genre"] or "K-Pop",
            category="K-Pop", tags=first["tags"],
            description=f"Official Bias Beat starter chart set for {artist} – {title}, "
                        f"with {len(charts)} difficulties. Download, double-click, and it "
                        f"imports straight into the game.",
            bpm=first["bpm"], length_sec=first["length_sec"],
            file_name=file_name, file_blob=package, content_type="application/zip",
            seed_key=seed_key)
        _add_difficulties(db, bid, [c[2]["difficulty"] for c in charts])
