#!/usr/bin/env python3
"""Periodic R2/upload guard check (cron / Render job / manual).

Reads internal counters from the database (DATABASE_URL or
SQLITE_PATH) and reports guard levels. Exit codes for schedulers:
0 = ok, 2 = warn, 3 = hard cap reached. Internal counters cannot
see Cloudflare dashboard usage — pair this with Cloudflare billing
alerts and a monthly dashboard glance (see R2-MIGRATION.md).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db import DB  # noqa: E402
from r2_guard import GuardConfig, R2Guard  # noqa: E402
from upload_guard import UploadGuard, UploadGuardConfig  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true",
                        help="machine-readable output")
    args = parser.parse_args(argv)
    db = DB()
    db.init_schema()
    r2 = R2Guard(db, GuardConfig.from_env()).status()
    upload = UploadGuard(db, UploadGuardConfig.from_env()).status()
    upload.pop("open_alerts", None)
    report = {"r2": r2, "upload": upload}
    levels = [r2["level"], upload["level"]]
    code = 3 if "hard" in levels else 2 if "warn" in levels else 0
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"R2 {r2['month']}: level={r2['level']} "
              f"storage={r2['storage_bytes_catalogued']}/"
              f"{r2['storage_hard_bytes']}B "
              f"class_a={r2['class_a_ops']}/{r2['class_a_hard']} "
              f"class_b={r2['class_b_ops']}/{r2['class_b_hard']} "
              f"blocked_writes={r2['blocked_writes']} "
              f"blocked_downloads={r2['blocked_downloads']}")
        print(f"Uploads: level={upload['level']} "
              f"global_storage={upload['global_storage_bytes']}/"
              f"{upload['global_hard_bytes']}B")
        print(r2["note"])
    return code


if __name__ == "__main__":
    sys.exit(main())
