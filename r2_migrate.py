"""Shared DB-blob -> Cloudflare R2 package migration logic.

Used by both ``scripts/migrate_blobs_to_r2.py`` (operator shell) and
the admin-only ``POST /admin/r2-migrate`` endpoint (runs inside the
web service, where the R2 credentials already live as env vars, so
nobody has to copy secrets to a laptop).

Safety properties (see R2-MIGRATION.md):

* Objects are content-addressed: ``packages/<sha256>.biasbeatset``.
* A row's ``file_r2_key`` is written only after the object verifies
  in R2 (HEAD: size + SHA-256 metadata).
* ``file_blob`` is never deleted or modified — it stays the
  fallback/rollback path.
* Guardrails reserve Class A/B ops before each request; blocked
  rows are skipped untouched.
* One package blob in memory at a time.
"""
import hashlib

from r2_storage import R2Error, package_key


def migration_status(db):
    """Counts for the admin page / usage JSON. Metadata only —
    never selects blob bytes (every row holds its package as a DB
    blob, an R2 key, or both, so unkeyed == still blob-only)."""
    row = db.query_one(
        "SELECT COUNT(*) AS total,"
        " SUM(CASE WHEN file_r2_key IS NOT NULL THEN 1 ELSE 0 END)"
        "   AS keyed"
        " FROM beatmaps")
    total = int(row["total"] or 0) if row else 0
    keyed = int(row["keyed"] or 0) if row else 0
    return {"total": total, "keyed": keyed,
            "remaining": total - keyed}


def candidate_rows(db, limit=None, unkeyed_only=False):
    """Rows that still have a package blob (metadata only — blob
    bytes are loaded one row at a time during apply)."""
    sql = ("SELECT id, file_name, file_size, file_hash, file_r2_key,"
           " content_type, LENGTH(file_blob) AS blob_len"
           " FROM beatmaps WHERE file_blob IS NOT NULL")
    if unkeyed_only:
        sql += " AND file_r2_key IS NULL"
    sql += " ORDER BY id ASC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return db.query(sql)


def migrate_rows(db, client, guard, rows, log=lambda *_: None):
    """Upload+verify+key the given candidate rows. Returns stats.

    ``client`` is an R2Client (or test fake); ``guard`` an R2Guard.
    Rows that fail keep their old key (usually NULL) and their blob.
    """
    stats = {"total": 0, "already_ok": 0, "uploaded": 0,
             "errors": 0, "blocked": 0}
    for row in rows:
        stats["total"] += 1
        bid = row["id"]
        full = db.query_one(
            "SELECT file_blob FROM beatmaps WHERE id = ?", (bid,))
        blob = bytes(full["file_blob"]) if full and full["file_blob"] \
            else None
        del full
        if not blob:
            stats["errors"] += 1
            log(f"#{bid}: ERROR blob vanished or empty; skipped")
            continue
        digest = hashlib.sha256(blob).hexdigest()
        if row["file_hash"] and row["file_hash"].lower() != digest:
            stats["errors"] += 1
            log(f"#{bid}: ERROR stored file_hash does not match blob; "
                "skipped (investigate before migrating this row)")
            del blob
            continue
        key = package_key(digest)
        # Guardrails: a lone verify HEAD counts Class B; an upload
        # reserves PUT+HEAD and checks projected storage. Blocked
        # rows keep their blob/key untouched and are reported.
        allowed, reason = guard.reserve_head()
        if not allowed:
            stats["blocked"] += 1
            log(f"#{bid}: BLOCKED by R2 guard ({reason}); skipped")
            del blob
            continue
        try:
            if client.verify_object(key, len(blob), digest):
                stats["already_ok"] += 1
                action = "already in R2, verified"
            else:
                allowed, reason = guard.reserve_write(key, len(blob))
                if not allowed:
                    stats["blocked"] += 1
                    log(f"#{bid}: BLOCKED by R2 guard ({reason}); "
                        "skipped, blob kept")
                    del blob
                    continue
                client.put_object(
                    key, blob,
                    content_type=row["content_type"]
                    or "application/octet-stream",
                    sha256_hex=digest)
                if not client.verify_object(key, len(blob), digest):
                    raise R2Error(f"verify failed after PUT {key}")
                stats["uploaded"] += 1
                action = "uploaded + verified"
        except Exception as exc:
            stats["errors"] += 1
            log(f"#{bid}: ERROR {exc}; file_r2_key left unchanged")
            del blob
            continue
        del blob
        # Only now — object verified in R2 — point the row at it.
        # file_blob is deliberately untouched.
        db.execute(
            "UPDATE beatmaps SET file_r2_key = ?,"
            " file_hash = COALESCE(file_hash, ?) WHERE id = ?",
            (key, digest, bid))
        log(f"#{bid}: {action} -> {key}")
    return stats


def migrate_batch(db, client, guard, limit=3, log=lambda *_: None):
    """Migrate at most ``limit`` still-unkeyed rows (admin endpoint).

    Small batches keep each HTTP request well inside worker
    timeouts; the admin page loops until ``remaining`` hits 0.
    Idempotent: keyed rows are not candidates, and an object that
    already exists in R2 verifies without a re-upload.
    """
    rows = candidate_rows(db, limit=limit, unkeyed_only=True)
    stats = migrate_rows(db, client, guard, rows, log=log)
    stats["processed"] = stats.pop("total")
    stats.update(migration_status(db))
    return stats
