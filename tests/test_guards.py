"""R2 free-tier guard + upload abuse protection tests (faked R2)."""
import hashlib
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from db import DB  # noqa: E402
from r2_guard import GuardConfig, R2Guard  # noqa: E402
from test_r2 import FakeR2, make_app, register, row_for  # noqa: E402
from test_app import (bulk_upload, csrf, make_biasbeatset,  # noqa: E402
                      upload_and_publish)
from upload_guard import UploadGuard, UploadGuardConfig  # noqa: E402


def confirm_pending(app, client):
    pending = app.extensions["db"].query_one(
        "SELECT token FROM pending_uploads ORDER BY id DESC LIMIT 1")
    assert pending
    return client.post(f"/upload/confirm/{pending['token']}", data={
        "csrf_token": csrf(client), "rights": "on",
        "category": "Community"}, follow_redirects=True)


def age_account(app, username, days=30):
    created = (datetime.now(timezone.utc)
               - timedelta(days=days)).isoformat()
    app.extensions["db"].execute(
        "UPDATE users SET created_at = ? WHERE username = ?",
        (created, username))


# ---------- R2 guard ----------

def test_guard_defaults_are_90pct_hard_70pct_warn():
    cfg = GuardConfig()
    assert cfg.storage_hard_bytes == 9_000_000_000
    assert cfg.storage_warn_bytes == 7_000_000_000
    assert cfg.class_a_hard == 900_000 and cfg.class_a_warn == 700_000
    assert cfg.class_b_hard == 9_000_000 and cfg.class_b_warn == 7_000_000
    # Overrides clamp to the free tier, never above it.
    cfg = GuardConfig(storage_hard_bytes=99_000_000_000,
                      class_a_hard=99_000_000)
    assert cfg.storage_hard_bytes == 10_000_000_000
    assert cfg.class_a_hard == 1_000_000


def test_upload_and_download_count_ops(tmp_path):
    fake = FakeR2()
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1")
    client = app.test_client()
    register(client)
    bid = upload_and_publish(client, make_biasbeatset(), "song.biasbeatset")
    assert client.get(f"/beatmaps/{bid}/download").status_code == 302
    status = R2Guard(app.extensions["db"]).status()
    assert status["class_a_ops"] == 1          # PUT
    assert status["class_b_ops"] == 2          # verify HEAD + presign
    assert status["presigned_downloads"] == 1
    assert status["put_ops"] == 1 and status["head_ops"] == 1
    assert status["storage_bytes_catalogued"] > 0
    assert status["level"] == "ok"


def test_download_hard_cap_falls_back_to_blob(tmp_path):
    fake = FakeR2()
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1",
                   R2_GUARD_CLASS_B_HARD="2", R2_GUARD_CLASS_B_WARN="1")
    client = app.test_client()
    register(client)
    package = make_biasbeatset()
    bid = upload_and_publish(client, package, "song.biasbeatset")
    # HEAD used 1; first presign reaches cap 2, second is blocked.
    assert client.get(f"/beatmaps/{bid}/download").status_code == 302
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 200 and resp.data == package
    status = R2Guard(app.extensions["db"],
                     GuardConfig(class_b_hard=2, class_b_warn=1)).status()
    assert status["blocked_downloads"] == 1
    assert status["level"] == "hard"
    alerts = app.extensions["db"].query(
        "SELECT kind FROM admin_alerts WHERE resolved = 0")
    assert any(a["kind"] == "r2_guard_hard" for a in alerts)


def test_write_storage_cap_blocks_dual_write_blob_kept(tmp_path):
    fake = FakeR2()
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1",
                   R2_GUARD_STORAGE_HARD_BYTES="10",
                   R2_GUARD_STORAGE_WARN_BYTES="5")
    client = app.test_client()
    register(client)
    package = make_biasbeatset()
    bid = upload_and_publish(client, package, "song.biasbeatset")
    row = row_for(app, bid)
    assert row["file_r2_key"] is None          # no R2 write
    assert bytes(row["file_blob"]) == package  # upload still succeeds
    assert fake.puts == []
    assert R2Guard(app.extensions["db"]).status()["blocked_writes"] == 1


def test_write_ops_cap_blocks(tmp_path):
    db = DB(sqlite_path=str(tmp_path / "g.db"))
    db.init_schema()
    guard = R2Guard(db, GuardConfig(class_a_hard=1, class_a_warn=1))
    assert guard.reserve_write("packages/a.biasbeatset", 100)[0]
    allowed, reason = guard.reserve_write("packages/b.biasbeatset", 100)
    assert not allowed and "ops guard" in reason
    assert guard.status()["blocked_writes"] == 1


def test_admin_r2_usage_endpoint_requires_admin(tmp_path):
    app = make_app(tmp_path, fake=FakeR2(), R2_ENABLED="1")
    client = app.test_client()
    register(client, "mapper1")
    assert client.get("/admin/r2-usage.json").status_code == 403
    client.post("/logout", data={"csrf_token": csrf(client)})
    register(client, "Cliftan")
    resp = client.get("/admin/r2-usage.json")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["level"] == "ok" and body["class_a_hard"] == 900_000
    assert resp.headers["Cache-Control"] == "private, no-store"
    assert b"R2 usage guard" in client.get("/admin").data


# ---------- upload abuse ----------

def test_new_account_daily_quota_and_alert(tmp_path):
    app = make_app(tmp_path, UPLOAD_NEW_DAILY_COUNT="1")
    client = app.test_client()
    register(client, "newbie")  # created now = new account
    upload_and_publish(client, make_biasbeatset(title="One"),
                       "one.biasbeatset")
    # Second distinct package: confirm step hits the quota.
    client.post("/upload", data={
        "csrf_token": csrf(client),
        "file": (__import__("io").BytesIO(
            make_biasbeatset(title="Two")), "two.biasbeatset")},
        content_type="multipart/form-data")
    resp = confirm_pending(app, client)
    assert b"Daily upload limit" in resp.data
    alerts = app.extensions["db"].query(
        "SELECT kind FROM admin_alerts WHERE resolved = 0")
    assert any(a["kind"] == "new_account_quota" for a in alerts)


def test_established_account_higher_quota(tmp_path):
    app = make_app(tmp_path, UPLOAD_NEW_DAILY_COUNT="1",
                   UPLOAD_DAILY_COUNT="5")
    client = app.test_client()
    register(client, "veteran")
    age_account(app, "veteran", days=30)
    upload_and_publish(client, make_biasbeatset(title="One"),
                       "one.biasbeatset")
    upload_and_publish(client, make_biasbeatset(title="Two"),
                       "two.biasbeatset")
    rows = app.extensions["db"].query("SELECT id FROM beatmaps")
    assert len(rows) == 2


def test_admin_exempt_from_user_quota(tmp_path):
    app = make_app(tmp_path, UPLOAD_NEW_DAILY_COUNT="1",
                   UPLOAD_DAILY_COUNT="1")
    client = app.test_client()
    register(client, "Cliftan")
    for title in ("One", "Two", "Three"):
        upload_and_publish(client, make_biasbeatset(title=title),
                           f"{title}.biasbeatset")
    assert len(app.extensions["db"].query("SELECT id FROM beatmaps")) == 3


def test_exact_duplicate_single_upload_rejected(tmp_path):
    app = make_app(tmp_path)
    client = app.test_client()
    register(client, "Cliftan")
    package = make_biasbeatset()
    upload_and_publish(client, package, "song.biasbeatset")
    resp = client.post("/upload", data={
        "csrf_token": csrf(client),
        "file": (__import__("io").BytesIO(package), "again.biasbeatset")},
        content_type="multipart/form-data", follow_redirects=True)
    assert b"already uploaded that exact package" in resp.data
    assert len(app.extensions["db"].query("SELECT id FROM beatmaps")) == 1


def test_max_duration_rejected(tmp_path):
    app = make_app(tmp_path, UPLOAD_MAX_DURATION_SEC="60")
    client = app.test_client()
    register(client, "Cliftan")
    package = make_biasbeatset(duration_ms=120_000)
    resp = client.post("/upload", data={
        "csrf_token": csrf(client),
        "file": (__import__("io").BytesIO(package), "long.biasbeatset")},
        content_type="multipart/form-data", follow_redirects=True)
    assert b"too long" in resp.data


def test_global_storage_cap_stops_new_unique(tmp_path):
    app = make_app(tmp_path, UPLOAD_GLOBAL_HARD_BYTES="10",
                   UPLOAD_GLOBAL_WARN_BYTES="5")
    client = app.test_client()
    register(client, "Cliftan")  # admin: global cap still applies
    client.post("/upload", data={
        "csrf_token": csrf(client),
        "file": (__import__("io").BytesIO(make_biasbeatset()),
                 "song.biasbeatset")},
        content_type="multipart/form-data")
    resp = confirm_pending(app, client)
    assert b"storage is full" in resp.data
    assert app.extensions["db"].query("SELECT id FROM beatmaps") == []
    alerts = app.extensions["db"].query(
        "SELECT kind FROM admin_alerts WHERE resolved = 0")
    assert any(a["kind"] == "global_storage_hard" for a in alerts)


def test_bulk_respects_quota_and_dedupe(tmp_path):
    app = make_app(tmp_path, UPLOAD_NEW_DAILY_COUNT="1")
    client = app.test_client()
    register(client, "newbie")
    resp = bulk_upload(client, [
        (make_biasbeatset(title="One"), "one.biasbeatset"),
        (make_biasbeatset(title="Two"), "two.biasbeatset"),
    ], json_response=True)
    statuses = [r["status"] for r in resp.get_json()["results"]]
    assert statuses.count("published") == 1
    assert statuses.count("error") == 1


def test_upload_guard_config_defaults():
    cfg = UploadGuardConfig()
    assert (cfg.daily_count, cfg.new_daily_count) == (50, 10)
    assert cfg.max_duration_sec == 600
    assert cfg.global_hard_bytes == 9_000_000_000
    guard = UploadGuard.__new__(UploadGuard)
    assert hashlib.sha256(b"x").hexdigest()  # sanity, no-op
