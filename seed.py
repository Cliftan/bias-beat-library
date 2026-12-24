"""Idempotent seed catalog: 6 K-pop starter sets (real charts from
seed_data/charts, packaged as .biasbeatset) + 3 tutorials + 5 originals
as in-game listings linking to the game release.
"""
import glob
import json
import os
from datetime import datetime, timezone

from parsing import build_biasbeatset, parse_biasbeat

RELEASE_URL = "https://github.com/Cliftan/bias-beat/releases/tag/v1.1.0"
CHARTS_DIR = os.path.join(os.path.dirname(__file__), "seed_data", "charts")

# (seed_key, title, artist, bpm, keys, difficulty, bars) — from the game source.
TUTORIALS = [
    ("tutorial-1", "Tutorial 1: First Steps", "Bias Beat Academy", 90, 4, "Tutorial", 18,
     "Lesson 1: single tap notes lane by lane. Learn the D F J K keys, timing and judgements."),
    ("tutorial-2", "Tutorial 2: Holds & Chords", "Bias Beat Academy", 100, 4, "Tutorial", 20,
     "Lesson 2: hold notes and two-note chords, with alternating and staircase patterns."),
    ("tutorial-3", "Tutorial 3: Streams & 7K", "Bias Beat Academy", 112, 7, "Tutorial", 24,
     "Lesson 3: the seven-lane layout and eighth-note streams. Graduation day."),
]
ORIGINALS = [
    ("neon-comeback", "Neon Comeback", "LUMINA", 116, 4, "Debut", 28, "Bright girl-group synth-pop."),
    ("encore-stage", "Encore Stage", "NOCTURNE", 142, 7, "Encore", 32, "Hard boy-group hip-hop / EDM drop."),
    ("bubble-heart", "Bubble Heart", "PUDDING CLUB", 108, 4, "Trainee", 26, "Cute bubblegum pop."),
    ("mirrorball-seoul", "Mirrorball Seoul", "DISCO DAYDREAM", 122, 7, "Comeback", 30, "Retro funk / disco-pop."),
    ("lightstick-ocean", "Lightstick Ocean", "AERIS", 96, 4, "Debut", 26, "Soft R&B / ballad-pop."),
]


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _insert(db, **kw):
    cols = ["owner_id", "mapper_name", "title", "artist", "genre", "category", "tags",
            "description", "bpm", "length_sec", "file_name", "file_blob", "file_size",
            "content_type", "external_url", "seed_key", "hidden", "downloads",
            "created_at", "updated_at"]
    defaults = {"owner_id": None, "mapper_name": "Cliftan", "genre": "", "category": "Community",
                "tags": "", "description": "", "bpm": 0, "length_sec": 0, "file_name": None,
                "file_blob": None, "file_size": 0, "content_type": "application/octet-stream",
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
    """Insert any missing seed listings. Safe to run on every boot."""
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

    # --- tutorials + originals: in-game listings ---
    for seed_key, title, artist, bpm, keys, diff, bars, desc in TUTORIALS:
        if seed_key in existing:
            continue
        bid = _insert(db, title=title, artist=artist, genre="Tutorial", category="Tutorials",
                      tags="tutorial, in-game", description=desc + " Included with the game — "
                      "download Bias Beat to play it.",
                      bpm=bpm, length_sec=round(bars * 4 * 60 / bpm),
                      external_url=RELEASE_URL, seed_key=seed_key)
        _add_difficulties(db, bid, [{"name": diff, "keys": keys, "star_rating": 0, "note_count": 0}])
    for seed_key, title, artist, bpm, keys, diff, bars, desc in ORIGINALS:
        if seed_key in existing:
            continue
        bid = _insert(db, title=title, artist=artist, genre="K-Pop", category="Originals",
                      tags="original, in-game", description=desc + " An original Bias Beat "
                      "stage, included with the game — download Bias Beat to play it.",
                      bpm=bpm, length_sec=round(bars * 4 * 60 / bpm),
                      external_url=RELEASE_URL, seed_key=seed_key)
        _add_difficulties(db, bid, [{"name": diff, "keys": keys, "star_rating": 0, "note_count": 0}])
