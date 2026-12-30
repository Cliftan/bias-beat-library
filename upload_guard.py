"""Upload abuse protections: quotas, global cap, admin alerts.

Defaults are deliberately generous for a small community library but
bound the damage one account (or a signup flood) can do to storage:

* Established accounts: 50 publishes/replaces and 1 GB per UTC day.
* New accounts (< 7 days): 10 and 250 MB per day.
* Admins are exempt from per-user quotas (bulk catalog work), never
  from the global storage cap or package/duration limits.
* Global cap: 9 GB of distinct package bytes (warn at 7 GB). At the
  cap, new unique packages stop; exact duplicates are still deduped.
* Package max 25 MB (parsing.MAX_UPLOAD_BYTES) and chart/audio
  duration max 10 minutes, checked in app.py.

Quota is reserved atomically in upload_usage_daily before publish,
so concurrent requests cannot race past it. A failed publish still
counts — conservative on purpose. Blocked attempts and cap warnings
write deduped rows to admin_alerts, shown on /admin.
"""
import os
from datetime import datetime, timezone


def _int(value, default):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


class UploadGuardConfig:
    def __init__(self, daily_count=50, daily_bytes=1024 * 1024 * 1024,
                 new_account_days=7, new_daily_count=10,
                 new_daily_bytes=250 * 1024 * 1024,
                 hourly_count=60, new_hourly_count=20,
                 max_duration_sec=600,
                 global_warn_bytes=7_000_000_000,
                 global_hard_bytes=9_000_000_000):
        self.daily_count = max(1, _int(daily_count, 50))
        self.daily_bytes = max(1, _int(daily_bytes, 1024 * 1024 * 1024))
        self.new_account_days = max(0, _int(new_account_days, 7))
        self.new_daily_count = max(1, _int(new_daily_count, 10))
        self.new_daily_bytes = max(1, _int(new_daily_bytes,
                                           250 * 1024 * 1024))
        self.hourly_count = max(1, _int(hourly_count, 60))
        self.new_hourly_count = max(1, _int(new_hourly_count, 20))
        self.max_duration_sec = max(1, _int(max_duration_sec, 600))
        self.global_hard_bytes = max(1, _int(global_hard_bytes,
                                             9_000_000_000))
        self.global_warn_bytes = min(
            max(1, _int(global_warn_bytes, 7_000_000_000)),
            self.global_hard_bytes)

    @classmethod
    def from_mapping(cls, cfg):
        g = cfg.get
        return cls(
            daily_count=g("UPLOAD_DAILY_COUNT"),
            daily_bytes=g("UPLOAD_DAILY_BYTES"),
            new_account_days=g("UPLOAD_NEW_ACCOUNT_DAYS"),
            new_daily_count=g("UPLOAD_NEW_DAILY_COUNT"),
            new_daily_bytes=g("UPLOAD_NEW_DAILY_BYTES"),
            hourly_count=g("UPLOAD_HOURLY_COUNT"),
            new_hourly_count=g("UPLOAD_NEW_HOURLY_COUNT"),
            max_duration_sec=g("UPLOAD_MAX_DURATION_SEC"),
            global_warn_bytes=g("UPLOAD_GLOBAL_WARN_BYTES"),
            global_hard_bytes=g("UPLOAD_GLOBAL_HARD_BYTES"))

    @classmethod
    def from_env(cls, env=None):
        return cls.from_mapping(os.environ if env is None else env)


def _parse_time(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None \
        else dt.astimezone(timezone.utc)


class UploadGuard:
    def __init__(self, db, config=None, now_fn=None):
        self.db = db
        self.config = config or UploadGuardConfig()
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def is_new_account(self, user):
        created = _parse_time(user.get("created_at")) if user else None
        if created is None:
            return True  # unknown age: treat as new, safer
        age_days = (self._now_fn() - created).total_seconds() / 86400
        return age_days < self.config.new_account_days

    def limits_for(self, user):
        cfg = self.config
        if user and user.get("is_admin"):
            return {"admin_exempt": True, "new_account": False,
                    "daily_count": None, "daily_bytes": None,
                    "hourly_count": None}
        new = self.is_new_account(user)
        return {
            "admin_exempt": False, "new_account": new,
            "daily_count": cfg.new_daily_count if new else cfg.daily_count,
            "daily_bytes": cfg.new_daily_bytes if new else cfg.daily_bytes,
            "hourly_count": (cfg.new_hourly_count if new
                             else cfg.hourly_count)}

    def global_storage_bytes(self):
        """Distinct package bytes in the catalog (hash-deduped)."""
        row = self.db.query_one(
            "SELECT COALESCE(SUM(sz), 0) AS total FROM ("
            " SELECT MAX(file_size) AS sz FROM beatmaps"
            " WHERE file_hash IS NOT NULL GROUP BY file_hash) s")
        return int(row["total"] or 0) if row else 0

    def alert(self, kind, message):
        """Deduped admin alert: one unresolved row per kind per day."""
        day = self._now_fn().strftime("%Y-%m-%d")
        existing = self.db.query_one(
            "SELECT id FROM admin_alerts WHERE kind = ? AND resolved = 0"
            " AND substr(created_at, 1, 10) = ?", (kind, day))
        if existing:
            return False
        self.db.execute(
            "INSERT INTO admin_alerts (kind, message, created_at, resolved)"
            " VALUES (?, ?, ?, 0)",
            (kind, str(message)[:500], self._now_fn().isoformat()))
        return True

    def reserve(self, user, size, digest=None, replacing_id=None):
        """Reserve one publish/replace. Returns (allowed, reason).

        Exact-duplicate hashes are the caller's dedupe job and should
        not reach here; a hash already catalogued under another row
        adds no global storage, so it is not charged to the cap.
        """
        cfg = self.config
        size = int(size)
        already = False
        if digest:
            row = self.db.query_one(
                "SELECT id FROM beatmaps WHERE file_hash = ? LIMIT 1",
                (digest,))
            already = bool(row) and row["id"] != replacing_id
        if not already:
            projected = self.global_storage_bytes() + size
            if projected > cfg.global_hard_bytes:
                self.alert("global_storage_hard",
                           f"Global storage cap reached: projected "
                           f"{projected} > {cfg.global_hard_bytes} bytes; "
                           f"new unique uploads stopped.")
                return False, ("Library storage is full for now — "
                               "new uploads are paused.")
            if projected >= cfg.global_warn_bytes:
                self.alert("global_storage_warn",
                           f"Global storage at {projected} bytes "
                           f"(warn {cfg.global_warn_bytes}, hard "
                           f"{cfg.global_hard_bytes}).")
        limits = self.limits_for(user)
        if limits["admin_exempt"]:
            return True, "ok (admin)"
        day = self._now_fn().strftime("%Y-%m-%d")
        ph = "%s" if self.db.is_postgres else "?"
        conn = self.db.connect()
        try:
            conn.execute(
                f"INSERT INTO upload_usage_daily (user_id, day)"
                f" VALUES ({ph}, {ph})"
                " ON CONFLICT (user_id, day) DO NOTHING",
                (user["id"], day))
            cur = conn.execute(
                f"UPDATE upload_usage_daily SET uploads = uploads + 1,"
                f" bytes = bytes + {ph} WHERE user_id = {ph} AND day = {ph}"
                f" AND uploads + 1 <= {ph} AND bytes + {ph} <= {ph}",
                (size, user["id"], day, limits["daily_count"], size,
                 limits["daily_bytes"]))
            conn.commit()
            allowed = cur.rowcount == 1
        finally:
            conn.close()
        if not allowed:
            kind = ("new_account_quota" if limits["new_account"]
                    else "user_quota")
            self.alert(kind,
                       f"User {user.get('username')} hit daily upload "
                       f"quota ({limits['daily_count']} files / "
                       f"{limits['daily_bytes']} bytes).")
            return False, ("Daily upload limit reached "
                           f"({limits['daily_count']} files / "
                           f"{limits['daily_bytes'] // (1024 * 1024)} MB"
                           + (" for new accounts" if limits["new_account"]
                              else "") + "). Try again tomorrow.")
        return True, "ok"

    def status(self):
        cfg = self.config
        storage = self.global_storage_bytes()
        level = ("hard" if storage >= cfg.global_hard_bytes
                 else "warn" if storage >= cfg.global_warn_bytes
                 else "ok")
        alerts = self.db.query(
            "SELECT id, kind, message, created_at FROM admin_alerts"
            " WHERE resolved = 0 ORDER BY id DESC LIMIT 20")
        return {
            "level": level,
            "global_storage_bytes": storage,
            "global_warn_bytes": cfg.global_warn_bytes,
            "global_hard_bytes": cfg.global_hard_bytes,
            "daily_count": cfg.daily_count,
            "daily_bytes": cfg.daily_bytes,
            "new_account_days": cfg.new_account_days,
            "new_daily_count": cfg.new_daily_count,
            "new_daily_bytes": cfg.new_daily_bytes,
            "hourly_count": cfg.hourly_count,
            "new_hourly_count": cfg.new_hourly_count,
            "max_duration_sec": cfg.max_duration_sec,
            "open_alerts": alerts,
        }
