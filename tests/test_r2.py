"""Cloudflare R2 dual-write / presigned-download / migration tests.

All R2 interaction is faked: FakeR2 stands in for the client in app
tests, and a fake urlopen captures signed requests for the real
SigV4 client. No network, no credentials.
"""
import hashlib
import importlib.util
import io
import os
import sqlite3
import sys
import urllib.error
import urllib.parse
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))
from app import create_app  # noqa: E402
from db import DB  # noqa: E402
from r2_storage import (R2Client, R2Config, R2Error, package_key,  # noqa: E402
                        parse_ttl)
from test_app import (bulk_upload, csrf, make_biasbeatset, register,  # noqa: E402
                      replace, upload_and_publish)

FAKE_ENV = {
    "R2_ACCOUNT_ID": "acct123",
    "R2_ACCESS_KEY_ID": "AKIDEXAMPLE",
    "R2_SECRET_ACCESS_KEY": "test-secret-key",
    "R2_BUCKET": "bias-beat-packages",
}


class FakeR2:
    """In-memory stand-in with the R2Client interface the app uses."""

    def __init__(self, fail_put=False, fail_verify=False):
        self.objects = {}      # key -> (bytes, sha256)
        self.puts = []
        self.presigns = []
        self.deletes = []
        self.fail_put = fail_put
        self.fail_verify = fail_verify

    def put_object(self, key, data, content_type=None, sha256_hex=None):
        if self.fail_put:
            raise R2Error("R2 PUT failed: HTTP 503")
        self.puts.append(key)
        self.objects[key] = (bytes(data),
                             sha256_hex
                             or hashlib.sha256(data).hexdigest())
        return key

    def verify_object(self, key, size, sha256_hex):
        if self.fail_verify:
            return False
        obj = self.objects.get(key)
        return bool(obj) and len(obj[0]) == size and obj[1] == sha256_hex

    def presigned_get_url(self, key, ttl=None, download_name=None,
                          content_type=None):
        self.presigns.append(key)
        return f"https://fake-r2.example/{key}?sig=test"

    def delete_object(self, key):
        self.deletes.append(key)
        self.objects.pop(key, None)
        return True


def make_app(tmp_path, fake=None, **overrides):
    config = {
        "TESTING": True,
        "SECRET_KEY": "test-secret",
        "SQLITE_PATH": str(tmp_path / "test.db"),
        "ADMIN_USERNAME": "Cliftan",
        "SEED_STARTER_CATALOG": False,
        # Hermetic: ignore any R2_* in the developer's environment.
        "R2_ACCOUNT_ID": "", "R2_ACCESS_KEY_ID": "",
        "R2_SECRET_ACCESS_KEY": "", "R2_BUCKET": "",
        "R2_ENABLED": "", "R2_DROP_BLOB_AFTER_UPLOAD": "0",
        "R2_CLIENT": fake,
    }
    config.update(overrides)
    return create_app(config)


def row_for(app, bid):
    return app.extensions["db"].query_one(
        "SELECT id, file_blob, file_hash, file_r2_key, downloads, hidden"
        " FROM beatmaps WHERE id = ?", (bid,))


# ---------- config / keys ----------

def test_r2_config_disabled_without_flag_or_credentials():
    # Credentials alone do not enable R2 (explicit flag = rollout gate
    # and instant rollback).
    cfg = R2Config.from_env({**FAKE_ENV})
    assert cfg.configured and not cfg.enabled
    cfg = R2Config.from_env({**FAKE_ENV, "R2_ENABLED": "1"})
    assert cfg.enabled
    # Flag without credentials: not enabled, missing names reported.
    cfg = R2Config.from_env({"R2_ENABLED": "true"})
    assert not cfg.enabled and not cfg.configured
    assert cfg.missing() == ["R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID",
                             "R2_SECRET_ACCESS_KEY", "R2_BUCKET"]
    # Nothing set at all: plain blob mode.
    assert not R2Config.from_env({}).enabled
    # Drop-blob defaults off.
    assert not R2Config.from_env({**FAKE_ENV, "R2_ENABLED": "1"}) \
        .drop_blob_after_upload
    assert R2Config.from_env({"R2_DROP_BLOB_AFTER_UPLOAD": "1"}) \
        .drop_blob_after_upload


def test_parse_ttl_clamps_and_defaults():
    assert parse_ttl("300") == 300
    assert parse_ttl("5") == 30
    assert parse_ttl("999999") == 3600
    assert parse_ttl("junk") == 300
    assert parse_ttl(None) == 300


def test_package_key_content_addressed():
    digest = hashlib.sha256(b"pkg").hexdigest()
    assert package_key(digest) == f"packages/{digest}.biasbeatset"
    with pytest.raises(ValueError):
        package_key("not-a-hash")


# ---------- SigV4 client (fake transport) ----------

def fixed_now():
    return datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)


def real_client(urlopen=None):
    cfg = R2Config.from_env({**FAKE_ENV, "R2_ENABLED": "1",
                             "R2_PRESIGN_TTL": "300"})
    return R2Client(cfg, urlopen=urlopen, now_fn=fixed_now)


def test_presigned_get_url_sigv4_shape():
    client = real_client()
    digest = hashlib.sha256(b"pkg").hexdigest()
    url = client.presigned_get_url(
        package_key(digest), download_name="My Song.biasbeatset",
        content_type="application/zip")
    parts = urllib.parse.urlsplit(url)
    assert parts.scheme == "https"
    assert parts.netloc == "acct123.r2.cloudflarestorage.com"
    assert parts.path == f"/bias-beat-packages/packages/{digest}.biasbeatset"
    q = dict(urllib.parse.parse_qsl(parts.query))
    assert q["X-Amz-Algorithm"] == "AWS4-HMAC-SHA256"
    assert q["X-Amz-Credential"] == \
        "AKIDEXAMPLE/20261230/auto/s3/aws4_request"
    assert q["X-Amz-Date"] == "20261230T120000Z"
    assert q["X-Amz-Expires"] == "300"
    assert q["X-Amz-SignedHeaders"] == "host"
    assert q["X-Amz-Content-Sha256"] == "UNSIGNED-PAYLOAD"
    assert len(q["X-Amz-Signature"]) == 64
    int(q["X-Amz-Signature"], 16)  # hex
    assert q["response-content-disposition"] == \
        'attachment; filename="My Song.biasbeatset"'
    assert q["response-content-type"] == "application/zip"
    # Deterministic for fixed time/inputs; secret never in the URL.
    assert url == client.presigned_get_url(
        package_key(digest), download_name="My Song.biasbeatset",
        content_type="application/zip")
    assert "test-secret-key" not in url


class FakeHTTPResponse:
    def __init__(self, status=200, headers=None, body=b""):
        self.status = status
        self.headers = headers or {}
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_signed_put_head_delete_requests():
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(req)
        if req.get_method() == "HEAD":
            return FakeHTTPResponse(200, {
                "Content-Length": "3",
                "x-amz-meta-sha256": hashlib.sha256(b"pkg").hexdigest()})
        return FakeHTTPResponse(204 if req.get_method() == "DELETE"
                                else 200)

    client = real_client(urlopen=fake_urlopen)
    digest = hashlib.sha256(b"pkg").hexdigest()
    key = package_key(digest)
    client.put_object(key, b"pkg", content_type="application/zip",
                      sha256_hex=digest)
    assert client.verify_object(key, 3, digest)
    assert not client.verify_object(key, 4, digest)
    client.delete_object(key)

    put, head, _head2, delete = seen
    assert put.get_method() == "PUT" and put.data == b"pkg"
    assert put.full_url == \
        f"https://acct123.r2.cloudflarestorage.com/bias-beat-packages/{key}"
    headers = {k.lower(): v for k, v in put.header_items()}
    assert headers["x-amz-meta-sha256"] == digest
    assert headers["x-amz-content-sha256"] == digest
    assert headers["content-type"] == "application/zip"
    auth = headers["authorization"]
    assert auth.startswith(
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20261230/auto/s3/"
        "aws4_request, SignedHeaders=")
    assert "host" in auth and "Signature=" in auth
    assert "test-secret-key" not in auth
    assert head.get_method() == "HEAD"
    assert delete.get_method() == "DELETE"


def test_head_404_is_missing_and_errors_hide_secret():
    def not_found(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, None)

    client = real_client(urlopen=not_found)
    assert client.head_object("packages/x.biasbeatset") is None
    assert not client.verify_object("packages/x.biasbeatset", 1, "0" * 64)

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 403, "no", {}, None)

    client = real_client(urlopen=boom)
    with pytest.raises(R2Error) as excinfo:
        client.put_object("packages/x.biasbeatset", b"pkg")
    assert "403" in str(excinfo.value)
    assert "test-secret-key" not in str(excinfo.value)


# ---------- app: dual-write + download redirect ----------

def test_upload_dual_writes_and_download_redirects(tmp_path):
    fake = FakeR2()
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1")
    client = app.test_client()
    register(client)
    package = make_biasbeatset()
    bid = upload_and_publish(client, package, "song.biasbeatset")

    digest = hashlib.sha256(package).hexdigest()
    key = f"packages/{digest}.biasbeatset"
    row = row_for(app, bid)
    assert row["file_r2_key"] == key
    # Blob kept as fallback by default.
    assert bytes(row["file_blob"]) == package
    assert fake.objects[key][0] == package

    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 302
    assert resp.headers["Location"] == \
        f"https://fake-r2.example/{key}?sig=test"
    assert resp.headers["Cache-Control"] == "private, no-store"
    assert row_for(app, bid)["downloads"] == 1


def test_no_r2_env_is_plain_blob_behaviour(tmp_path):
    app = make_app(tmp_path)  # no fake, no credentials, flag off
    client = app.test_client()
    register(client)
    package = make_biasbeatset()
    bid = upload_and_publish(client, package, "song.biasbeatset")
    row = row_for(app, bid)
    assert row["file_r2_key"] is None
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 200 and resp.data == package
    assert row_for(app, bid)["downloads"] == 1


def test_r2_disabled_flag_falls_back_to_blob(tmp_path):
    """Rollback: key exists but R2_ENABLED=0 -> blob served, no
    presigned URL minted."""
    fake = FakeR2()
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1")
    client = app.test_client()
    register(client)
    package = make_biasbeatset()
    bid = upload_and_publish(client, package, "song.biasbeatset")
    assert row_for(app, bid)["file_r2_key"]

    app.config["R2_ENABLED"] = "0"
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 200 and resp.data == package
    assert fake.presigns == []


def test_r2_put_failure_upload_still_succeeds_blob_only(tmp_path):
    fake = FakeR2(fail_put=True)
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1")
    client = app.test_client()
    register(client)
    package = make_biasbeatset()
    bid = upload_and_publish(client, package, "song.biasbeatset")
    row = row_for(app, bid)
    assert row["file_r2_key"] is None
    assert bytes(row["file_blob"]) == package
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 200 and resp.data == package


def test_r2_verify_failure_keeps_blob_and_no_key(tmp_path):
    fake = FakeR2(fail_verify=True)
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1",
                   R2_DROP_BLOB_AFTER_UPLOAD="1")
    client = app.test_client()
    register(client)
    package = make_biasbeatset()
    bid = upload_and_publish(client, package, "song.biasbeatset")
    row = row_for(app, bid)
    # Even with drop-blob on, an unverified object must not cost us
    # the blob or get keyed.
    assert row["file_r2_key"] is None
    assert bytes(row["file_blob"]) == package


def test_drop_blob_after_verified_upload(tmp_path):
    fake = FakeR2()
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1",
                   R2_DROP_BLOB_AFTER_UPLOAD="1")
    client = app.test_client()
    register(client)
    package = make_biasbeatset()
    bid = upload_and_publish(client, package, "song.biasbeatset")
    row = row_for(app, bid)
    assert row["file_blob"] is None
    assert row["file_r2_key"] == package_key(
        hashlib.sha256(package).hexdigest())
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 302


def test_hidden_map_download_blocked_before_presign(tmp_path):
    fake = FakeR2()
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1")
    owner = app.test_client()
    register(owner)
    bid = upload_and_publish(owner, make_biasbeatset(), "song.biasbeatset")
    app.extensions["db"].execute(
        "UPDATE beatmaps SET hidden = 1 WHERE id = ?", (bid,))

    public = app.test_client()
    resp = public.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 404
    assert fake.presigns == []  # no URL minted for a hidden map
    assert row_for(app, bid)["downloads"] == 0

    # Owner still gets the redirect, and it counts.
    resp = owner.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 302
    assert row_for(app, bid)["downloads"] == 1


def test_replace_and_bulk_update_rekey_r2(tmp_path):
    fake = FakeR2()
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1")
    client = app.test_client()
    register(client, username="bulkupdater")
    v1 = make_biasbeatset("Update Song", "Artist U", creator="bulkupdater")
    resp = bulk_upload(client, [(v1, "update.biasbeatset")],
                       json_response=True, category="Community")
    bid = resp.json["results"][0]["beatmap_id"]
    key1 = package_key(hashlib.sha256(v1).hexdigest())
    assert row_for(app, bid)["file_r2_key"] == key1

    # Bulk re-upload of a changed package updates in place + rekeys.
    v2 = make_biasbeatset("Update Song", "Artist U", creator="bulkupdater",
                          bpm=140)
    resp = bulk_upload(client, [(v2, "update.biasbeatset")],
                       json_response=True, category="Community")
    assert resp.json["summary"]["updated"] == 1
    key2 = package_key(hashlib.sha256(v2).hexdigest())
    row = row_for(app, bid)
    assert row["file_r2_key"] == key2 and bytes(row["file_blob"]) == v2

    # Replace-package flow rekeys too.
    v3 = make_biasbeatset("Other Song", "Artist U", creator="bulkupdater")
    resp = replace(client, bid, v3)
    assert resp.status_code == 302
    key3 = package_key(hashlib.sha256(v3).hexdigest())
    row = row_for(app, bid)
    assert row["file_r2_key"] == key3 and bytes(row["file_blob"]) == v3
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 302
    assert key3 in resp.headers["Location"]


def test_replace_r2_failure_clears_stale_key(tmp_path):
    fake = FakeR2()
    app = make_app(tmp_path, fake=fake, R2_ENABLED="1")
    client = app.test_client()
    register(client)
    bid = upload_and_publish(client, make_biasbeatset(), "a.biasbeatset")
    assert row_for(app, bid)["file_r2_key"]

    fake.fail_put = True
    v2 = make_biasbeatset("New Song", "Artist B")
    assert replace(client, bid, v2).status_code == 302
    row = row_for(app, bid)
    # Never leave the old package's key on the new package.
    assert row["file_r2_key"] is None
    assert bytes(row["file_blob"]) == v2
    resp = client.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 200 and resp.data == v2


# ---------- schema migration ----------

def test_file_r2_key_column_added_to_legacy_db(tmp_path):
    path = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE beatmaps (id INTEGER PRIMARY KEY,"
                 " title TEXT, file_blob BLOB)")
    conn.commit()
    conn.close()
    db = DB(sqlite_path=path)
    db.init_schema()
    cols = {r["name"] for r in db.query("PRAGMA table_info(beatmaps)")}
    assert "file_r2_key" in cols


# ---------- migration script ----------

def load_migration_module():
    path = os.path.join(os.path.dirname(__file__), "..", "scripts",
                        "migrate_blobs_to_r2.py")
    spec = importlib.util.spec_from_file_location("migrate_blobs_to_r2",
                                                  path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_dry_run_then_apply_idempotent(tmp_path):
    migration = load_migration_module()
    app = make_app(tmp_path)  # blob-only uploads, as in production today
    client = app.test_client()
    register(client)
    package = make_biasbeatset()
    bid = upload_and_publish(client, package, "song.biasbeatset")
    db = app.extensions["db"]
    fake = FakeR2()
    logs = []

    # Dry-run: reports, but no uploads and no key written.
    stats = migration.migrate(db, client=fake, apply=False,
                              log=logs.append)
    assert stats["would_upload"] == 1 and stats["uploaded"] == 0
    assert fake.puts == [] and row_for(app, bid)["file_r2_key"] is None

    # Apply: uploads, verifies, keys the row, keeps the blob.
    stats = migration.migrate(db, client=fake, apply=True,
                              log=logs.append)
    assert stats == {"total": 1, "already_ok": 0, "uploaded": 1,
                     "would_upload": 0, "errors": 0, "blocked": 0}
    key = package_key(hashlib.sha256(package).hexdigest())
    row = row_for(app, bid)
    assert row["file_r2_key"] == key
    assert bytes(row["file_blob"]) == package  # never deleted
    assert fake.objects[key][0] == package

    # Re-run: object already verifies -> no second upload.
    stats = migration.migrate(db, client=fake, apply=True,
                              log=logs.append)
    assert stats["already_ok"] == 1 and stats["uploaded"] == 0
    assert fake.puts == [key]


def test_migration_verify_failure_leaves_key_unset(tmp_path):
    migration = load_migration_module()
    app = make_app(tmp_path)
    client = app.test_client()
    register(client)
    bid = upload_and_publish(client, make_biasbeatset(), "s.biasbeatset")
    db = app.extensions["db"]

    fake = FakeR2(fail_verify=True)
    stats = migration.migrate(db, client=fake, apply=True,
                              log=lambda *_: None)
    assert stats["errors"] == 1 and stats["uploaded"] == 0
    assert row_for(app, bid)["file_r2_key"] is None
    assert row_for(app, bid)["file_blob"] is not None


def test_migration_hash_mismatch_skipped(tmp_path):
    migration = load_migration_module()
    app = make_app(tmp_path)
    client = app.test_client()
    register(client)
    bid = upload_and_publish(client, make_biasbeatset(), "s.biasbeatset")
    db = app.extensions["db"]
    db.execute("UPDATE beatmaps SET file_hash = ? WHERE id = ?",
               ("0" * 64, bid))
    fake = FakeR2()
    stats = migration.migrate(db, client=fake, apply=True,
                              log=lambda *_: None)
    assert stats["errors"] == 1
    assert fake.puts == []
    assert row_for(app, bid)["file_r2_key"] is None


# ---------- admin in-server migration endpoint ----------

def test_admin_r2_migrate_endpoint(tmp_path):
    """Blob-only rows migrate via POST /admin/r2-migrate (server env),
    in clamped batches; downloads then redirect; blobs kept."""
    fake = FakeR2()
    app = make_app(tmp_path, fake=fake, R2_ENABLED="")
    admin = app.test_client()
    register(admin, username="Cliftan")  # ADMIN_USERNAME -> admin
    bids = []
    for title in ("Mig One", "Mig Two"):
        pkg = make_biasbeatset(title, "Artist M", creator="Cliftan")
        bids.append(upload_and_publish(admin, pkg, "song.biasbeatset"))
    assert all(row_for(app, b)["file_r2_key"] is None for b in bids)

    # Non-admin and anonymous are refused; CSRF is enforced.
    other = app.test_client()
    register(other, username="notadmin")
    assert other.post("/admin/r2-migrate", data={
        "csrf_token": csrf(other), "format": "json"}).status_code == 403
    assert app.test_client().post("/admin/r2-migrate", data={
        "format": "json"}).status_code == 403
    assert admin.post("/admin/r2-migrate", data={
        "format": "json"}).status_code == 400

    # R2 still off: explicit 409, nothing keyed.
    resp = admin.post("/admin/r2-migrate", data={
        "csrf_token": csrf(admin), "format": "json"})
    assert resp.status_code == 409
    assert resp.json["migration"]["remaining"] == 2
    assert fake.puts == []

    # Flip on (as the dashboard env flip does) and migrate 1/batch.
    app.config["R2_ENABLED"] = "1"
    resp = admin.post("/admin/r2-migrate", data={
        "csrf_token": csrf(admin), "format": "json", "limit": "1"})
    assert resp.status_code == 200
    assert resp.json["uploaded"] == 1 and resp.json["remaining"] == 1
    resp = admin.post("/admin/r2-migrate", data={
        "csrf_token": csrf(admin), "format": "json", "limit": "99"})
    assert resp.json["uploaded"] == 1 and resp.json["remaining"] == 0
    # Idempotent: nothing left to do, no extra PUTs.
    resp = admin.post("/admin/r2-migrate", data={
        "csrf_token": csrf(admin), "format": "json"})
    assert resp.json["processed"] == 0 and resp.json["remaining"] == 0
    assert len(fake.puts) == 2

    for bid in bids:
        row = row_for(app, bid)
        assert row["file_r2_key"] == package_key(
            hashlib.sha256(bytes(row["file_blob"])).hexdigest())
        assert row["file_blob"]  # fallback kept
        resp = admin.get(f"/beatmaps/{bid}/download")
        assert resp.status_code == 302
        assert resp.headers["Location"].startswith(
            "https://fake-r2.example/packages/")

    # Usage JSON carries migration counts, no secrets.
    usage = admin.get("/admin/r2-usage.json").json
    assert usage["migration"] == {"total": 2, "keyed": 2,
                                   "remaining": 0}
    # Admin page shows the button/status.
    html = admin.get("/admin").data.decode()
    assert "Migrate existing packages to R2" in html
    assert "2 of 2 package(s) in R2" in html


def test_admin_r2_migrate_error_row_keeps_blob(tmp_path):
    fake = FakeR2(fail_verify=True)
    app = make_app(tmp_path, fake=fake, R2_ENABLED="")
    admin = app.test_client()
    register(admin, username="Cliftan")
    pkg = make_biasbeatset("Mig Fail", "Artist M", creator="Cliftan")
    bid = upload_and_publish(admin, pkg, "song.biasbeatset")
    app.config["R2_ENABLED"] = "1"
    resp = admin.post("/admin/r2-migrate", data={
        "csrf_token": csrf(admin), "format": "json"})
    assert resp.status_code == 200
    assert resp.json["errors"] == 1 and resp.json["remaining"] == 1
    row = row_for(app, bid)
    assert row["file_r2_key"] is None
    assert bytes(row["file_blob"]) == pkg
    resp = admin.get(f"/beatmaps/{bid}/download")
    assert resp.status_code == 200 and resp.data == pkg
