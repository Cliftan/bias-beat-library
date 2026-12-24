import io
import json
import os
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app import create_app  # noqa: E402
from parsing import UploadError, parse_upload  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    return create_app({
        "TESTING": True,
        "SECRET_KEY": "test-secret",
        "SQLITE_PATH": str(tmp_path / "test.db"),
        "ADMIN_USERNAME": "Cliftan",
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


def make_biasbeat(title="Test Song", artist="Test Artist", keys=4, diff="Debut"):
    notes = [{"time": 1000 + i * 500, "lane": i % keys} for i in range(40)]
    chart = {"format": "biasbeat-map", "version": 1, "map": {
        "id": "x", "title": title, "artist": artist, "creator": "mapper1",
        "difficultyName": diff, "genre": "K-Pop", "tags": ["test"], "keys": keys,
        "bpm": 120, "offsetMs": 0, "durationMs": 30000, "notes": notes}}
    return json.dumps(chart).encode()


def make_biasbeatset():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("debut.biasbeat", make_biasbeat())
        zf.writestr("encore.biasbeat", make_biasbeat(keys=7, diff="Encore"))
        zf.writestr("manifest.json", json.dumps(
            {"format": "biasbeat-set", "title": "Test Song", "artist": "Test Artist",
             "charts": ["debut.biasbeat", "encore.biasbeat"], "audio": None}))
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
    """Rows seeded by the old in-game catalog are deleted on boot;
    starter sets and user uploads (seed_key NULL) survive."""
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
    assert db2.query_one("SELECT COUNT(*) AS n FROM beatmaps WHERE seed_key LIKE 'starter-%'")["n"] == 6
    assert db2.query_one("SELECT title FROM beatmaps WHERE id = ?", (user_id,))["title"] == "User Map"
    assert db2.query_one("SELECT COUNT(*) AS n FROM difficulties d"
                         " LEFT JOIN beatmaps b ON b.id = d.beatmap_id WHERE b.id IS NULL")["n"] == 0
    assert "7 results" in client2.get("/").data.decode()  # 6 starters + user map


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


def test_pages_and_health(client):
    assert client.get("/healthz").json == {"status": "ok"}
    assert b"Upload rules" in client.get("/terms").data
    assert client.get("/nope").status_code == 404
    register(client, username="profiler")
    assert b"profiler" in client.get("/users/profiler").data
