import hashlib
import io
import json
import math
import os
import struct
import sys
import wave
import zipfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import create_app  # noqa: E402
from parsing import (UploadError, build_package_cover,  # noqa: E402
                     extract_package_audio, find_package_audio,
                     find_package_cover, make_preview_clip, parse_upload,
                     process_cover_image)


@pytest.fixture()
def app(tmp_path):
    # Most tests exercise catalog/download/preview against the seeded
    # starter sets, so opt into seeding here. Production defaults to
    # no seeding (SEED_STARTER_CATALOG unset); see the boot-cleanup tests.
    return create_app({
        "TESTING": True,
        "SECRET_KEY": "test-secret",
        "SQLITE_PATH": str(tmp_path / "test.db"),
        "ADMIN_USERNAME": "Cliftan",
        "SEED_STARTER_CATALOG": True,
    })


@pytest.fixture()
def client(app):
    return app.test_client()


def csrf(client):
    with client.session_transaction() as sess:
        sess.setdefault("csrf", "test-csrf")
        return sess["csrf"]


def register(client, username="mapper1", password="password123"):
    return client.post("/register", data={
        "csrf_token": csrf(client), "username": username, "password": password},
        follow_redirects=True)


def make_biasbeat(title="Test Song", artist="Test Artist", keys=4, diff="Debut",
                  creator="mapper1", genre="K-Pop", tags=("test",), bpm=120,
                  duration_ms=30000):
    notes = [{"time": 1000 + i * 500, "lane": i % keys} for i in range(40)]
    chart = {"format": "biasbeat-map", "version": 1, "map": {
        "id": "x", "title": title, "artist": artist, "creator": creator,
        "difficultyName": diff, "genre": genre, "tags": list(tags), "keys": keys,
        "bpm": bpm, "offsetMs": 0, "durationMs": duration_ms, "notes": notes}}
    return json.dumps(chart).encode()


def make_biasbeatset(title="Test Song", artist="Test Artist", creator="mapper1",
                     genre="K-Pop", tags=("test",), bpm=120, duration_ms=30000,
                     diffs=(("debut.biasbeat", "Debut", 4),
                            ("encore.biasbeat", "Encore", 7)),
                     audio=None, audio_name="song.wav", background=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for fname, diff, keys in diffs:
            zf.writestr(fname, make_biasbeat(
                title, artist, keys=keys, diff=diff, creator=creator,
                genre=genre, tags=tags, bpm=bpm, duration_ms=duration_ms))
        if audio is not None:
            zf.writestr(audio_name, audio)
        if background is not None:
            zf.writestr("background.jpg", background)
        zf.writestr("manifest.json", json.dumps(
            {"format": "biasbeat-set", "title": title, "artist": artist,
             "charts": [d[0] for d in diffs],
             "audio": audio_name if audio is not None else None,
             "background": "background.jpg" if background is not None else None}))
    return buf.getvalue()


def make_wav(seconds=1.0, rate=8000):
    """Tiny generated sine wav (no copyrighted audio in tests)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = b"".join(
            struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / rate)))
            for i in range(int(seconds * rate)))
        wf.writeframes(frames)
    return buf.getvalue()


def make_biasbeatset_with_audio(audio=None, audio_name="song.wav"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("debut.biasbeat", make_biasbeat())
        zf.writestr(audio_name, audio if audio is not None else make_wav())
        zf.writestr("manifest.json", json.dumps(
            {"format": "biasbeat-set", "title": "Test Song", "artist": "Test Artist",
             "charts": ["debut.biasbeat"], "audio": audio_name}))
    return buf.getvalue()


def make_osz():
    osu = ("osu file format v14\n\n[General]\nMode: 3\n\n[Metadata]\n"
           "Title:Osu Song\nArtist:Osu Artist\nCreator:osumapper\nVersion:Hard\nTags:test\n\n"
           "[Difficulty]\nCircleSize:7\n\n[TimingPoints]\n0,500,4,2,0,100,1,0\n\n"
           "[HitObjects]\n" + "\n".join(f"64,192,{1000+i*500},1,0,0:0:0:0:" for i in range(30)))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hard.osu", osu)
        zf.writestr("audio.mp3", b"fake-audio")
    return buf.getvalue()


def upload_and_publish(client, data, filename, **overrides):
    resp = client.post("/upload", data={
        "csrf_token": csrf(client),
        "file": (io.BytesIO(data), filename)}, content_type="multipart/form-data")
    assert resp.status_code == 302, resp.data[:500]
    confirm_url = resp.headers["Location"]
    form = {"csrf_token": csrf(client), "rights": "on", "category": "Community"}
    form.update(overrides)
    resp = client.post(confirm_url, data=form)
    assert resp.status_code == 302, resp.data[:500]
    return int(resp.headers["Location"].rstrip("/").split("/")[-1])


# ---------- catalog / seed ----------

def test_seed_catalog(client):
    html = client.get("/").data.decode()
    for title in ("Hype Boy", "LOVE DIVE", "Dynamite", "What is Love?",
                  "ANTIFRAGILE", "God&#39;s Menu"):
        assert title in html or title.replace("&#39;", "'") in html
    assert "Attach your audio" not in html
    assert "6 results" in html  # only the 6 starter sets are seeded
    for title in ("First Steps", "Neon Comeback", "Encore Stage", "In game"):
        assert title not in html


def test_search_and_filters(client):
    html = client.get("/?q=dynamite").data.decode()
    assert "Dynamite" in html and "Hype Boy" not in html
    html = client.get("/?category=K-Pop").data.decode()
    assert "Dynamite" in html and "First Steps" not in html
    html = client.get("/?mode=7").data.decode()
    assert "God" in html and "Hype Boy" not in html
    html = client.get("/?q=zzzznope").data.decode()
    assert "No beatmaps found" in html


def test_legacy_ingame_listings_cleaned_on_boot(client, app, tmp_path):
    """Rows seeded by the old in-game catalog are deleted on boot.
    Rebooting without starter seeding also removes the starter sets;
    user uploads (seed_key NULL) survive."""
    db = app.extensions["db"]
    insert = ("INSERT INTO beatmaps (mapper_name, title, artist, category, tags,"
              " description, external_url, seed_key, created_at, updated_at)"
              " VALUES ('Cliftan', ?, ?, ?, 'in-game', '',"
              " 'https://example.com/release', ?, '2026-12-24', '2026-12-24')")
    legacy_ids = [
        db.insert(insert, ("Tutorial 1: First Steps", "Bias Beat Academy",
                           "Tutorials", "tutorial-1")),
        db.insert(insert, ("Neon Comeback", "LUMINA", "Originals", "neon-comeback")),
    ]
    for bid in legacy_ids:
        db.execute("INSERT INTO difficulties (beatmap_id, name, keys) VALUES (?, 'Tutorial', 4)",
                   (bid,))
    user_id = db.insert(
        "INSERT INTO beatmaps (mapper_name, title, artist, category, created_at, updated_at)"
        " VALUES ('mapper1', 'User Map', 'Someone', 'Community', '2026-12-24', '2026-12-24')")

    # Simulate a fresh boot against the same database.
    app2 = create_app({"TESTING": True, "SECRET_KEY": "test-secret",
                       "SQLITE_PATH": str(tmp_path / "test.db"),
                       "ADMIN_USERNAME": "Cliftan"})
    client2 = app2.test_client()
    for bid in legacy_ids:
        assert client2.get(f"/beatmaps/{bid}").status_code == 404
    db2 = app2.extensions["db"]
    assert db2.query_one("SELECT COUNT(*) AS n FROM beatmaps WHERE seed_key LIKE 'starter-%'")["n"] == 0
    assert db2.query_one("SELECT title FROM beatmaps WHERE id = ?", (user_id,))["title"] == "User Map"
    assert db2.query_one("SELECT COUNT(*) AS n FROM difficulties d"
                         " LEFT JOIN beatmaps b ON b.id = d.beatmap_id WHERE b.id IS NULL")["n"] == 0
    assert "1 result" in client2.get("/").data.decode()  # only the user map


def test_no_starter_seeding_by_default(tmp_path):
    """Fresh DB with no SEED_STARTER_CATALOG: empty catalog, clean
    empty state, and the old starter URLs 404."""
    app = create_app({"TESTING": True, "SECRET_KEY": "test-secret",
                      "SQLITE_PATH": str(tmp_path / "fresh.db"),
                      "ADMIN_USERNAME": "Cliftan"})
    client = app.test_client()
    html = client.get("/").data.decode()
    assert "0 results" in html
    assert "No beatmaps yet" in html
    assert "Hype Boy" not in html
    for bid in range(1, 7):
        assert client.get(f"/beatmaps/{bid}").status_code == 404
    db = app.extensions["db"]
    assert db.query_one("SELECT COUNT(*) AS n FROM beatmaps")["n"] == 0


def test_starter_listings_cleaned_on_boot(app, tmp_path):
    """Seeded starters (with difficulties/favourites/reports) are deleted
    on a boot without starter seeding; a user upload survives, and a
    second boot neither reseeds nor errors (idempotent)."""
    db = app.extensions["db"]
    starter_ids = [r["id"] for r in db.query(
        "SELECT id FROM beatmaps WHERE seed_key LIKE 'starter-%' ORDER BY id")]
    assert len(starter_ids) == 6
    uid = db.insert(
        "INSERT INTO users (username, username_lower, password_hash, created_at)"
        " VALUES ('fan1', 'fan1', 'x', '2026-12-24')")
    db.execute("INSERT INTO favourites (user_id, beatmap_id, created_at)"
               " VALUES (?, ?, '2026-12-24')", (uid, starter_ids[0]))
    db.execute("INSERT INTO reports (beatmap_id, reporter_id, reason, created_at)"
               " VALUES (?, ?, 'test', '2026-12-24')", (starter_ids[0], uid))
    user_id = db.insert(
        "INSERT INTO beatmaps (mapper_name, title, artist, category, created_at, updated_at)"
        " VALUES ('mapper1', 'Fresh Upload', 'Someone', 'Community',"
        " '2026-12-24', '2026-12-24')")
    db.execute("INSERT INTO difficulties (beatmap_id, name, keys) VALUES (?, 'Debut', 4)",
               (user_id,))

    for _ in range(2):  # second boot proves idempotence / no reseed
        app2 = create_app({"TESTING": True, "SECRET_KEY": "test-secret",
                           "SQLITE_PATH": str(tmp_path / "test.db"),
                           "ADMIN_USERNAME": "Cliftan"})
        client2 = app2.test_client()
        for bid in starter_ids:
            assert client2.get(f"/beatmaps/{bid}").status_code == 404
        assert client2.get(f"/beatmaps/{user_id}").status_code == 200
        assert "1 result" in client2.get("/").data.decode()
        db2 = app2.extensions["db"]
        assert db2.query_one(
            "SELECT COUNT(*) AS n FROM beatmaps WHERE seed_key IS NOT NULL")["n"] == 0
        for table in ("difficulties", "favourites", "reports"):
            assert db2.query_one(
                f"SELECT COUNT(*) AS n FROM {table} t"
                " LEFT JOIN beatmaps b ON b.id = t.beatmap_id"
                " WHERE b.id IS NULL")["n"] == 0
        assert db2.query_one("SELECT COUNT(*) AS n FROM favourites")["n"] == 0
        assert db2.query_one("SELECT COUNT(*) AS n FROM reports")["n"] == 0


def test_example_listings_cleaned_on_boot(app, tmp_path):
    """The 6 human example sets are deleted on boot (with children);
    Cliftan maps of the same songs and other uploads survive; a second
    boot is a no-op."""
    db = app.extensions["db"]
    insert = ("INSERT INTO beatmaps (mapper_name, title, artist, category,"
              " created_at, updated_at) VALUES (?, ?, ?, 'K-Pop',"
              " '2026-12-24', '2026-12-24')")
    examples = [
        ("Ilham", "Secret Story of the Swan", "IZ*ONE"),
        ("Sani_", "Oh Mymy : 7s", "TWS"),               # spacing variant
        ("Miaurichesu", "Supernova (Cut Ver.)", "aespa"),
        ("Pyra-san", "SHEESH", "BABYMONSTER"),
        ("[ A v a l o n ]", "STYLE", "Hearts2Hearts"),
        ("fvrex", "I AM", "IVE"),
    ]
    example_ids = [db.insert(insert, row) for row in examples]
    uid = db.insert(
        "INSERT INTO users (username, username_lower, password_hash, created_at)"
        " VALUES ('fan2', 'fan2', 'x', '2026-12-24')")
    for bid in example_ids:
        db.execute("INSERT INTO difficulties (beatmap_id, name, keys)"
                   " VALUES (?, 'Hard', 4)", (bid,))
    db.execute("INSERT INTO favourites (user_id, beatmap_id, created_at)"
               " VALUES (?, ?, '2026-12-24')", (uid, example_ids[0]))
    db.execute("INSERT INTO reports (beatmap_id, reporter_id, reason, created_at)"
               " VALUES (?, ?, 'test', '2026-12-24')", (example_ids[0], uid))
    keep_ids = [
        db.insert(insert, ("Cliftan", "I AM", "IVE")),       # same song, his map
        db.insert(insert, ("Cliftan", "STYLE", "Hearts2Hearts")),
        db.insert(insert, ("someone", "I AM", "IVE")),       # same song, other mapper
        db.insert(insert, ("Cliftan", "HEADACHE", "izna")),
    ]

    for _ in range(2):  # second boot proves idempotence
        app2 = create_app({"TESTING": True, "SECRET_KEY": "test-secret",
                           "SQLITE_PATH": str(tmp_path / "test.db"),
                           "ADMIN_USERNAME": "Cliftan"})
        client2 = app2.test_client()
        for bid in example_ids:
            assert client2.get(f"/beatmaps/{bid}").status_code == 404
        for bid in keep_ids:
            assert client2.get(f"/beatmaps/{bid}").status_code == 200
        db2 = app2.extensions["db"]
        assert db2.query_one(
            "SELECT COUNT(*) AS n FROM beatmaps"
            " WHERE mapper_name != 'Cliftan'")["n"] == 1  # only 'someone'
        for table in ("difficulties", "favourites", "reports"):
            assert db2.query_one(
                f"SELECT COUNT(*) AS n FROM {table} t"
                " LEFT JOIN beatmaps b ON b.id = t.beatmap_id"
                " WHERE b.id IS NULL")[ "n"] == 0
        assert db2.query_one("SELECT COUNT(*) AS n FROM favourites")["n"] == 0
        assert db2.query_one("SELECT COUNT(*) AS n FROM reports")["n"] == 0


def test_wipe_all_listings_once_on_boot(app, tmp_path):
    """One-time full wipe: first boot with no marker deletes every
    listing + children but keeps user accounts; after the owner
    re-uploads, later boots must NOT delete the new catalog."""
    db = app.extensions["db"]
    # Simulate the pre-wipe production DB: listings exist, no marker yet
    # (the fixture boot already wrote one; remove it to replay).
    db.execute("DELETE FROM app_meta WHERE key = 'wipe_all_listings_2026_12_24'")
    db.execute("DELETE FROM beatmaps")  # drop seeded starters for a clean count
    insert = ("INSERT INTO beatmaps (owner_id, mapper_name, title, artist,"
              " category, created_at, updated_at)"
              " VALUES (?, ?, ?, ?, 'K-Pop', '2026-12-24', '2026-12-24')")
    uid = db.insert(
        "INSERT INTO users (username, username_lower, password_hash, is_admin,"
        " created_at) VALUES ('Cliftan', 'cliftan', 'x', 1, '2026-12-24')")
    other_uid = db.insert(
        "INSERT INTO users (username, username_lower, password_hash, created_at)"
        " VALUES ('fan3', 'fan3', 'x', '2026-12-24')")
    bids = [db.insert(insert, (uid, "Cliftan", f"Song {i}", "Artist"))
            for i in range(3)]
    for bid in bids:
        db.execute("INSERT INTO difficulties (beatmap_id, name, keys)"
                   " VALUES (?, 'Debut', 4)", (bid,))
    db.execute("INSERT INTO favourites (user_id, beatmap_id, created_at)"
               " VALUES (?, ?, '2026-12-24')", (other_uid, bids[0]))
    db.execute("INSERT INTO reports (beatmap_id, reporter_id, reason, created_at)"
               " VALUES (?, ?, 'test', '2026-12-24')", (bids[0], other_uid))

    def reboot():
        return create_app({"TESTING": True, "SECRET_KEY": "test-secret",
                           "SQLITE_PATH": str(tmp_path / "test.db"),
                           "ADMIN_USERNAME": "Cliftan"})

    app2 = reboot()  # wipe runs here
    db2 = app2.extensions["db"]
    client2 = app2.test_client()
    for bid in bids:
        assert client2.get(f"/beatmaps/{bid}").status_code == 404
    for table in ("beatmaps", "difficulties", "favourites", "reports"):
        assert db2.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"] == 0, table
    # Accounts (incl. admin) preserved.
    users = db2.query("SELECT username, is_admin FROM users ORDER BY username")
    assert [(u["username"], u["is_admin"]) for u in users] == [
        ("Cliftan", 1), ("fan3", 0)]
    assert db2.query_one(
        "SELECT value FROM app_meta"
        " WHERE key = 'wipe_all_listings_2026_12_24'") is not None

    # Owner re-uploads; subsequent boots/deploys must not wipe again.
    new_id = db2.insert(insert, (uid, "Cliftan", "HEADACHE", "izna"))
    db2.execute("INSERT INTO difficulties (beatmap_id, name, keys)"
                " VALUES (?, 'Spotlight', 4)", (new_id,))
    for _ in range(2):
        app3 = reboot()
        assert app3.test_client().get(f"/beatmaps/{new_id}").status_code == 200
        db3 = app3.extensions["db"]
        assert db3.query_one("SELECT COUNT(*) AS n FROM beatmaps")["n"] == 1
        assert db3.query_one("SELECT COUNT(*) AS n FROM difficulties")["n"] == 1
        assert db3.query_one("SELECT COUNT(*) AS n FROM users")["n"] == 2


def test_delete_lit_pop_short_once_on_boot(app, tmp_path):
    """One-time Lit Pop (Short Ver.) deletion: first boot with no
    marker deletes only the exact (title, artist, mapper) listing +
    children; full Lit Pop and other tripleS maps stay; the owner's
    fixed re-upload (same title/artist/mapper) survives later boots."""
    db = app.extensions["db"]
    # Simulate the pre-deletion production DB: listings exist, no
    # marker yet (the fixture boot already wrote one; remove it).
    db.execute("DELETE FROM app_meta"
               " WHERE key = 'delete_lit_pop_short_2026_12_24'")
    insert = ("INSERT INTO beatmaps (mapper_name, title, artist, category,"
              " created_at, updated_at) VALUES (?, ?, ?, 'K-Pop',"
              " '2026-12-24', '2026-12-24')")
    short_id = db.insert(insert, ("Cliftan", "Lit Pop (Short Ver.)", "tripleS"))
    keep_ids = [
        db.insert(insert, ("Cliftan", "Lit Pop", "tripleS")),  # full version
        db.insert(insert, ("Cliftan", "Girls Never Die", "tripleS")),
        db.insert(insert, ("Cliftan", "Baby Flower", "tripleS")),
        # Same title, different mapper/artist: must not match.
        db.insert(insert, ("someone", "Lit Pop (Short Ver.)", "tripleS")),
        db.insert(insert, ("Cliftan", "Lit Pop (Short Ver.)", "Other Artist")),
    ]
    uid = db.insert(
        "INSERT INTO users (username, username_lower, password_hash, created_at)"
        " VALUES ('fan4', 'fan4', 'x', '2026-12-24')")
    db.execute("INSERT INTO difficulties (beatmap_id, name, keys)"
               " VALUES (?, 'Debut', 4)", (short_id,))
    db.execute("INSERT INTO favourites (user_id, beatmap_id, created_at)"
               " VALUES (?, ?, '2026-12-24')", (uid, short_id))
    db.execute("INSERT INTO reports (beatmap_id, reporter_id, reason, created_at)"
               " VALUES (?, ?, 'test', '2026-12-24')", (short_id, uid))

    def reboot():
        return create_app({"TESTING": True, "SECRET_KEY": "test-secret",
                           "SQLITE_PATH": str(tmp_path / "test.db"),
                           "ADMIN_USERNAME": "Cliftan"})

    app2 = reboot()  # one-time deletion runs here
    client2 = app2.test_client()
    assert client2.get(f"/beatmaps/{short_id}").status_code == 404
    for bid in keep_ids:
        assert client2.get(f"/beatmaps/{bid}").status_code == 200
    db2 = app2.extensions["db"]
    for table in ("difficulties", "favourites", "reports"):
        assert db2.query_one(
            f"SELECT COUNT(*) AS n FROM {table} t"
            " LEFT JOIN beatmaps b ON b.id = t.beatmap_id"
            " WHERE b.id IS NULL")["n"] == 0, table
    assert db2.query_one(
        "SELECT value FROM app_meta"
        " WHERE key = 'delete_lit_pop_short_2026_12_24'") is not None

    # Owner re-uploads the fixed short version (same title/artist/
    # mapper); subsequent boots/deploys must not delete it.
    new_id = db2.insert(insert, ("Cliftan", "Lit Pop (Short Ver.)", "tripleS"))
    db2.execute("INSERT INTO difficulties (beatmap_id, name, keys)"
                " VALUES (?, 'Spotlight', 4)", (new_id,))
    for _ in range(2):
        app3 = reboot()
        client3 = app3.test_client()
        assert client3.get(f"/beatmaps/{new_id}").status_code == 200
        for bid in keep_ids:
            assert client3.get(f"/beatmaps/{bid}").status_code == 200
        db3 = app3.extensions["db"]
        assert db3.query_one(
            "SELECT COUNT(*) AS n FROM beatmaps WHERE title = 'Lit Pop'"
            " AND artist = 'tripleS' AND mapper_name = 'Cliftan'")["n"] == 1


def test_seed_download_increments(client, app):
    db = app.extensions["db"]
    bm = db.query_one("SELECT * FROM beatmaps WHERE seed_key LIKE 'starter-%' LIMIT 1")
    resp = client.get(f"/beatmaps/{bm['id']}/download")
    assert resp.status_code == 200
    assert resp.data[:2] == b"PK"  # .biasbeatset zip
    after = db.query_one("SELECT downloads FROM beatmaps WHERE id = ?", (bm["id"],))
    assert after["downloads"] == 1


# ---------- auth ----------

def test_auth_flow(client):
    assert b"Log in" in client.get("/login").data
    resp = register(client)
    assert b"Welcome" in resp.data
    client.post("/logout", data={"csrf_token": csrf(client)})
    resp = client.post("/login", data={"csrf_token": csrf(client), "username": "mapper1",
                                        "password": "wrong-password"}, follow_redirects=True)
    assert b"Wrong username or password" in resp.data
    resp = client.post("/login", data={"csrf_token": csrf(client), "username": "mapper1",
                                        "password": "password123"}, follow_redirects=True)
    assert b"mapper1" in resp.data


def test_register_validation_and_csrf(client):
    resp = client.post("/register", data={"username": "x", "password": "password123"})
    assert resp.status_code == 400  # missing CSRF
    register(client)
    client.post("/logout", data={"csrf_token": csrf(client)})
    resp = register(client)  # duplicate username
    assert b"taken" in resp.data


def test_upload_requires_login(client):
    resp = client.get("/upload")
    assert resp.status_code == 302 and "/login" in resp.headers["Location"]


# ---------- uploads / parsing ----------

def test_upload_biasbeatset_flow(client):
    register(client)
    bid = upload_and_publish(client, make_biasbeatset(), "test.biasbeatset",
                             title="My Song", description="hello")
    html = client.get(f"/beatmaps/{bid}").data.decode()
    assert "My Song" in html and "Encore" in html and "7K" in html
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 200 and resp.data[:2] == b"PK"


def test_upload_osz_flow(client):
    register(client)
    bid = upload_and_publish(client, make_osz(), "osu.osz")
    html = client.get(f"/beatmaps/{bid}").data.decode()
    assert "Osu Song" in html and "Hard" in html


def test_upload_rejections(client):
    register(client)
    for data, name in [(b"not a zip", "x.biasbeatset"),
                       (b"hello", "x.exe"),
                       (b"", "x.biasbeat")]:
        resp = client.post("/upload", data={
            "csrf_token": csrf(client), "file": (io.BytesIO(data), name)},
            content_type="multipart/form-data", follow_redirects=True)
        assert b"Publish beatmap" not in resp.data


def test_parse_validation_units():
    with pytest.raises(UploadError):
        parse_upload("x.biasbeatset", b"PK" + b"0" * 100)  # corrupt zip
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.biasbeat", make_biasbeat())
    with pytest.raises(UploadError):
        parse_upload("x.biasbeatset", buf.getvalue())  # traversal
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("chart.biasbeat", make_biasbeat())
        zf.writestr("payload.exe", b"MZ")
    with pytest.raises(UploadError):
        parse_upload("x.biasbeatset", buf.getvalue())  # executable
    parsed = parse_upload("song.biasbeat", make_biasbeat())
    assert parsed["title"] == "Test Song" and parsed["difficulties"][0]["note_count"] == 40


# ---------- favourites / reports / admin ----------

def test_favourite_toggle(client, app):
    register(client)
    db = app.extensions["db"]
    bid = db.query_one("SELECT id FROM beatmaps LIMIT 1")["id"]
    client.post(f"/beatmaps/{bid}/favourite", data={"csrf_token": csrf(client)})
    assert db.query_one("SELECT COUNT(*) AS n FROM favourites")["n"] == 1
    client.post(f"/beatmaps/{bid}/favourite", data={"csrf_token": csrf(client)})
    assert db.query_one("SELECT COUNT(*) AS n FROM favourites")["n"] == 0


def test_report_and_admin_hide(client, app):
    register(client, username="reporter")
    db = app.extensions["db"]
    bid = db.query_one("SELECT id FROM beatmaps WHERE seed_key LIKE 'starter-%' LIMIT 1")["id"]
    client.post(f"/beatmaps/{bid}/report",
                data={"csrf_token": csrf(client), "reason": "copyright concern"})
    assert db.query_one("SELECT COUNT(*) AS n FROM reports WHERE status='open'")["n"] == 1
    # non-admin cannot see admin or hide
    assert client.get("/admin").status_code == 403
    client.post("/logout", data={"csrf_token": csrf(client)})
    register(client, username="Cliftan")  # ADMIN_USERNAME -> admin + claims seeds
    assert client.get("/admin").status_code == 200
    client.post(f"/admin/beatmaps/{bid}/toggle-hidden", data={"csrf_token": csrf(client)})
    assert db.query_one("SELECT hidden FROM beatmaps WHERE id = ?", (bid,))["hidden"] == 1
    # hidden map 404s for the public
    client.post("/logout", data={"csrf_token": csrf(client)})
    assert client.get(f"/beatmaps/{bid}").status_code == 404
    assert client.get(f"/beatmaps/{bid}/download").status_code == 404


def test_delete_own_upload_only(client, app):
    register(client, username="owner1")
    bid = upload_and_publish(client, make_biasbeatset(), "mine.biasbeatset")
    client.post("/logout", data={"csrf_token": csrf(client)})
    register(client, username="other1")
    resp = client.post(f"/beatmaps/{bid}/delete", data={"csrf_token": csrf(client)})
    assert resp.status_code == 403
    client.post("/logout", data={"csrf_token": csrf(client)})
    client.post("/login", data={"csrf_token": csrf(client), "username": "owner1",
                                 "password": "password123"})
    client.post(f"/beatmaps/{bid}/delete", data={"csrf_token": csrf(client)})
    assert client.get(f"/beatmaps/{bid}").status_code == 404


# ---------- song previews ----------

def test_preview_for_package_with_audio(client, app):
    register(client)
    wav = make_wav()
    package = make_biasbeatset_with_audio(wav)
    bid = upload_and_publish(client, package, "with-audio.biasbeatset")
    # Download serves the exact uploaded package bytes, audio included.
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 200
    assert hashlib.sha256(resp.data).hexdigest() == \
        hashlib.sha256(package).hexdigest()
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        assert zf.read("song.wav") == wav
    db = app.extensions["db"]
    row = db.query_one("SELECT has_audio, audio_name, audio_mime, audio_size"
                       " FROM beatmaps WHERE id = ?", (bid,))
    assert row["has_audio"] == 1 and row["audio_name"] == "song.wav"
    assert row["audio_mime"] == "audio/wav" and row["audio_size"] == len(wav)
    # Preview button on detail page and catalog card.
    detail = client.get(f"/beatmaps/{bid}").data.decode()
    assert "preview-btn" in detail and f"/beatmaps/{bid}/preview" in detail
    assert "preview-btn" in client.get("/").data.decode()
    # Endpoint serves the embedded audio with range support.
    resp = client.get(f"/beatmaps/{bid}/preview")
    assert resp.status_code == 200
    assert resp.content_type.startswith("audio/wav")
    assert resp.data == wav
    assert resp.headers.get("Accept-Ranges") == "bytes"
    resp = client.get(f"/beatmaps/{bid}/preview",
                      headers={"Range": "bytes=0-99"})
    assert resp.status_code == 206
    assert resp.data == wav[:100]
    assert resp.headers["Content-Range"] == f"bytes 0-99/{len(wav)}"


def make_mp3(frames=4000):
    """Synthetic MP3 frame stream (valid headers, silent payload)."""
    frame = b"\xff\xfb\x90\x00" + b"\x00" * 413
    return frame * frames


def test_preview_clip_cut_and_served(client, app):
    """MP3 listings store a pre-cut ~30s clip; the endpoint serves
    the clip (not the full song) and the button is marked data-clip
    so the player plays immediately without seeking."""
    register(client)
    mp3 = make_mp3()
    package = make_biasbeatset(duration_ms=180000, audio=mp3,
                               audio_name="song.mp3")
    bid = upload_and_publish(client, package, "clip.biasbeatset")
    db = app.extensions["db"]
    row = db.query_one(
        "SELECT preview_size, preview_checked FROM beatmaps WHERE id = ?",
        (bid,))
    assert row["preview_checked"] == 1 and row["preview_size"] > 0
    # ~30s of a 180s track, starting ~25% in.
    assert row["preview_size"] < len(mp3) // 3
    detail = client.get(f"/beatmaps/{bid}").data.decode()
    assert 'data-clip="1"' in detail
    resp = client.get(f"/beatmaps/{bid}/preview")
    assert resp.status_code == 200
    assert resp.content_type.startswith("audio/mpeg")
    assert len(resp.data) == row["preview_size"]
    assert resp.data[0] == 0xFF and (resp.data[1] & 0xE0) == 0xE0
    resp = client.get(f"/beatmaps/{bid}/preview",
                      headers={"Range": "bytes=0-99"})
    assert resp.status_code == 206 and len(resp.data) == 100


def test_make_preview_clip_units():
    mp3 = make_mp3()
    clip = make_preview_clip(mp3, "audio/mpeg", 180)
    assert clip and len(clip) < len(mp3) // 3
    assert make_preview_clip(mp3, "audio/wav", 180) is None
    assert make_preview_clip(mp3, "audio/mpeg", 30) is None  # short
    assert make_preview_clip(b"not mp3" * 10000, "audio/mpeg", 180) is None
    assert make_preview_clip(None, "audio/mpeg", 180) is None


def test_preview_clip_backfill_on_boot(client, app, tmp_path):
    """Rows stored before clips existed get one cut on boot (in the
    background thread); the endpoint then serves the clip."""
    db = app.extensions["db"]
    package = make_biasbeatset(duration_ms=180000, audio=make_mp3(),
                               audio_name="song.mp3")
    bid = db.insert(
        "INSERT INTO beatmaps (mapper_name, title, artist, category, file_name,"
        " file_blob, file_size, content_type, has_audio, audio_name,"
        " audio_mime, audio_size, audio_checked, length_sec,"
        " created_at, updated_at)"
        " VALUES ('mapper1', 'Legacy MP3', 'Someone', 'Community',"
        " 'legacy.biasbeatset', ?, ?, 'application/zip', 1, 'song.mp3',"
        " 'audio/mpeg', ?, 1, 180, '2026-12-24', '2026-12-24')",
        (db.blob(package), len(package), len(make_mp3())))
    app2 = create_app({"TESTING": True, "SECRET_KEY": "test-secret",
                       "SQLITE_PATH": str(tmp_path / "test.db"),
                       "ADMIN_USERNAME": "Cliftan"})
    app2.extensions["preview_clip_thread"].join(timeout=30)
    row = app2.extensions["db"].query_one(
        "SELECT preview_size, preview_checked FROM beatmaps WHERE id = ?",
        (bid,))
    assert row["preview_checked"] == 1 and row["preview_size"] > 0
    resp = app2.test_client().get(f"/beatmaps/{bid}/preview")
    assert resp.status_code == 200
    assert len(resp.data) == row["preview_size"]


def test_preview_player_loading_state():
    """Regression: the button said "Pause" while the preview was
    still loading (seconds on the free tier), so a second click
    paused the pending load and nothing ever played. The player
    must show a loading state, seek before playing on the
    full-audio fallback, and ignore AbortError interruptions."""
    js = open(os.path.join(os.path.dirname(__file__), "..", "static",
                           "app.js")).read()
    assert "Loading…" in js
    assert "dataset.clip" in js
    assert "AbortError" in js
    assert '"seeked"' in js


def test_download_preview_chunks_are_bytes(client, app):
    """Regression: blob_response yielded memoryview slices. The test
    client tolerates those, but gunicorn raises TypeError mid-body
    ("<memory> is not a byte") and Render's proxy returned 502 for
    every download/preview GET (HEAD, with no body, still worked).
    Assert the raw response iterator yields only bytes, across full,
    ranged, suffix, and unsatisfiable requests."""
    register(client)
    wav = make_wav()
    package = make_biasbeatset_with_audio(wav)
    bid = upload_and_publish(client, package, "chunks.biasbeatset")
    for url, headers, status, expected in [
        (f"/beatmaps/{bid}/download", {}, 200, package),
        (f"/beatmaps/{bid}/download", {"Range": "bytes=0-1023"}, 206,
         package[:1024]),
        (f"/beatmaps/{bid}/download", {"Range": "bytes=-64"}, 206,
         package[-64:]),
        (f"/beatmaps/{bid}/preview", {}, 200, wav),
        (f"/beatmaps/{bid}/preview", {"Range": "bytes=10-"}, 206, wav[10:]),
    ]:
        resp = client.get(url, headers=headers, buffered=False)
        assert resp.status_code == status
        chunks = list(resp.response)
        assert chunks and all(isinstance(c, bytes) for c in chunks), \
            [type(c) for c in chunks]
        assert b"".join(chunks) == expected
        assert int(resp.headers["Content-Length"]) == len(expected)
    resp = client.get(f"/beatmaps/{bid}/download",
                      headers={"Range": f"bytes={len(package) + 10}-"})
    assert resp.status_code == 416
    assert resp.headers["Content-Range"] == f"bytes */{len(package)}"


def test_no_preview_for_charts_only(client, app):
    # Seeded starter sets are charts-only: no button, preview 404s.
    db = app.extensions["db"]
    starter = db.query_one(
        "SELECT id, has_audio FROM beatmaps WHERE seed_key LIKE 'starter-%' LIMIT 1")
    assert starter["has_audio"] == 0
    assert "preview-btn" not in client.get("/").data.decode()
    assert client.get(f"/beatmaps/{starter['id']}/preview").status_code == 404
    # Same for a charts-only user upload and a single-chart upload.
    register(client)
    bid = upload_and_publish(client, make_biasbeatset(), "charts-only.biasbeatset")
    assert "preview-btn" not in client.get(f"/beatmaps/{bid}").data.decode()
    assert client.get(f"/beatmaps/{bid}/preview").status_code == 404
    bid = upload_and_publish(client, make_biasbeat(), "single.biasbeat")
    assert client.get(f"/beatmaps/{bid}/preview").status_code == 404


def test_preview_hidden_map_blocked_for_public(client):
    register(client, username="audiomapper")
    bid = upload_and_publish(client, make_biasbeatset_with_audio(),
                             "hidden-audio.biasbeatset")
    assert client.get(f"/beatmaps/{bid}/preview").status_code == 200
    client.post("/logout", data={"csrf_token": csrf(client)})
    register(client, username="Cliftan")  # admin
    client.post(f"/admin/beatmaps/{bid}/toggle-hidden",
                data={"csrf_token": csrf(client)})
    assert client.get(f"/beatmaps/{bid}/preview").status_code == 200  # admin
    client.post("/logout", data={"csrf_token": csrf(client)})
    assert client.get(f"/beatmaps/{bid}/preview").status_code == 404  # public


def test_audio_backfill_on_boot(client, app, tmp_path):
    """A row stored before previews existed (audio_checked=0) gets its
    audio metadata filled in by inspecting the blob on next boot."""
    db = app.extensions["db"]
    package = make_biasbeatset_with_audio()
    bid = db.insert(
        "INSERT INTO beatmaps (mapper_name, title, artist, category, file_name,"
        " file_blob, file_size, content_type, created_at, updated_at)"
        " VALUES ('mapper1', 'Legacy Audio', 'Someone', 'Community', 'legacy.biasbeatset',"
        " ?, ?, 'application/zip', '2026-12-24', '2026-12-24')",
        (db.blob(package), len(package)))
    assert db.query_one("SELECT has_audio FROM beatmaps WHERE id = ?",
                        (bid,))["has_audio"] == 0
    app2 = create_app({"TESTING": True, "SECRET_KEY": "test-secret",
                       "SQLITE_PATH": str(tmp_path / "test.db"),
                       "ADMIN_USERNAME": "Cliftan"})
    row = app2.extensions["db"].query_one(
        "SELECT has_audio, audio_name, audio_checked FROM beatmaps WHERE id = ?",
        (bid,))
    assert row["has_audio"] == 1 and row["audio_name"] == "song.wav"
    assert row["audio_checked"] == 1
    assert app2.test_client().get(f"/beatmaps/{bid}/preview").status_code == 200


def test_find_package_audio_units():
    # Manifest-declared audio wins over a larger hitsound.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("chart.biasbeat", make_biasbeat())
        zf.writestr("song.mp3", b"x" * 1000)
        zf.writestr("hitsound.wav", b"y" * 5000)
        zf.writestr("manifest.json", json.dumps({"audio": "song.mp3"}))
    audio = find_package_audio(buf.getvalue())
    assert audio == {"name": "song.mp3", "mime": "audio/mpeg", "size": 1000}
    # Without a manifest, the largest audio entry wins.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("chart.osu", "x")
        zf.writestr("small.mp3", b"x" * 10)
        zf.writestr("big.ogg", b"y" * 999)
    assert find_package_audio(buf.getvalue())["name"] == "big.ogg"
    # Traversal entries are never selected; charts-only has no audio.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.mp3", b"x" * 100)
        zf.writestr("chart.biasbeat", make_biasbeat())
    assert find_package_audio(buf.getvalue()) is None
    assert find_package_audio(make_biasbeatset()) is None
    assert find_package_audio(b"not a zip") is None
    # Extraction only ever serves the named audio entry.
    package = make_biasbeatset_with_audio()
    assert extract_package_audio(package, "song.wav") == make_wav()
    assert extract_package_audio(package, "manifest.json") is None
    assert extract_package_audio(package, "../song.wav") is None
    assert extract_package_audio(package, "missing.mp3") is None
    # parse_upload surfaces audio metadata for packages only.
    assert parse_upload("a.biasbeatset", package)["audio"]["name"] == "song.wav"
    assert parse_upload("a.biasbeat", make_biasbeat())["audio"] is None


def replace(client, bid, data, filename="new.biasbeatset", rights=True):
    form = {"csrf_token": csrf(client), "file": (io.BytesIO(data), filename)}
    if rights:
        form["rights"] = "on"
    return client.post(f"/beatmaps/{bid}/replace", data=form,
                       content_type="multipart/form-data")


def test_replace_package_adds_audio_preserving_counts(client, app):
    register(client, username="replacer")
    bid = upload_and_publish(client, make_biasbeatset(), "charts-only.biasbeatset")
    client.get(f"/beatmaps/{bid}/download")  # downloads = 1
    client.post(f"/beatmaps/{bid}/favourite", data={"csrf_token": csrf(client)})
    assert client.get(f"/beatmaps/{bid}/preview").status_code == 404

    # Rights attestation is required; nothing changes without it.
    resp = replace(client, bid, make_biasbeatset_with_audio(), rights=False)
    assert resp.status_code == 200
    assert client.get(f"/beatmaps/{bid}/preview").status_code == 404

    wav = make_wav()
    package = make_biasbeatset_with_audio(wav)
    resp = replace(client, bid, package, "with-audio.biasbeatset")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/beatmaps/{bid}")
    db = app.extensions["db"]
    row = db.query_one("SELECT * FROM beatmaps WHERE id = ?", (bid,))
    assert row["has_audio"] == 1 and row["audio_name"] == "song.wav"
    assert row["downloads"] == 1  # count preserved across replace
    assert db.query_one("SELECT COUNT(*) AS n FROM favourites WHERE beatmap_id = ?",
                        (bid,))["n"] == 1
    # Difficulties re-parsed from the new package (2 -> 1).
    assert db.query_one("SELECT COUNT(*) AS n FROM difficulties WHERE beatmap_id = ?",
                        (bid,))["n"] == 1
    # Preview works and the download is the new package, song included.
    assert client.get(f"/beatmaps/{bid}/preview").data == wav
    assert "preview-btn" in client.get(f"/beatmaps/{bid}").data.decode()
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.data == package
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        assert zf.read("song.wav") == wav


def test_replace_package_permissions_and_admin_seed_swap(client, app):
    register(client, username="owner2")
    bid = upload_and_publish(client, make_biasbeatset(), "mine.biasbeatset")
    client.post("/logout", data={"csrf_token": csrf(client)})
    register(client, username="intruder")
    assert client.get(f"/beatmaps/{bid}/replace").status_code == 403
    assert replace(client, bid, make_biasbeatset_with_audio()).status_code == 403
    assert client.get(f"/beatmaps/{bid}/preview").status_code == 404
    client.post("/logout", data={"csrf_token": csrf(client)})

    # Admin (Cliftan) claims the seeded starters and can swap a
    # charts-only starter for the audio package in place.
    register(client, username="Cliftan")
    db = app.extensions["db"]
    starter = db.query_one(
        "SELECT id FROM beatmaps WHERE seed_key LIKE 'starter-%' LIMIT 1")["id"]
    assert client.get(f"/beatmaps/{starter}/preview").status_code == 404
    resp = replace(client, starter, make_biasbeatset_with_audio(),
                   "starter-with-audio.biasbeatset")
    assert resp.status_code == 302
    assert client.get(f"/beatmaps/{starter}/preview").status_code == 200
    with zipfile.ZipFile(io.BytesIO(
            client.get(f"/beatmaps/{starter}/download").data)) as zf:
        assert "song.wav" in zf.namelist()


# ---------- bulk upload ----------

def bulk_upload(client, files, rights=True, json_response=False, **fields):
    """files: [(bytes, filename)]; posts like the upload page form."""
    form = {"csrf_token": csrf(client),
            "files": [(io.BytesIO(data), name) for data, name in files]}
    if rights:
        form["rights"] = "on"
    form.update(fields)
    headers = {"Accept": "application/json"} if json_response else {}
    return client.post("/upload/bulk", data=form,
                       content_type="multipart/form-data", headers=headers)


def test_bulk_upload_mixed_batch(client, app):
    register(client, username="bulkmapper")
    db = app.extensions["db"]
    before = db.query_one("SELECT COUNT(*) AS n FROM beatmaps")["n"]
    resp = bulk_upload(client, [
        (make_biasbeatset("Bulk One", "Artist A"), "one.biasbeatset"),
        (make_biasbeatset("Bulk Two", "Artist B", creator="fvrex"),
         "two.biasbeatset"),
        (b"not a zip", "broken.biasbeatset"),
    ], category="K-Pop", tags="bulk-test")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "2 published" in html and "1 failed" in html
    assert "Bulk One" in html and "Bulk Two" in html
    assert db.query_one("SELECT COUNT(*) AS n FROM beatmaps")["n"] == before + 2
    assert f"{before + 2} results" in client.get("/").data.decode()
    # Parsed metadata is used as-is: mapper credit preserved, shared
    # category applied, shared tags appended to the package's own.
    row = db.query_one("SELECT * FROM beatmaps WHERE title = 'Bulk Two'")
    assert row["mapper_name"] == "fvrex"
    assert row["category"] == "K-Pop"
    assert "bulk-test" in row["tags"] and "test" in row["tags"]
    assert row["file_hash"] == hashlib.sha256(
        make_biasbeatset("Bulk Two", "Artist B", creator="fvrex")).hexdigest()


def test_bulk_upload_duplicate_rerun_skipped(client, app):
    register(client, username="bulkdup")
    files = [(make_biasbeatset("Dup Song", "Artist A"), "dup.biasbeatset")]
    resp = bulk_upload(client, files, json_response=True)
    assert resp.json["summary"] == {"published": 1, "updated": 0, "skipped": 0, "error": 0}
    bid = resp.json["results"][0]["beatmap_id"]
    assert resp.json["results"][0]["url"] == f"/beatmaps/{bid}"
    # Re-running the same batch skips instead of duplicating.
    resp = bulk_upload(client, files, json_response=True)
    assert resp.json["summary"] == {"published": 0, "updated": 0, "skipped": 1, "error": 0}
    assert resp.json["results"][0]["beatmap_id"] == bid
    db = app.extensions["db"]
    assert db.query_one(
        "SELECT COUNT(*) AS n FROM beatmaps WHERE title = 'Dup Song'")["n"] == 1


def test_bulk_reupload_updates_own_listing_in_place(client, app):
    """Changed package, same normalized title+artist+mapper: the own
    listing is refreshed in place — id, downloads, favourites,
    reports, description and created date survive; blob (new
    background), hash, difficulties, BPM/length, audio, genre/tags/
    category come from the new package/upload."""
    register(client, username="bulkupdater")
    db = app.extensions["db"]
    v1 = make_biasbeatset("Update Song", "Artist U", creator="bulkupdater")
    resp = bulk_upload(client, [(v1, "update.biasbeatset")],
                       json_response=True, category="Community")
    assert resp.json["summary"] == {"published": 1, "updated": 0,
                                    "skipped": 0, "error": 0}
    bid = resp.json["results"][0]["beatmap_id"]
    # History that must survive the update.
    fan = db.insert("INSERT INTO users (username, username_lower,"
                    " password_hash, created_at)"
                    " VALUES ('fan9', 'fan9', 'x', '2026-12-24')")
    db.execute("INSERT INTO favourites (user_id, beatmap_id, created_at)"
               " VALUES (?, ?, '2026-12-24')", (fan, bid))
    db.execute("INSERT INTO reports (beatmap_id, reporter_id, reason, created_at)"
               " VALUES (?, ?, 'check this', '2026-12-24')", (bid, fan))
    db.execute("UPDATE beatmaps SET downloads = 7, description = 'keep me',"
               " created_at = '2020-01-02T03:04:05+00:00',"
               " updated_at = '2020-01-02T03:04:05+00:00' WHERE id = ?", (bid,))

    wav = make_wav()
    # Case/spacing variants still match (normalized identity); new
    # background + audio, new genre/tags/BPM/length/difficulties.
    v2 = make_biasbeatset(
        "update  song", "ARTIST U", creator="BulkUpdater", genre="Dance",
        tags=("fresh",), bpm=128, duration_ms=45000,
        diffs=(("debut.biasbeat", "Debut", 4),
               ("comeback.biasbeat", "Comeback", 4)),
        audio=wav, background=b"\xff\xd8new-background")
    resp = bulk_upload(client, [(v2, "update-v2.biasbeatset")],
                       json_response=True, category="Other", tags="shared2")
    assert resp.json["summary"] == {"published": 0, "updated": 1,
                                    "skipped": 0, "error": 0}
    result = resp.json["results"][0]
    assert result["status"] == "updated" and result["beatmap_id"] == bid
    assert result["url"] == f"/beatmaps/{bid}"

    assert db.query_one("SELECT COUNT(*) AS n FROM beatmaps"
                        " WHERE LOWER(title) = 'update song'")["n"] == 1
    row = db.query_one("SELECT * FROM beatmaps WHERE id = ?", (bid,))
    assert row["downloads"] == 7 and row["description"] == "keep me"
    assert row["created_at"] == "2020-01-02T03:04:05+00:00"
    assert row["updated_at"] > "2020-01-02T03:04:05+00:00"
    assert row["hidden"] == 0
    assert row["genre"] == "Dance" and row["category"] == "Other"
    assert "fresh" in row["tags"] and "shared2" in row["tags"]
    assert "test" not in row["tags"]
    assert row["bpm"] == 128 and row["length_sec"] == 45
    assert row["file_hash"] == hashlib.sha256(v2).hexdigest()
    assert row["file_size"] == len(v2) and row["file_name"] == "update-v2.biasbeatset"
    assert row["has_audio"] == 1 and row["audio_name"] == "song.wav"
    assert row["audio_mime"] == "audio/wav" and row["audio_size"] == len(wav)
    diffs = [d["name"] for d in db.query(
        "SELECT name FROM difficulties WHERE beatmap_id = ? ORDER BY name", (bid,))]
    assert diffs == ["Comeback", "Debut"]  # Encore replaced
    assert db.query_one("SELECT COUNT(*) AS n FROM favourites"
                        " WHERE beatmap_id = ?", (bid,))["n"] == 1
    assert db.query_one("SELECT COUNT(*) AS n FROM reports"
                        " WHERE beatmap_id = ?", (bid,))["n"] == 1
    # Download is the new package (background included); preview works.
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.data == v2
    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        assert zf.read("background.jpg") == b"\xff\xd8new-background"
    assert client.get(f"/beatmaps/{bid}/preview").data == wav

    # No-JS fallback reports "updated" with a link to the same listing.
    v3 = make_biasbeatset("Update Song", "Artist U", creator="bulkupdater",
                          background=b"\xff\xd8third-background")
    resp = bulk_upload(client, [(v3, "update-v3.biasbeatset")])
    html = resp.data.decode()
    assert "1 updated" in html and "Updated existing listing" in html
    assert f'href="/beatmaps/{bid}"' in html
    # Exact-hash re-upload of v3 still skips, leaving the row untouched.
    before = db.query_one("SELECT file_hash, updated_at, downloads"
                          " FROM beatmaps WHERE id = ?", (bid,))
    resp = bulk_upload(client, [(v3, "update-v3.biasbeatset")],
                       json_response=True)
    assert resp.json["summary"] == {"published": 0, "updated": 0,
                                    "skipped": 1, "error": 0}
    assert resp.json["results"][0]["beatmap_id"] == bid
    assert db.query_one("SELECT file_hash, updated_at, downloads"
                        " FROM beatmaps WHERE id = ?", (bid,)) == before


def test_bulk_reupload_other_users_listing_skipped(client, app):
    """A changed package matching someone else's listing (same
    title+artist+mapper) is skipped, never updated — also for admin."""
    register(client, username="firstowner")
    db = app.extensions["db"]
    v1 = make_biasbeatset("Shared Song", "Artist S", creator="sharedmapper")
    resp = bulk_upload(client, [(v1, "shared.biasbeatset")], json_response=True)
    bid = resp.json["results"][0]["beatmap_id"]
    owner_id = db.query_one("SELECT owner_id FROM beatmaps WHERE id = ?",
                            (bid,))["owner_id"]
    v2 = make_biasbeatset("Shared Song", "Artist S", creator="sharedmapper",
                          background=b"\xff\xd8someone-elses-background")

    for username in ("seconduser", "Cliftan"):  # regular user, then admin
        client.post("/logout", data={"csrf_token": csrf(client)})
        register(client, username=username)
        resp = bulk_upload(client, [(v2, "shared-v2.biasbeatset")],
                           json_response=True)
        assert resp.json["summary"] == {"published": 0, "updated": 0,
                                        "skipped": 1, "error": 0}, username
        assert resp.json["results"][0]["beatmap_id"] == bid
        assert resp.json["results"][0]["url"] == f"/beatmaps/{bid}"
        row = db.query_one("SELECT owner_id, file_hash FROM beatmaps"
                           " WHERE id = ?", (bid,))
        assert row["owner_id"] == owner_id
        assert row["file_hash"] == hashlib.sha256(v1).hexdigest()
        assert db.query_one("SELECT COUNT(*) AS n FROM beatmaps"
                            " WHERE title = 'Shared Song'")["n"] == 1


def test_bulk_reupload_hidden_own_listing_stays_hidden(client, app):
    """Updating a hidden own listing refreshes it but keeps it hidden;
    genre/tags the package doesn't provide are preserved."""
    register(client, username="hiddenowner")
    db = app.extensions["db"]
    v1 = make_biasbeatset("Hidden Song", "Artist H", creator="hiddenowner")
    resp = bulk_upload(client, [(v1, "hidden.biasbeatset")], json_response=True)
    bid = resp.json["results"][0]["beatmap_id"]
    db.execute("UPDATE beatmaps SET hidden = 1 WHERE id = ?", (bid,))

    v2 = make_biasbeatset("Hidden Song", "Artist H", creator="hiddenowner",
                          genre="", tags=(),
                          background=b"\xff\xd8hidden-background")
    resp = bulk_upload(client, [(v2, "hidden-v2.biasbeatset")],
                       json_response=True)
    assert resp.json["summary"] == {"published": 0, "updated": 1,
                                    "skipped": 0, "error": 0}
    row = db.query_one("SELECT hidden, genre, tags, file_hash FROM beatmaps"
                       " WHERE id = ?", (bid,))
    assert row["hidden"] == 1
    assert row["genre"] == "K-Pop" and row["tags"] == "test"  # preserved
    assert row["file_hash"] == hashlib.sha256(v2).hexdigest()
    assert client.get(f"/beatmaps/{bid}").status_code == 200  # owner
    client.post("/logout", data={"csrf_token": csrf(client)})
    assert client.get(f"/beatmaps/{bid}").status_code == 404  # public


def test_bulk_upload_rights_required_and_login(client, app):
    assert client.post("/upload/bulk", data={}).status_code == 302
    register(client, username="bulkrights")
    db = app.extensions["db"]
    before = db.query_one("SELECT COUNT(*) AS n FROM beatmaps")["n"]
    resp = bulk_upload(client, [(make_biasbeatset(), "x.biasbeatset")],
                       rights=False, json_response=True)
    assert resp.status_code == 400
    assert "rights" in resp.json["error"]
    assert db.query_one("SELECT COUNT(*) AS n FROM beatmaps")["n"] == before


def test_bulk_upload_batch_cap(client):
    register(client, username="bulkcap")
    files = [(make_biasbeatset(f"Song {i}", "A"), f"s{i}.biasbeatset")
             for i in range(21)]
    resp = bulk_upload(client, files, json_response=True)
    assert resp.status_code == 400
    assert "Too many beatmaps" in resp.json["error"]


def make_bundle(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def test_bulk_upload_zip_bundle(client, app):
    register(client, username="bundler")
    bundle = make_bundle([
        ("NewJeans-Hype-Boy.biasbeatset",
         make_biasbeatset("Bundle One", "Artist A")),
        ("subfolder/IVE-LOVE-DIVE.biasbeatset",
         make_biasbeatset("Bundle Two", "Artist B")),
        ("README.txt", b"junk that should be ignored"),
        ("cover.jpg", b"\xff\xd8fake"),
    ])
    resp = bulk_upload(client, [(bundle, "BiasBeat-All-My-Maps.zip")],
                       json_response=True)
    assert resp.status_code == 200
    assert resp.json["summary"] == {"published": 2, "updated": 0, "skipped": 0, "error": 0}
    names = [r["file_name"] for r in resp.json["results"]]
    assert names == ["NewJeans-Hype-Boy.biasbeatset", "IVE-LOVE-DIVE.biasbeatset"]
    db = app.extensions["db"]
    assert db.query_one(
        "SELECT COUNT(*) AS n FROM beatmaps WHERE title LIKE 'Bundle %'")["n"] == 2
    # Re-uploading the same bundle skips both (duplicate protection).
    resp = bulk_upload(client, [(bundle, "BiasBeat-All-My-Maps.zip")],
                       json_response=True)
    assert resp.json["summary"] == {"published": 0, "updated": 0, "skipped": 2, "error": 0}


def test_bulk_upload_bundle_traversal_rejected(client, app):
    register(client, username="bundletrav")
    bundle = make_bundle([
        ("../evil.biasbeatset", make_biasbeatset("Evil", "Artist A")),
        ("good.biasbeatset", make_biasbeatset("Good", "Artist B")),
    ])
    resp = bulk_upload(client, [(bundle, "evil.zip")], json_response=True)
    assert resp.status_code == 200
    assert resp.json["summary"] == {"published": 0, "updated": 0, "skipped": 0, "error": 1}
    assert "unsafe" in resp.json["results"][0]["message"]
    db = app.extensions["db"]
    assert db.query_one(
        "SELECT COUNT(*) AS n FROM beatmaps WHERE title IN ('Evil', 'Good')"
    )["n"] == 0
    # A bundle with no beatmaps inside is a clear per-file error too,
    # and doesn't block a valid file in the same batch.
    resp = bulk_upload(client, [
        (make_bundle([("notes.txt", b"hi")]), "empty.zip"),
        (make_biasbeatset("Still Works", "Artist C"), "ok.biasbeatset"),
    ], json_response=True)
    assert resp.json["summary"] == {"published": 1, "updated": 0, "skipped": 0, "error": 1}


def test_pages_and_health(client):
    assert client.get("/healthz").json == {"status": "ok"}
    assert b"Upload rules" in client.get("/terms").data
    assert client.get("/nope").status_code == 404
    register(client, username="profiler")
    assert b"profiler" in client.get("/users/profiler").data


# ---------- memory hardening (512 MB free tier) ----------

def test_listing_pages_never_select_file_blob(client, app):
    """Catalog/detail/profile/account/admin must not drag package
    blobs into memory (SELECT b.* cost ~84 MB per catalog request
    with 14 real maps and OOM-killed the free-tier worker)."""
    register(client, username="Cliftan")  # admin, for /admin
    db = app.extensions["db"]
    seen = []
    real_query, real_query_one = db.query, db.query_one
    db.query = lambda sql, params=(): seen.append(sql) or real_query(sql, params)
    db.query_one = (lambda sql, params=():
                    seen.append(sql) or real_query_one(sql, params))
    try:
        assert client.get("/").status_code == 200
        assert client.get("/beatmaps/1").status_code == 200
        assert client.get("/users/Cliftan").status_code == 200
        assert client.get("/account").status_code == 200
        assert client.get("/admin").status_code == 200
    finally:
        db.query, db.query_one = real_query, real_query_one
    beatmap_selects = [s for s in seen
                       if "FROM beatmaps" in s and s.strip().upper().startswith("SELECT")]
    assert beatmap_selects
    assert not any("file_blob" in s or "b.*" in s or "SELECT *" in s
                   for s in beatmap_selects), beatmap_selects


def test_preview_and_cover_304_never_select_package_blob(client, app):
    """Neon egress guard: serving a pre-cut preview clip must not drag
    the ~7 MB file_blob out of the database (it did, on every play),
    and a cover 304 must not pull cover_blob. Both burned the Neon
    free-tier public transfer allowance."""
    register(client, username="egressmapper")
    package = make_biasbeatset(duration_ms=180000, audio=make_mp3(),
                               audio_name="song.mp3",
                               background=make_image())
    bid = upload_and_publish(client, package, "egress.biasbeatset")
    db = app.extensions["db"]
    cover_hash = db.query_one(
        "SELECT cover_hash FROM beatmaps WHERE id = ?", (bid,))["cover_hash"]
    assert cover_hash
    seen = []
    real_query, real_query_one = db.query, db.query_one
    db.query = lambda sql, params=(): seen.append(sql) or real_query(sql, params)
    db.query_one = (lambda sql, params=():
                    seen.append(sql) or real_query_one(sql, params))
    try:
        assert client.get(f"/beatmaps/{bid}/preview").status_code == 200
        resp = client.get(f"/beatmaps/{bid}/cover",
                          headers={"If-None-Match": f'"{cover_hash}"'})
        assert resp.status_code == 304
    finally:
        db.query, db.query_one = real_query, real_query_one
    selects = [s for s in seen if s.strip().upper().startswith("SELECT")]
    assert selects
    assert not any("file_blob" in s for s in selects), selects
    assert not any("cover_blob" in s for s in selects), selects


def test_bulk_upload_large_bundle_peak_memory(client, app):
    """8 packages x ~2 MB audio in one bundle zip: peak traced memory
    during processing stays near one package, not the whole bundle.
    (Test-client multipart encoding holds the bundle bytes itself, so
    the bound is bundle + a few packages, far under holding every
    extracted package + blob copies at once.)"""
    import tracemalloc
    register(client, username="bigbundle")
    packages = []
    for i in range(8):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("debut.biasbeat",
                        make_biasbeat(f"Big {i}", "Artist Big"))
            zf.writestr("song.mp3", os.urandom(2 * 1024 * 1024))
            zf.writestr("manifest.json", json.dumps(
                {"format": "biasbeat-set", "title": f"Big {i}",
                 "artist": "Artist Big", "charts": ["debut.biasbeat"],
                 "audio": "song.mp3"}))
        packages.append((f"big{i}.biasbeatset", buf.getvalue()))
    bundle = make_bundle(packages)
    assert len(bundle) > 16 * 1024 * 1024
    tracemalloc.start()
    try:
        resp = bulk_upload(client, [(bundle, "big.zip")], json_response=True)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert resp.json["summary"] == {"published": 8, "updated": 0, "skipped": 0, "error": 0}
    assert peak < 64 * 1024 * 1024, f"peak {peak / 1048576:.1f} MB"


def test_preview_range_request(client):
    register(client, username="rangecheck")
    bid = upload_and_publish(client, make_biasbeatset_with_audio(),
                             "range.biasbeatset")
    full = client.get(f"/beatmaps/{bid}/preview")
    assert full.status_code == 200
    assert full.headers["Accept-Ranges"] == "bytes"
    part = client.get(f"/beatmaps/{bid}/preview",
                      headers={"Range": "bytes=10-19"})
    assert part.status_code == 206
    assert part.data == full.data[10:20]
    assert part.headers["Content-Range"] == f"bytes 10-19/{len(full.data)}"
    suffix = client.get(f"/beatmaps/{bid}/preview",
                        headers={"Range": "bytes=-5"})
    assert suffix.status_code == 206
    assert suffix.data == full.data[-5:]
    bad = client.get(f"/beatmaps/{bid}/preview",
                     headers={"Range": "bytes=999999999-"})
    assert bad.status_code == 416


# ---------- /download-game: always the newest GitHub release ----------

def _clear_release_cache(app_module):
    app_module._release_cache.update(url=None, expires=0.0)


def test_download_game_redirects_to_latest_installer(client, monkeypatch):
    import app as app_module
    _clear_release_cache(app_module)
    installer = ("https://github.com/Cliftan/bias-beat/releases/download/"
                 "v9.9.9/BiasBeat-Setup-9.9.9.exe")
    calls = []

    def fake_fetch():
        calls.append(1)
        return installer

    monkeypatch.setattr(app_module, "_fetch_latest_installer_url", fake_fetch)
    resp = client.get("/download-game")
    assert resp.status_code == 302
    assert resp.headers["Location"] == installer
    # Second click within the cache hour does not re-hit the GitHub API.
    resp = client.get("/download-game")
    assert resp.headers["Location"] == installer
    assert len(calls) == 1


def test_download_game_falls_back_when_api_fails(client, monkeypatch):
    import app as app_module
    _clear_release_cache(app_module)

    def boom():
        raise OSError("network down")

    monkeypatch.setattr(app_module, "_fetch_latest_installer_url", boom)
    resp = client.get("/download-game")
    assert resp.status_code == 302
    assert resp.headers["Location"] == (
        "https://github.com/Cliftan/bias-beat/releases/latest")


def test_download_game_falls_back_when_no_installer_asset(client, monkeypatch):
    import app as app_module
    _clear_release_cache(app_module)
    monkeypatch.setattr(app_module, "_fetch_latest_installer_url",
                        lambda: None)
    resp = client.get("/download-game")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/releases/latest")


def test_fetch_latest_installer_picks_setup_exe(monkeypatch):
    import app as app_module

    payload = {"assets": [
        {"name": "latest.yml",
         "browser_download_url": "https://github.com/Cliftan/bias-beat/"
                                 "releases/download/v1.4.3/latest.yml"},
        {"name": "BiasBeat-Setup-1.4.3.exe.blockmap",
         "browser_download_url": "https://github.com/Cliftan/bias-beat/"
                                 "releases/download/v1.4.3/"
                                 "BiasBeat-Setup-1.4.3.exe.blockmap"},
        {"name": "BiasBeat-Setup-1.4.3.exe",
         "browser_download_url": "https://github.com/Cliftan/bias-beat/"
                                 "releases/download/v1.4.3/"
                                 "BiasBeat-Setup-1.4.3.exe"},
        {"name": "BiasBeat-Windows-x64.zip",
         "browser_download_url": "https://github.com/Cliftan/bias-beat/"
                                 "releases/download/v1.4.3/"
                                 "BiasBeat-Windows-x64.zip"},
    ]}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *args):
            return json.dumps(payload).encode()

    monkeypatch.setattr(app_module.urllib.request, "urlopen",
                        lambda req, timeout=None: FakeResp())
    assert app_module._fetch_latest_installer_url() == (
        "https://github.com/Cliftan/bias-beat/releases/download/v1.4.3/"
        "BiasBeat-Setup-1.4.3.exe")


# Real latest.yml shape from the v1.4.3 release (electron-builder).
LATEST_YML_SAMPLE = """version: 1.4.3
files:
  - url: BiasBeat-Setup-1.4.3.exe
    sha512: 4Ppy9asmcYnazFQrI74Q0leZW4i6v11Hc69NkOLPZiWSY+DPgRmevBvnrCg+rfYZ6BleK2xHmfR5+GxjoF2dOQ==
    size: 87757591
path: BiasBeat-Setup-1.4.3.exe
sha512: 4Ppy9asmcYnazFQrI74Q0leZW4i6v11Hc69NkOLPZiWSY+DPgRmevBvnrCg+rfYZ6BleK2xHmfR5+GxjoF2dOQ==
releaseDate: '2026-12-25T02:45:36.104Z'
"""


def test_installer_url_from_latest_yml():
    import app as app_module
    assert app_module._installer_url_from_latest_yml(
        LATEST_YML_SAMPLE) == (
        "https://github.com/Cliftan/bias-beat/releases/download/v1.4.3/"
        "BiasBeat-Setup-1.4.3.exe")


def test_installer_url_from_latest_yml_rejects_malformed():
    import app as app_module
    parse = app_module._installer_url_from_latest_yml
    assert parse("") is None
    assert parse("version: 1.4.3\n") is None  # no path
    assert parse("path: BiasBeat-Setup-1.4.3.exe\n") is None  # no version
    # Version/path disagreement.
    assert parse("version: 1.4.3\npath: BiasBeat-Setup-9.9.9.exe\n") is None
    # Non-installer path, traversal, and absolute-URL injection attempts.
    assert parse("version: 1.4.3\npath: latest.yml\n") is None
    assert parse(
        "version: 1.4.3\npath: ../BiasBeat-Setup-1.4.3.exe\n") is None
    assert parse(
        "version: ../../evil\npath: BiasBeat-Setup-../../evil.exe\n"
    ) is None
    assert parse(
        "version: 1.4.3\n"
        "path: https://evil.example/BiasBeat-Setup-1.4.3.exe\n") is None
    assert parse("version: not-a-version\n"
                 "path: BiasBeat-Setup-not-a-version.exe\n") is None


def test_fetch_latest_installer_prefers_latest_yml(monkeypatch):
    import app as app_module
    requested = []

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *args):
            return self._body

    def fake_urlopen(req, timeout=None):
        requested.append(req.full_url)
        if req.full_url.endswith("/latest.yml"):
            return FakeResp(LATEST_YML_SAMPLE.encode())
        raise AssertionError("API must not be hit when latest.yml works")

    monkeypatch.setattr(app_module.urllib.request, "urlopen", fake_urlopen)
    assert app_module._fetch_latest_installer_url() == (
        "https://github.com/Cliftan/bias-beat/releases/download/v1.4.3/"
        "BiasBeat-Setup-1.4.3.exe")
    assert requested == [app_module.GITHUB_LATEST_YML_URL]


def test_fetch_latest_installer_falls_back_to_api(monkeypatch):
    import app as app_module
    payload = {"assets": [
        {"name": "BiasBeat-Setup-1.4.3.exe",
         "browser_download_url": "https://github.com/Cliftan/bias-beat/"
                                 "releases/download/v1.4.3/"
                                 "BiasBeat-Setup-1.4.3.exe"},
    ]}

    class FakeResp:
        def __init__(self, body):
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *args):
            return self._body

    def fake_urlopen(req, timeout=None):
        if req.full_url.endswith("/latest.yml"):
            return FakeResp(b"garbage, not a manifest")
        return FakeResp(json.dumps(payload).encode())

    monkeypatch.setattr(app_module.urllib.request, "urlopen", fake_urlopen)
    assert app_module._fetch_latest_installer_url() == (
        "https://github.com/Cliftan/bias-beat/releases/download/v1.4.3/"
        "BiasBeat-Setup-1.4.3.exe")


def test_download_game_button_href(client):
    html = client.get("/").get_data(as_text=True)
    assert 'href="/download-game"' in html
    assert "releases/tag/v1.1.0" not in html


# ---------- cover images ----------

def make_image(width=800, height=450, color=(200, 40, 120), fmt="JPEG"):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, fmt)
    return buf.getvalue()


def test_cover_served_and_shown_on_card_and_detail(client, app):
    register(client, username="covermapper")
    package = make_biasbeatset(background=make_image(2400, 1350))
    bid = upload_and_publish(client, package, "with-cover.biasbeatset")
    db = app.extensions["db"]
    row = db.query_one(
        "SELECT cover_mime, cover_size, cover_hash, cover_checked"
        " FROM beatmaps WHERE id = ?", (bid,))
    assert row["cover_checked"] == 1 and row["cover_mime"] == "image/jpeg"
    assert 0 < row["cover_size"] <= 2 * 1024 * 1024
    assert row["cover_hash"] == hashlib.sha256(
        client.get(f"/beatmaps/{bid}/cover").data).hexdigest()
    resp = client.get(f"/beatmaps/{bid}/cover")
    assert resp.status_code == 200
    assert resp.mimetype == "image/jpeg"
    assert resp.headers["ETag"] == f'"{row["cover_hash"]}"'
    assert "immutable" in resp.headers["Cache-Control"]
    # Downscaled to the stored-dimension cap.
    from PIL import Image
    with Image.open(io.BytesIO(resp.data)) as img:
        assert max(img.size) <= 1600
    # Conditional request revalidates to 304 with no body.
    resp = client.get(f"/beatmaps/{bid}/cover",
                      headers={"If-None-Match": f'"{row["cover_hash"]}"'})
    assert resp.status_code == 304 and resp.data == b""
    # Card + detail render the image (lazy on cards), gradient class kept.
    home = client.get("/").data.decode()
    assert f'/beatmaps/{bid}/cover?v={row["cover_hash"][:12]}' in home
    assert 'class="cover-img" loading="lazy"' in home
    detail = client.get(f"/beatmaps/{bid}").data.decode()
    assert f'/beatmaps/{bid}/cover?v={row["cover_hash"][:12]}' in detail
    assert "has-cover" in detail


def test_no_cover_falls_back_to_gradient(client, app):
    register(client, username="nocover")
    # Charts-only package: no image, cover 404s, no <img> rendered.
    bid = upload_and_publish(client, make_biasbeatset(), "plain.biasbeatset")
    assert client.get(f"/beatmaps/{bid}/cover").status_code == 404
    assert f"/beatmaps/{bid}/cover" not in client.get(f"/beatmaps/{bid}").data.decode()
    # Fake image bytes (magic only, undecodable) never become a cover.
    bid = upload_and_publish(
        client, make_biasbeatset("Fake Bg", background=b"\xff\xd8\xffnot-a-jpeg"),
        "fake.biasbeatset")
    assert client.get(f"/beatmaps/{bid}/cover").status_code == 404
    row = app.extensions["db"].query_one(
        "SELECT cover_size, cover_checked FROM beatmaps WHERE id = ?", (bid,))
    assert row["cover_size"] == 0 and row["cover_checked"] == 1
    # Single chart upload has no cover either.
    bid = upload_and_publish(client, make_biasbeat(), "single.biasbeat")
    assert client.get(f"/beatmaps/{bid}/cover").status_code == 404


def test_cover_hidden_map_blocked_for_public(client):
    register(client, username="coverhidden")
    bid = upload_and_publish(
        client, make_biasbeatset(background=make_image()), "h.biasbeatset")
    assert client.get(f"/beatmaps/{bid}/cover").status_code == 200
    client.post("/logout", data={"csrf_token": csrf(client)})
    register(client, username="Cliftan")  # admin
    client.post(f"/admin/beatmaps/{bid}/toggle-hidden",
                data={"csrf_token": csrf(client)})
    assert client.get(f"/beatmaps/{bid}/cover").status_code == 200  # admin
    client.post("/logout", data={"csrf_token": csrf(client)})
    assert client.get(f"/beatmaps/{bid}/cover").status_code == 404  # public


def test_cover_backfill_on_boot(client, app, tmp_path):
    """Rows stored before covers existed (cover_checked=0) get their
    cover extracted by the boot backfill thread."""
    db = app.extensions["db"]
    package = make_biasbeatset(background=make_image())
    bid = db.insert(
        "INSERT INTO beatmaps (mapper_name, title, artist, category, file_name,"
        " file_blob, file_size, content_type, created_at, updated_at)"
        " VALUES ('mapper1', 'Legacy Cover', 'Someone', 'Community',"
        " 'legacy.biasbeatset', ?, ?, 'application/zip',"
        " '2026-12-24', '2026-12-24')",
        (db.blob(package), len(package)))
    app2 = create_app({"TESTING": True, "SECRET_KEY": "test-secret",
                       "SQLITE_PATH": str(tmp_path / "test.db"),
                       "ADMIN_USERNAME": "Cliftan"})
    app2.extensions["preview_clip_thread"].join(timeout=30)
    row = app2.extensions["db"].query_one(
        "SELECT cover_size, cover_checked FROM beatmaps WHERE id = ?", (bid,))
    assert row["cover_checked"] == 1 and row["cover_size"] > 0
    resp = app2.test_client().get(f"/beatmaps/{bid}/cover")
    assert resp.status_code == 200 and resp.mimetype == "image/jpeg"
    assert len(resp.data) == row["cover_size"]


def test_cover_refreshed_on_bulk_update_and_replace(client, app):
    register(client, username="coverupdater")
    db = app.extensions["db"]
    v1 = make_biasbeatset("Cover Song", "Artist C", creator="coverupdater",
                          background=make_image(color=(255, 0, 0)))
    resp = bulk_upload(client, [(v1, "c1.biasbeatset")], json_response=True)
    bid = resp.json["results"][0]["beatmap_id"]
    hash1 = db.query_one("SELECT cover_hash FROM beatmaps WHERE id = ?",
                         (bid,))["cover_hash"]
    assert hash1
    # Bulk re-upload with a different background refreshes the cover.
    v2 = make_biasbeatset("Cover Song", "Artist C", creator="coverupdater",
                          background=make_image(color=(0, 0, 255)))
    resp = bulk_upload(client, [(v2, "c2.biasbeatset")], json_response=True)
    assert resp.json["results"][0]["status"] == "updated"
    hash2 = db.query_one("SELECT cover_hash FROM beatmaps WHERE id = ?",
                         (bid,))["cover_hash"]
    assert hash2 and hash2 != hash1
    # Replace with a charts-only package clears the cover.
    resp = replace(client, bid, make_biasbeatset("Cover Song", "Artist C"))
    assert resp.status_code == 302
    assert client.get(f"/beatmaps/{bid}/cover").status_code == 404
    # Replace again with a background restores it.
    resp = replace(client, bid, make_biasbeatset(
        "Cover Song", "Artist C", background=make_image(color=(0, 200, 0))))
    assert resp.status_code == 302
    assert client.get(f"/beatmaps/{bid}/cover").status_code == 200


def test_find_package_cover_units():
    # Manifest-declared background wins over a larger image.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("chart.biasbeat", make_biasbeat())
        zf.writestr("bg.jpg", b"x" * 100)
        zf.writestr("huge.png", b"y" * 5000)
        zf.writestr("manifest.json", json.dumps({"background": "bg.jpg"}))
    assert find_package_cover(buf.getvalue())["name"] == "bg.jpg"
    # Chart-declared background (.osu Events) wins over largest.
    osu = ("osu file format v14\n[Events]\n0,0,\"art.jpg\",0,0\n"
           "[Metadata]\nTitle:T\nArtist:A\nCreator:m\nVersion:Hard\n"
           "[Difficulty]\nCircleSize:4\n[HitObjects]\n64,192,1000,1,0\n")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hard.osu", osu)
        zf.writestr("art.jpg", b"x" * 100)
        zf.writestr("skin.png", b"y" * 5000)
    assert find_package_cover(buf.getvalue())["name"] == "art.jpg"
    # background.* name beats a larger unnamed image; else largest wins.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("chart.biasbeat", make_biasbeat())
        zf.writestr("background.png", b"x" * 100)
        zf.writestr("other.jpg", b"y" * 5000)
    assert find_package_cover(buf.getvalue())["name"] == "background.png"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("chart.biasbeat", make_biasbeat())
        zf.writestr("small.jpg", b"x" * 10)
        zf.writestr("big.webp", b"y" * 999)
    assert find_package_cover(buf.getvalue())["name"] == "big.webp"
    # Traversal entries / traversal declarations are never selected.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.jpg", b"x" * 100)
        zf.writestr("chart.biasbeat", make_biasbeat())
        zf.writestr("manifest.json",
                    json.dumps({"background": "../evil.jpg"}))
    assert find_package_cover(buf.getvalue()) is None
    assert find_package_cover(make_biasbeatset()) is None
    assert find_package_cover(b"not a zip") is None
    # parse_upload surfaces cover metadata for packages only.
    package = make_biasbeatset(background=make_image())
    assert parse_upload("a.biasbeatset", package)["cover"]["name"] == "background.jpg"
    assert parse_upload("a.biasbeat", make_biasbeat())["cover"] is None


def test_process_cover_image_units():
    # PNG input is re-encoded to JPEG; alpha composites cleanly.
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (64, 64), (10, 20, 30, 128)).save(buf, "PNG")
    cover = process_cover_image(buf.getvalue(), "image/png")
    assert cover["mime"] == "image/jpeg"
    assert cover["blob"][:3] == b"\xff\xd8\xff"
    # Non-images and magic-only fakes are rejected.
    assert process_cover_image(b"MZ" + b"\x00" * 100, "image/jpeg") is None
    assert process_cover_image(b"\xff\xd8\xffgarbage", "image/jpeg") is None
    assert process_cover_image(b"", "image/jpeg") is None
    assert process_cover_image(None, "image/jpeg") is None
    # build_package_cover end-to-end / no-background package.
    assert build_package_cover(make_biasbeatset()) is None
    cover = build_package_cover(make_biasbeatset(background=make_image()))
    assert cover["name"] == "background.jpg" and cover["size"] > 0


def test_site_icon_assets_and_links(client):
    # Favicon / touch / manifest icons serve with correct mime types.
    cases = [
        ("/static/icons/icon.svg", "image/svg+xml"),
        ("/static/icons/favicon-16.png", "image/png"),
        ("/static/icons/favicon-32.png", "image/png"),
        ("/static/icons/apple-touch-icon.png", "image/png"),
        ("/static/icons/icon-192.png", "image/png"),
        ("/static/icons/icon-512.png", "image/png"),
    ]
    for path, mime in cases:
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert resp.mimetype == mime, path
        assert len(resp.data) > 100, path
    resp = client.get("/static/site.webmanifest")
    assert resp.status_code == 200
    manifest = json.loads(resp.data)
    assert manifest["name"] == "Bias Beat Library"
    assert manifest["theme_color"] == "#0d0a1a"
    assert {i["sizes"] for i in manifest["icons"]} == {"192x192", "512x512"}
    # Base template links favicons/manifest and shows the nav icon.
    html = client.get("/").get_data(as_text=True)
    assert 'rel="icon"' in html and "icons/icon.svg" in html
    assert 'rel="apple-touch-icon"' in html
    assert 'rel="manifest"' in html
    assert 'class="logo-icon"' in html
    assert 'property="og:image"' in html and "icons/icon-512.png" in html


def test_rating_fixture_matches_game_formula():
    """Same fixture + expected value as game logic.test.js standardized
    difficulty test — game and library ratings must be identical."""
    from parsing import _rating
    notes = []
    for i in range(200):
        t = 1000 + i * 250
        notes.append((t, t + 400 if i % 5 == 0 else None, i % 4))
        if i % 10 == 0:
            notes.append((t, None, (i + 1) % 4))
    assert _rating(notes) == 5.01
    sparse = [(i * 1000, None, i % 4) for i in range(60)]
    assert _rating(sparse) == 1.12


def test_rating_backfill_once(client, app):
    from app import backfill_ratings_once
    register(client)
    bid = upload_and_publish(client, make_biasbeatset(), "rated.biasbeatset")
    db = app.extensions["db"]
    good = db.query_one(
        "SELECT star_rating FROM difficulties WHERE beatmap_id = ?"
        " AND name = 'Debut'", (bid,))["star_rating"]
    # Simulate a legacy stored rating + no marker, then backfill.
    db.execute("UPDATE difficulties SET star_rating = 9.99"
               " WHERE beatmap_id = ?", (bid,))
    db.execute("DELETE FROM app_meta"
               " WHERE key = 'rating_standardized_2026_12_24'")
    assert backfill_ratings_once(db) >= 2
    row = db.query_one(
        "SELECT star_rating FROM difficulties WHERE beatmap_id = ?"
        " AND name = 'Debut'", (bid,))
    assert row["star_rating"] == good
    # Marker-gated: second run is a no-op.
    db.execute("UPDATE difficulties SET star_rating = 9.99"
               " WHERE beatmap_id = ?", (bid,))
    assert backfill_ratings_once(db) == 0


def test_photocard_stage_home_and_detail(client):
    html = client.get("/").data.decode()
    assert "Daily Spotlight" in html
    assert "Photocard binder" in html
    # Fanchant ticker and lightstick-ocean footer removed (matching game).
    assert "fanchant" not in html
    assert 'class="ocean"' not in html
    assert "Bias Pick" in html
    # Spotlight hero hides while searching so results stay clean.
    html = client.get("/?q=dynamite").data.decode()
    assert "Daily Spotlight" not in html
    assert "Dynamite" in html


# ---------- leaderboards / game API ----------

def api_token(client, username="mapper1", password="password123"):
    resp = client.post("/api/auth/login",
                       json={"username": username, "password": password})
    assert resp.status_code == 200, resp.data[:300]
    return resp.get_json()["token"]


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def score_payload(**overrides):
    """Valid submission for the default make_biasbeatset Debut chart
    (40 tap notes, no holds; theoretical max score 41,640)."""
    payload = {
        "title": "Test Song", "artist": "Test Artist", "mapper": "mapper1",
        "difficulty": "Debut", "keys": 4, "note_count": 40,
        "score": 40000, "accuracy": 100.0, "max_combo": 40, "grade": "SS",
        "counts": {"Marvelous": 40, "Perfect": 0, "Great": 0, "Good": 0,
                   "Bad": 0, "Miss": 0},
        "rate": 1.0, "mods": [],
    }
    payload.update(overrides)
    return payload


def leaderboard_params(**overrides):
    params = {"title": "Test Song", "artist": "Test Artist",
              "mapper": "mapper1", "difficulty": "Debut",
              "keys": 4, "note_count": 40}
    params.update(overrides)
    return params


def publish_test_map(client):
    register(client)  # mapper1
    return upload_and_publish(client, make_biasbeatset(), "test.biasbeatset")


def test_api_login_me_logout(client, app):
    register(client)
    resp = client.post("/api/auth/login",
                       json={"username": "mapper1", "password": "wrong-pass"})
    assert resp.status_code == 401
    resp = client.post("/api/auth/login",
                       json={"username": "mapper1", "password": "password123"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["username"] == "mapper1" and body["is_admin"] is False
    token = body["token"]
    assert token
    # Only the SHA-256 hash is stored, never the token itself.
    db = app.extensions["db"]
    row = db.query_one("SELECT token_hash FROM api_tokens")
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert row["token_hash"] != token

    assert client.get("/api/me").status_code == 401
    assert client.get("/api/me", headers=bearer("bogus")).status_code == 401
    resp = client.get("/api/me", headers=bearer(token))
    assert resp.status_code == 200
    assert resp.get_json() == {"username": "mapper1", "is_admin": False}

    resp = client.post("/api/auth/logout", headers=bearer(token))
    assert resp.status_code == 200 and resp.get_json() == {"ok": True}
    assert client.get("/api/me", headers=bearer(token)).status_code == 401
    assert client.post("/api/auth/logout",
                       headers=bearer(token)).status_code == 401
    assert db.query_one("SELECT COUNT(*) AS n FROM api_tokens")["n"] == 0
    # Game client is cross-origin: API responses carry CORS headers.
    resp = client.options("/api/scores")
    assert resp.headers["Access-Control-Allow-Origin"] == "*"
    assert "Authorization" in resp.headers["Access-Control-Allow-Headers"]


def test_leaderboard_guest_and_unmatched(client, app):
    bid = publish_test_map(client)
    guest = app.test_client()
    resp = guest.get("/api/leaderboard", query_string=leaderboard_params())
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["matched"] is True
    assert body["beatmap"] == {"id": bid, "title": "Test Song",
                               "artist": "Test Artist", "mapper": "mapper1"}
    assert body["difficulty"]["name"] == "Debut"
    assert body["difficulty"]["keys"] == 4
    assert body["difficulty"]["note_count"] == 40
    assert body["entries"] == [] and body["total"] == 0 and body["me"] is None
    # Normalized identity: case/whitespace variants still match.
    resp = guest.get("/api/leaderboard", query_string=leaderboard_params(
        title="  test   SONG ", difficulty="debut"))
    assert resp.get_json()["matched"] is True
    # No match / ambiguous shape -> matched false, still 200.
    for params in (leaderboard_params(title="Nope"),
                   leaderboard_params(note_count=41),
                   leaderboard_params(keys=7),
                   {"title": "Test Song"}):
        body = guest.get("/api/leaderboard", query_string=params).get_json()
        assert body == {"matched": False, "entries": [], "total": 0,
                        "me": None}



def test_daily_spotlight_api_matches_homepage_and_ignores_favourites(client, app):
    """GET /api/daily-spotlight (game client) must return the exact
    homepage hero pick: visible rows by id, ordinal(date) % count.
    Favouriting must not move it (beta.33 client bug)."""
    from datetime import date
    publish_test_map(client)
    db = app.extensions["db"]
    rows = db.query(
        "SELECT id, title FROM beatmaps WHERE hidden = 0 ORDER BY id ASC")
    assert rows
    expected = rows[date.today().toordinal() % len(rows)]
    guest = app.test_client()
    body = guest.get("/api/daily-spotlight").get_json()
    assert body["date"] == date.today().isoformat()
    assert body["beatmap"]["id"] == expected["id"]
    assert body["beatmap"]["title"] == expected["title"]
    assert body["beatmap"]["difficulties"]
    # Homepage hero shows the same pick.
    home = guest.get("/").get_data(as_text=True)
    assert expected["title"] in home
    # Favouriting a different map does not change the pick.
    other = next((r for r in rows if r["id"] != expected["id"]), None)
    if other:
        uid = db.query_one("SELECT id FROM users LIMIT 1")["id"]
        db.execute("INSERT INTO favourites (user_id, beatmap_id, created_at)"
                   " VALUES (?, ?, '2027-01-01')", (uid, other["id"]))
        again = guest.get("/api/daily-spotlight").get_json()
        assert again["beatmap"]["id"] == expected["id"]
    # Hidden rows are excluded from the rotation.
    db.execute("UPDATE beatmaps SET hidden = 1 WHERE id = ?",
               (expected["id"],))
    visible = db.query(
        "SELECT id FROM beatmaps WHERE hidden = 0 ORDER BY id ASC")
    if visible:
        exp2 = visible[date.today().toordinal() % len(visible)]
        assert guest.get("/api/daily-spotlight").get_json(
        )["beatmap"]["id"] == exp2["id"]


def test_submit_best_only_rank_total_me(client, app):
    publish_test_map(client)
    token = api_token(client)
    # Unauthenticated submission is refused.
    assert client.post("/api/scores", json=score_payload()).status_code == 401
    # Well-formed but unmatched chart -> 404 matched false.
    resp = client.post("/api/scores", json=score_payload(title="Nope"),
                       headers=bearer(token))
    assert resp.status_code == 404 and resp.get_json()["matched"] is False

    resp = client.post("/api/scores", json=score_payload(),
                       headers=bearer(token))
    assert resp.status_code == 200, resp.data[:300]
    body = resp.get_json()
    assert body["matched"] is True and body["accepted"] is True
    assert body["improved"] is True
    assert body["best"]["score"] == 40000 and body["best"]["username"] == "mapper1"
    assert body["rank"] == 1 and body["total"] == 1
    assert [e["username"] for e in body["entries"]] == ["mapper1"]

    # Lower score: accepted but does not replace the best.
    lower = score_payload(
        score=30000, accuracy=98.75,
        counts={"Marvelous": 30, "Perfect": 10, "Great": 0, "Good": 0,
                "Bad": 0, "Miss": 0})
    body = client.post("/api/scores", json=lower,
                       headers=bearer(token)).get_json()
    assert body["accepted"] is True and body["improved"] is False
    assert body["best"]["score"] == 40000 and body["total"] == 1

    # Higher score replaces it.
    body = client.post("/api/scores", json=score_payload(score=41000),
                       headers=bearer(token)).get_json()
    assert body["improved"] is True and body["best"]["score"] == 41000
    assert body["total"] == 1

    # A second player ranks below; rank/total/me reflect both.
    register(client, username="player2")
    token2 = api_token(client, username="player2")
    body = client.post("/api/scores", json=score_payload(score=39000),
                       headers=bearer(token2)).get_json()
    assert body["rank"] == 2 and body["total"] == 2
    assert [(e["rank"], e["username"], e["score"]) for e in body["entries"]] == [
        (1, "mapper1", 41000), (2, "player2", 39000)]

    guest = app.test_client()
    body = guest.get("/api/leaderboard",
                     query_string=leaderboard_params()).get_json()
    assert body["total"] == 2 and body["me"] is None
    assert body["entries"][0]["grade"] == "SS"
    assert body["entries"][0]["accuracy"] == 100.0
    assert body["entries"][0]["max_combo"] == 40
    assert body["entries"][0]["created_at"] and body["entries"][0]["updated_at"]
    body = guest.get("/api/leaderboard", query_string=leaderboard_params(),
                     headers=bearer(token2)).get_json()
    assert body["me"]["rank"] == 2 and body["me"]["score"] == 39000


def test_score_anti_cheat_rejects(client, app):
    publish_test_map(client)
    token = api_token(client)
    cases = [
        score_payload(score=41641),  # above theoretical max 41,640
        score_payload(counts={"Marvelous": 39, "Perfect": 0, "Great": 0,
                              "Good": 0, "Bad": 0, "Miss": 0}),  # sum != 40
        score_payload(accuracy=99.0),  # counts say 100.0
        score_payload(grade="S"),  # counts/accuracy say SS
        score_payload(max_combo=41),  # 40 notes, no holds
        score_payload(score=40000.5),  # score must be an integer
        score_payload(grade="F"),  # the game never grades F
    ]
    for payload in cases:
        resp = client.post("/api/scores", json=payload, headers=bearer(token))
        assert resp.status_code == 422, payload
        assert resp.get_json()["accepted"] is False
    db = app.extensions["db"]
    assert db.query_one("SELECT COUNT(*) AS n FROM scores")["n"] == 0
    # The exact theoretical max is allowed.
    resp = client.post("/api/scores", json=score_payload(score=41640),
                       headers=bearer(token))
    assert resp.status_code == 200 and resp.get_json()["improved"] is True


def test_api_non_object_json_bodies(client, app):
    register(client)
    token = api_token(client)
    # Non-object JSON (list/string/number/bool/null) and malformed
    # JSON must be a clean 422, never a 500, on both body-reading API
    # endpoints. (Logout/me/leaderboard/admin-delete read no body.)
    for body in ('[1, 2]', '"mapper1"', '42', 'true', 'null', '{oops'):
        resp = client.post("/api/auth/login", data=body,
                           content_type="application/json")
        assert resp.status_code == 422, body
        resp = client.post("/api/scores", data=body,
                           content_type="application/json",
                           headers=bearer(token))
        assert resp.status_code == 422, body
        assert resp.get_json()["matched"] is False
    # Non-string credentials for a real user: 401, not a hash crash.
    for payload in ({"username": "mapper1", "password": [1]},
                    {"username": ["mapper1"], "password": "password123"},
                    {"username": "mapper1", "password": 123},
                    {"username": None, "password": None}, {}):
        resp = client.post("/api/auth/login", json=payload)
        assert resp.status_code == 401, payload
    # A well-formed login still works afterwards.
    assert api_token(client)


def test_score_anti_cheat_counts_consistency(client, app):
    publish_test_map(client)
    token = api_token(client)
    counts = lambda **kw: {name: kw.get(name, 0) for name in (  # noqa: E731
        "Marvelous", "Perfect", "Great", "Good", "Bad", "Miss")}
    cases = [
        # Score far above what the counts can produce (chart ceiling
        # is 41,640; 20 Marvelous + 20 Miss caps at 20,420).
        score_payload(score=40000, accuracy=50.0, max_combo=20, grade="D",
                      counts=counts(Marvelous=20, Miss=20)),
        # All-Good counts cap at 14,576, not a Marvelous-level score.
        score_payload(score=40000, accuracy=35.0, grade="D",
                      counts=counts(Good=40)),
        # All-Miss scores nothing on a tap-only chart.
        score_payload(score=1, accuracy=0.0, max_combo=0, grade="D",
                      counts=counts(Miss=40)),
        # Absurdly low score for all-Marvelous counts.
        score_payload(score=1000),
        # max_combo cannot exceed the non-Bad/Miss notes (no holds):
        # 31 > 30 scoring hits, and a 40 "full combo" with 10 misses.
        score_payload(score=30000, accuracy=75.0, max_combo=31, grade="C",
                      counts=counts(Marvelous=30, Miss=10)),
        score_payload(score=30000, accuracy=75.0, max_combo=40, grade="C",
                      counts=counts(Marvelous=30, Miss=10)),
        # Bad also breaks combo: 39 Marvelous + 1 Bad cannot full-combo.
        score_payload(score=40000, accuracy=97.88, max_combo=40, grade="S",
                      counts=counts(Marvelous=39, Bad=1)),
        # No breaks at all means max_combo is the full 40, not 39/0.
        score_payload(max_combo=39),
        score_payload(max_combo=0),
        # Leaderboards are 1.00x only.
        score_payload(rate=1.25),
        score_payload(rate=0.75),
        score_payload(rate="1.0"),
        # Mirror/Random change the chart; unknown mods and
        # non-boolean no-fail are not shapes the game sends.
        score_payload(mods={"mirror": True, "random": False,
                            "noFail": False}),
        score_payload(mods={"mirror": False, "random": True,
                            "noFail": False}),
        score_payload(mods={"speed": True}),
        score_payload(mods={"noFail": "yes"}),
        score_payload(mods={"no_fail": 1}),
        score_payload(mods=["mirror"]),
        score_payload(mods=["unknown"]),
        score_payload(mods="mirror"),
        # Unknown judgement names in counts.
        score_payload(counts={**counts(Marvelous=40), "PerfectPlus": 0}),
    ]
    for payload in cases:
        resp = client.post("/api/scores", json=payload, headers=bearer(token))
        assert resp.status_code == 422, payload
        assert resp.get_json()["accepted"] is False
    db = app.extensions["db"]
    assert db.query_one("SELECT COUNT(*) AS n FROM scores")["n"] == 0
    # The exact game payload shape (core/leaderboard.js
    # buildScorePayload) still passes, at the exact legit score for
    # 40 Marvelous in a row: sum round(1000 * (1 + combo/500)).
    resp = client.post(
        "/api/scores",
        json=score_payload(score=41640, mods={"mirror": False,
                                              "random": False,
                                              "noFail": True}),
        headers=bearer(token))
    assert resp.status_code == 200 and resp.get_json()["improved"] is True
    # no_fail spelling and the legacy list form are accepted too.
    for mods in ({"no_fail": True}, ["noFail"], []):
        resp = client.post("/api/scores",
                           json=score_payload(score=41000, mods=mods),
                           headers=bearer(token))
        assert resp.status_code == 200, mods
        assert resp.get_json()["accepted"] is True


def test_score_anti_cheat_hold_chart_legit(client, app):
    # 3 notes, one 240 ms hold: a legit all-Marvelous play scores
    # 1002 (head, combo 1) + 60 (2 hold ticks) + 500 (hold complete,
    # combo 2) + 1006 (combo 3) + 1008 (combo 4) = 3576 with
    # max_combo 4 — above the note count, via the hold completion.
    register(client)
    chart = {"map": {"title": "Hold Song", "artist": "A", "creator": "m",
                     "difficultyName": "Debut", "keys": 4, "bpm": 120,
                     "durationMs": 10000,
                     "notes": [{"time": 1000, "endTime": 1240, "lane": 0},
                               {"time": 2000, "lane": 1},
                               {"time": 3000, "lane": 2}]}}
    upload_and_publish(client, json.dumps(chart).encode(), "hold.biasbeat")
    token = api_token(client)
    payload = score_payload(
        title="Hold Song", artist="A", mapper="m", note_count=3,
        score=3576, max_combo=4,
        counts={"Marvelous": 3, "Perfect": 0, "Great": 0, "Good": 0,
                "Bad": 0, "Miss": 0},
        mods={"mirror": False, "random": False, "noFail": False})
    resp = client.post("/api/scores", json=payload, headers=bearer(token))
    assert resp.status_code == 200, resp.data[:300]
    assert resp.get_json()["improved"] is True
    # One combo / one point beyond the hold chart's ceiling rejects.
    for override in ({"max_combo": 5}, {"score": 3579}):
        resp = client.post("/api/scores", json={**payload, **override},
                           headers=bearer(token))
        assert resp.status_code == 422, override


def test_admin_delete_score_api_and_web(client, app):
    bid = publish_test_map(client)
    token = api_token(client)
    body = client.post("/api/scores", json=score_payload(),
                       headers=bearer(token)).get_json()
    score_id = body["best"]["id"]

    # Non-admin Bearer -> 403; no auth at all -> 401.
    assert client.delete(f"/api/admin/scores/{score_id}",
                         headers=bearer(token)).status_code == 403
    guest = app.test_client()
    assert guest.delete(f"/api/admin/scores/{score_id}").status_code == 401

    # Web-session admin may delete through the API.
    register(client, username="Cliftan")  # ADMIN_USERNAME in fixture
    resp = client.delete(f"/api/admin/scores/{score_id}")
    assert resp.status_code == 200 and resp.get_json() == {"ok": True}
    body = guest.get("/api/leaderboard",
                     query_string=leaderboard_params()).get_json()
    assert body["total"] == 0
    # Deleting again -> 404.
    assert client.delete(f"/api/admin/scores/{score_id}").status_code == 404

    # Admin Bearer token works too.
    body = client.post("/api/scores", json=score_payload(),
                       headers=bearer(token)).get_json()
    admin_token = api_token(client, username="Cliftan")
    resp = guest.delete(f"/api/admin/scores/{body['best']['id']}",
                        headers=bearer(admin_token))
    assert resp.status_code == 200 and resp.get_json() == {"ok": True}

    # Web form delete (detail/admin pages): admin session + CSRF.
    body = client.post("/api/scores", json=score_payload(),
                       headers=bearer(token)).get_json()
    score_id = body["best"]["id"]
    html = client.get("/admin").data.decode()
    assert "Recent scores" in html and "mapper1" in html
    resp = client.post(f"/admin/scores/{score_id}/delete",
                       data={"csrf_token": csrf(client)})
    assert resp.status_code == 302
    db = app.extensions["db"]
    assert db.query_one("SELECT COUNT(*) AS n FROM scores")["n"] == 0
    # Non-admin web session is forbidden.
    body = client.post("/api/scores", json=score_payload(),
                       headers=bearer(token)).get_json()
    other = app.test_client()
    register(other, username="player9")
    resp = other.post(f"/admin/scores/{body['best']['id']}/delete",
                      data={"csrf_token": csrf(other)})
    assert resp.status_code == 403
    assert db.query_one("SELECT COUNT(*) AS n FROM scores")["n"] == 1
    assert bid  # listing itself untouched


def test_detail_page_shows_leaderboard(client, app):
    bid = publish_test_map(client)
    token = api_token(client)
    client.post("/api/scores", json=score_payload(score=41000),
                headers=bearer(token))
    html = client.get(f"/beatmaps/{bid}").data.decode()
    assert "Leaderboard" in html and "Top scores" in html
    assert "mapper1" in html and "41,000" in html
    assert "100.00%" in html and "40×" in html
    assert 'grade grade-ss' in html
    assert "lb-me" in html and "You" in html  # own row highlighted
    assert "No scores yet" in html  # Encore board is empty
    assert "/admin/scores/" not in html  # no admin buttons for mapper1

    guest = app.test_client()
    html = guest.get(f"/beatmaps/{bid}").data.decode()
    assert "41,000" in html and "lb-me" not in html

    register(client, username="Cliftan")
    html = client.get(f"/beatmaps/{bid}").data.decode()
    assert "/admin/scores/" in html and "Delete" in html


def test_max_score_parsing_all_formats():
    from parsing import fallback_max_score
    # .biasbeat with a hold: judgement 1004+1006+1008, +500 complete,
    # +30 * floor(240/120) ticks = 3578.
    chart = {"map": {"title": "Hold Song", "artist": "A", "creator": "m",
                     "difficultyName": "Debut", "keys": 4, "bpm": 120,
                     "durationMs": 10000,
                     "notes": [{"time": 1000, "endTime": 1240, "lane": 0},
                               {"time": 2000, "lane": 1},
                               {"time": 3000, "lane": 2}]}}
    diff = parse_upload("hold.biasbeat",
                        json.dumps(chart).encode())["difficulties"][0]
    assert diff["note_count"] == 3 and diff["hold_count"] == 1
    assert diff["max_score"] == 3578
    # .osz: 30 taps, no holds -> 30000 + 2 * (1+...+30) = 30930.
    diff = parse_upload("osu.osz", make_osz())["difficulties"][0]
    assert diff["hold_count"] == 0 and diff["max_score"] == 30930
    # .qua with a 360 ms hold: judgement 1004+1006, +500, +90 ticks.
    qua = ("Title: Qua Song\nArtist: Qua Artist\nCreator: qmapper\n"
           "DifficultyName: Hard\nMode: Keys4\nHitObjects:\n"
           "- StartTime: 1000\n  Lane: 1\n  EndTime: 1360\n"
           "- StartTime: 2000\n  Lane: 2\n")
    diff = parse_upload("qua.qua", qua.encode())["difficulties"][0]
    assert diff["note_count"] == 2 and diff["hold_count"] == 1
    assert diff["max_score"] == 2600
    # Fallback bound is generous relative to a tap-only chart.
    assert fallback_max_score(40) > 41640


def test_legacy_max_score_backfilled_on_submit(client, app):
    bid = publish_test_map(client)
    token = api_token(client)
    db = app.extensions["db"]
    # Simulate a listing stored before max_score existed.
    db.execute("UPDATE difficulties SET max_score = 0, hold_count = -1"
               " WHERE beatmap_id = ?", (bid,))
    # Over-max is still rejected: the package is parsed to backfill.
    resp = client.post("/api/scores", json=score_payload(score=41641),
                       headers=bearer(token))
    assert resp.status_code == 422
    row = db.query_one("SELECT max_score, hold_count FROM difficulties"
                       " WHERE beatmap_id = ? AND name = 'Debut'", (bid,))
    assert row == {"max_score": 41640, "hold_count": 0}
    resp = client.post("/api/scores", json=score_payload(),
                       headers=bearer(token))
    assert resp.status_code == 200

    # Unparseable stored package -> generous fallback, stored once.
    db.execute("UPDATE beatmaps SET file_blob = ? WHERE id = ?",
               (db.blob(b"not a package"), bid))
    db.execute("UPDATE difficulties SET max_score = 0, hold_count = -1"
               " WHERE beatmap_id = ?", (bid,))
    from parsing import fallback_max_score
    resp = client.post("/api/scores", json=score_payload(score=100000),
                       headers=bearer(token))
    assert resp.status_code == 200 and resp.get_json()["improved"] is True
    row = db.query_one("SELECT max_score FROM difficulties"
                       " WHERE beatmap_id = ? AND name = 'Debut'", (bid,))
    assert row["max_score"] == fallback_max_score(40)


def test_replace_prunes_scores_for_changed_difficulty(client, app):
    bid = publish_test_map(client)
    token = api_token(client)
    client.post("/api/scores", json=score_payload(), headers=bearer(token))
    db = app.extensions["db"]
    assert db.query_one("SELECT COUNT(*) AS n FROM scores")["n"] == 1

    # Replace with a package whose Debut/Encore difficulties vanished.
    replacement = make_biasbeatset(
        diffs=(("comeback.biasbeat", "Comeback", 4),))
    resp = client.post(f"/beatmaps/{bid}/replace", data={
        "csrf_token": csrf(client), "rights": "on",
        "file": (io.BytesIO(replacement), "v2.biasbeatset")},
        content_type="multipart/form-data")
    assert resp.status_code == 302
    assert db.query_one("SELECT COUNT(*) AS n FROM scores")["n"] == 0
    guest = app.test_client()
    body = guest.get("/api/leaderboard",
                     query_string=leaderboard_params()).get_json()
    assert body["matched"] is False

    # A score on the surviving difficulty survives an identical replace.
    body = client.post("/api/scores",
                       json=score_payload(difficulty="Comeback"),
                       headers=bearer(token)).get_json()
    assert body["matched"] is True and body["total"] == 1
    resp = client.post(f"/beatmaps/{bid}/replace", data={
        "csrf_token": csrf(client), "rights": "on",
        "file": (io.BytesIO(replacement), "v2.biasbeatset")},
        content_type="multipart/form-data")
    assert resp.status_code == 302
    assert db.query_one("SELECT COUNT(*) AS n FROM scores")["n"] == 1


def test_bulk_update_in_place_prunes_scores(client, app):
    register(client)  # mapper1, also the chart creator
    resp = bulk_upload(client, [(make_biasbeatset(), "test.biasbeatset")],
                       json_response=True)
    assert resp.json["summary"]["published"] == 1
    token = api_token(client)
    client.post("/api/scores", json=score_payload(), headers=bearer(token))
    db = app.extensions["db"]
    assert db.query_one("SELECT COUNT(*) AS n FROM scores")["n"] == 1
    # Changed package, same identity, Debut difficulty gone.
    v2 = make_biasbeatset(diffs=(("comeback.biasbeat", "Comeback", 4),))
    resp = bulk_upload(client, [(v2, "test-v2.biasbeatset")],
                       json_response=True)
    assert resp.json["summary"]["updated"] == 1
    assert db.query_one("SELECT COUNT(*) AS n FROM scores")["n"] == 0


def test_leaderboard_ambiguous_and_mapper_tiebreak(client, app):
    first = publish_test_map(client)  # mapper_name mapper1
    register(client, username="mapper2")
    second = upload_and_publish(client, make_biasbeatset(),
                                "test2.biasbeatset")
    assert second != first
    guest = app.test_client()
    # Two listings share title+artist+difficulty+keys+note_count:
    # without a mapper (or with an unknown one) it is ambiguous.
    for mapper in ("", "nobody"):
        body = guest.get("/api/leaderboard", query_string=leaderboard_params(
            mapper=mapper)).get_json()
        assert body["matched"] is False and body["total"] == 0
    body = guest.get("/api/leaderboard", query_string=leaderboard_params(
        mapper="mapper2")).get_json()
    assert body["matched"] is True and body["beatmap"]["id"] == second
    # Submitting with mapper1 lands on the first listing only.
    token = api_token(client, username="mapper2")
    body = client.post("/api/scores", json=score_payload(),
                       headers=bearer(token)).get_json()
    assert body["matched"] is True and body["beatmap"]["id"] == first
    body = guest.get("/api/leaderboard", query_string=leaderboard_params(
        mapper="mapper2")).get_json()
    assert body["total"] == 0
