#!/usr/bin/env python3
"""Copy package blobs from the database to Cloudflare R2.

Safe by design (see R2-MIGRATION.md):

* Dry-run by default: reports what would happen, touches neither
  R2 nor the database, and needs no R2 credentials.
* ``--apply`` uploads each package to its content-addressed key
  ``packages/<sha256>.biasbeatset``, verifies it with a HEAD
  (size + sha256 metadata), and only then records ``file_r2_key``
  on the row. A row whose upload/verify fails keeps its old key
  (usually NULL) and is reported as an error.
* Idempotent: re-running skips rows whose object already verifies
  (no re-upload); a missing/corrupt object is re-PUT to the same
  key with the identical bytes.
* Never deletes or modifies ``file_blob`` — the blob remains the
  fallback/rollback path. Dropping blobs is a separate, later,
  manual decision (R2_DROP_BLOB_AFTER_UPLOAD only affects new
  uploads).
* One package in memory at a time.

Credentials come from the environment (R2_ACCOUNT_ID,
R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET) and the database
from DATABASE_URL (Neon) or SQLITE_PATH. R2_ENABLED is NOT required
for --apply — running this script is the explicit intent — but
downloads only redirect to R2 once the web service has
R2_ENABLED=1. Nothing secret is printed.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db import DB  # noqa: E402
from r2_guard import GuardConfig, R2Guard  # noqa: E402
from r2_migrate import candidate_rows, migrate_rows  # noqa: E402,F401
from r2_storage import R2Client, R2Config, package_key  # noqa: E402


def migrate(db, client=None, apply=False, limit=None, log=print, guard=None):
    """Run the migration; returns a stats dict.

    ``client`` is required when apply=True (injectable for tests).
    """
    stats = {"total": 0, "already_ok": 0, "uploaded": 0,
             "would_upload": 0, "errors": 0, "blocked": 0}
    for row in candidate_rows(db, limit=limit):
        stats["total"] += 1
        bid = row["id"]
        if not apply:
            # Dry-run: no network, no writes. The expected key is
            # known when file_hash is recorded; legacy rows without
            # a hash get theirs computed from the blob on --apply.
            digest = (row["file_hash"] or "").lower()
            try:
                expected = package_key(digest) if digest else None
            except ValueError:
                expected = None
            if expected and row["file_r2_key"] == expected:
                stats["already_ok"] += 1
                log(f"#{bid}: already keyed {expected} "
                    "(would verify HEAD on --apply)")
            else:
                stats["would_upload"] += 1
                log(f"#{bid}: would upload {row['blob_len']} bytes"
                    + (f" to {expected}" if expected
                       else " (key computed from blob on --apply)"))
            continue

        # --- apply: shared logic in r2_migrate.migrate_rows ---
        guard = guard or R2Guard(db, GuardConfig.from_env())
        sub = migrate_rows(db, client, guard, [row], log=log)
        for k in ("already_ok", "uploaded", "errors", "blocked"):
            stats[k] += sub[k]
    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true",
                        help="actually upload + record keys "
                             "(default: dry-run report only)")
    parser.add_argument("--limit", type=int, default=None,
                        help="process at most N rows (smoke test)")
    args = parser.parse_args(argv)

    db = DB()
    db.init_schema()  # adds file_r2_key to legacy databases
    client = None
    if args.apply:
        config = R2Config.from_env()
        if not config.configured:
            print("ERROR: --apply needs R2 credentials; missing: "
                  + ", ".join(config.missing()), file=sys.stderr)
            return 2
        if not config.enabled_flag:
            print("NOTE: R2_ENABLED is not set — objects will be "
                  "uploaded and keyed, but the web service will keep "
                  "serving DB blobs until R2_ENABLED=1 there.")
        client = R2Client(config)
    else:
        print("DRY RUN — no uploads, no database writes. "
              "Re-run with --apply to migrate.")

    stats = migrate(db, client=client, apply=args.apply,
                    limit=args.limit)
    print("summary: " + ", ".join(f"{k}={v}" for k, v in stats.items()))
    if not args.apply and stats["would_upload"]:
        print("next: set R2_* env vars, then re-run with --apply")
    return 1 if stats["errors"] or stats["blocked"] else 0


if __name__ == "__main__":
    sys.exit(main())
