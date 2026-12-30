"""Free-tier guardrails for Cloudflare R2 usage.

Cloudflare has no hard spend cap, so the app keeps its own monthly
counters and stops using R2 *before* the free allowance is reached:

* Storage (distinct catalogued objects) hard cap: 9 GB of 10 GB free.
* Class A ops (PUT/list/write): hard cap 900k of 1M free/month.
* Class B ops (GET/HEAD/read): hard cap 9M of 10M free/month.
* Warnings start at 70% of the free allowance.

When a cap would be crossed the caller falls back to the DB blob:
uploads still succeed blob-only and downloads serve the blob instead
of minting a presigned URL. Counters are reserved atomically in the
database *before* the R2 operation, so concurrent workers cannot race
past a cap, and a failed request still counts (Cloudflare may bill it).

Caveats, by design: counters only see operations this app/script
makes. Dashboard browsing, other tools sharing the bucket, orphaned
objects from deleted listings, and a Cloudflare billing cycle that
does not align with the UTC calendar month are not visible here.
That is why caps sit at 90% and billing alerts are still required
(see R2-MIGRATION.md). Storage is estimated from distinct
``file_r2_key`` rows, so orphans make real usage higher than shown.
"""
import os
from datetime import datetime, timezone

FREE_STORAGE_BYTES = 10_000_000_000
FREE_CLASS_A_OPS = 1_000_000
FREE_CLASS_B_OPS = 10_000_000

_COUNTERS = (
    "class_a_ops", "class_b_ops", "presigned_downloads", "put_ops",
    "head_ops", "bytes_uploaded", "blocked_writes", "blocked_downloads",
)


def _int(value, default):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


class GuardConfig:
    """Guard thresholds; env-overridable, clamped to the free tier."""

    def __init__(self, enabled=True, storage_warn_bytes=None,
                 storage_hard_bytes=None, class_a_warn=None,
                 class_a_hard=None, class_b_warn=None, class_b_hard=None):
        from r2_storage import env_flag
        self.enabled = env_flag(enabled) if not isinstance(enabled, bool) \
            else enabled
        self.storage_warn_bytes = min(
            _int(storage_warn_bytes, int(FREE_STORAGE_BYTES * 0.70)),
            FREE_STORAGE_BYTES)
        self.storage_hard_bytes = min(
            _int(storage_hard_bytes, int(FREE_STORAGE_BYTES * 0.90)),
            FREE_STORAGE_BYTES)
        self.class_a_warn = min(_int(class_a_warn, 700_000),
                                FREE_CLASS_A_OPS)
        self.class_a_hard = min(_int(class_a_hard, 900_000),
                                FREE_CLASS_A_OPS)
        self.class_b_warn = min(_int(class_b_warn, 7_000_000),
                                FREE_CLASS_B_OPS)
        self.class_b_hard = min(_int(class_b_hard, 9_000_000),
                                FREE_CLASS_B_OPS)
        # A warn above its hard cap is meaningless; pull it down.
        self.storage_warn_bytes = min(self.storage_warn_bytes,
                                      self.storage_hard_bytes)
        self.class_a_warn = min(self.class_a_warn, self.class_a_hard)
        self.class_b_warn = min(self.class_b_warn, self.class_b_hard)

    @classmethod
    def from_mapping(cls, cfg):
        get = cfg.get
        return cls(
            enabled=get("R2_GUARD_ENABLED", "1"),
            storage_warn_bytes=get("R2_GUARD_STORAGE_WARN_BYTES"),
            storage_hard_bytes=get("R2_GUARD_STORAGE_HARD_BYTES"),
            class_a_warn=get("R2_GUARD_CLASS_A_WARN"),
            class_a_hard=get("R2_GUARD_CLASS_A_HARD"),
            class_b_warn=get("R2_GUARD_CLASS_B_WARN"),
            class_b_hard=get("R2_GUARD_CLASS_B_HARD"))

    @classmethod
    def from_env(cls, env=None):
        return cls.from_mapping(os.environ if env is None else env)


def current_month(now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).strftime("%Y-%m")


class R2Guard:
    """Monthly counters + cap checks backed by the app database."""

    def __init__(self, db, config=None, now_fn=None):
        self.db = db
        self.config = config or GuardConfig()
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    # ----- storage estimate -----
    def catalogued_storage_bytes(self):
        """Bytes of distinct R2 objects the catalog points at.

        Content-addressed keys may be shared by several rows; count
        each key once (max file_size wins if rows disagree). Orphaned
        objects are invisible here — see module docstring.
        """
        row = self.db.query_one(
            "SELECT COALESCE(SUM(sz), 0) AS total FROM ("
            " SELECT MAX(file_size) AS sz FROM beatmaps"
            " WHERE file_r2_key IS NOT NULL GROUP BY file_r2_key) s")
        return int(row["total"] or 0) if row else 0

    def key_catalogued(self, key):
        return bool(self.db.query_one(
            "SELECT id FROM beatmaps WHERE file_r2_key = ? LIMIT 1",
            (key,)))

    # ----- counters -----
    def _ensure_month(self, conn, month):
        ph = "%s" if self.db.is_postgres else "?"
        conn.execute(
            f"INSERT INTO r2_usage_monthly (month) VALUES ({ph})"
            " ON CONFLICT (month) DO NOTHING", (month,))

    def counters(self, month=None):
        month = month or current_month(self._now_fn())
        row = self.db.query_one(
            "SELECT * FROM r2_usage_monthly WHERE month = ?", (month,))
        out = {name: 0 for name in _COUNTERS}
        if row:
            for name in _COUNTERS:
                out[name] = int(row.get(name) or 0)
        out["month"] = month
        return out

    def _reserve(self, deltas, caps):
        """Atomically add deltas iff every capped counter stays <= cap.

        deltas/caps: {counter: amount}. Returns True when reserved.
        The conditional UPDATE is the race guard: two workers cannot
        both reserve past a cap.
        """
        month = current_month(self._now_fn())
        ph = "%s" if self.db.is_postgres else "?"
        sets = ", ".join(f"{name} = {name} + {ph}" for name in deltas)
        conds = " AND ".join(f"{name} + {ph} <= {ph}" for name in caps)
        # SQL order: SET deltas, updated_at, month, then cap checks.
        params = list(deltas.values()) + [
            self._now_fn().isoformat(), month]
        for name, cap in caps.items():
            params += [deltas.get(name, 0), cap]
        conn = self.db.connect()
        try:
            self._ensure_month(conn, month)
            cur = conn.execute(
                f"UPDATE r2_usage_monthly SET {sets},"
                f" updated_at = {ph} WHERE month = {ph}"
                + (f" AND {conds}" if conds else ""),
                tuple(params))
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def _bump(self, name):
        month = current_month(self._now_fn())
        ph = "%s" if self.db.is_postgres else "?"
        conn = self.db.connect()
        try:
            self._ensure_month(conn, month)
            conn.execute(
                f"UPDATE r2_usage_monthly SET {name} = {name} + 1,"
                f" updated_at = {ph} WHERE month = {ph}",
                (self._now_fn().isoformat(), month))
            conn.commit()
        finally:
            conn.close()

    # ----- decisions -----
    def reserve_write(self, key, size):
        """Reserve one PUT (Class A) + verify HEAD (Class B).

        Returns (allowed, reason). Blocked writes must fall back to
        the DB blob; the upload itself never fails.
        """
        if not self.config.enabled:
            return True, "guard disabled"
        cfg = self.config
        if not self.key_catalogued(key):
            projected = self.catalogued_storage_bytes() + int(size)
            if projected > cfg.storage_hard_bytes:
                self._bump("blocked_writes")
                return False, (
                    f"storage guard: projected {projected} bytes > "
                    f"hard cap {cfg.storage_hard_bytes}")
        ok = self._reserve(
            {"class_a_ops": 1, "class_b_ops": 1, "put_ops": 1,
             "head_ops": 1, "bytes_uploaded": int(size)},
            {"class_a_ops": cfg.class_a_hard,
             "class_b_ops": cfg.class_b_hard})
        if not ok:
            self._bump("blocked_writes")
            return False, "monthly ops guard: hard cap reached"
        return True, "ok"

    def reserve_head(self):
        """Reserve a lone HEAD (migration verify). (allowed, reason)"""
        if not self.config.enabled:
            return True, "guard disabled"
        ok = self._reserve(
            {"class_b_ops": 1, "head_ops": 1},
            {"class_b_ops": self.config.class_b_hard})
        if not ok:
            self._bump("blocked_writes")
            return False, "monthly Class B guard: hard cap reached"
        return True, "ok"

    def reserve_download(self):
        """Reserve one presigned GET (Class B when fetched).

        Blocked downloads serve the DB blob instead. Counting at
        presign time is conservative: an unfetched URL still counts.
        """
        if not self.config.enabled:
            return True, "guard disabled"
        ok = self._reserve(
            {"class_b_ops": 1, "presigned_downloads": 1},
            {"class_b_ops": self.config.class_b_hard})
        if not ok:
            self._bump("blocked_downloads")
            return False, "monthly Class B guard: hard cap reached"
        return True, "ok"

    # ----- status -----
    def status(self):
        cfg = self.config
        counters = self.counters()
        storage = self.catalogued_storage_bytes()

        def level(value, warn, hard):
            if value >= hard:
                return "hard"
            if value >= warn:
                return "warn"
            return "ok"

        levels = {
            "storage": level(storage, cfg.storage_warn_bytes,
                             cfg.storage_hard_bytes),
            "class_a": level(counters["class_a_ops"], cfg.class_a_warn,
                             cfg.class_a_hard),
            "class_b": level(counters["class_b_ops"], cfg.class_b_warn,
                             cfg.class_b_hard),
        }
        overall = ("hard" if "hard" in levels.values()
                   else "warn" if "warn" in levels.values() else "ok")
        return {
            "month": counters["month"],
            "guard_enabled": cfg.enabled,
            "level": overall,
            "levels": levels,
            "storage_bytes_catalogued": storage,
            "storage_warn_bytes": cfg.storage_warn_bytes,
            "storage_hard_bytes": cfg.storage_hard_bytes,
            "storage_free_bytes": FREE_STORAGE_BYTES,
            "class_a_ops": counters["class_a_ops"],
            "class_a_warn": cfg.class_a_warn,
            "class_a_hard": cfg.class_a_hard,
            "class_a_free": FREE_CLASS_A_OPS,
            "class_b_ops": counters["class_b_ops"],
            "class_b_warn": cfg.class_b_warn,
            "class_b_hard": cfg.class_b_hard,
            "class_b_free": FREE_CLASS_B_OPS,
            "presigned_downloads": counters["presigned_downloads"],
            "put_ops": counters["put_ops"],
            "head_ops": counters["head_ops"],
            "bytes_uploaded": counters["bytes_uploaded"],
            "blocked_writes": counters["blocked_writes"],
            "blocked_downloads": counters["blocked_downloads"],
            "note": ("Internal counters only: dashboard/other-tool ops, "
                     "orphaned objects and billing-cycle offset are "
                     "not visible. Keep Cloudflare billing alerts on."),
        }
