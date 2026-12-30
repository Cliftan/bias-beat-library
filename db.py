"""Dual database layer: Postgres (DATABASE_URL set) or SQLite.

All SQL in the app is written with ``?`` placeholders and a small
portable subset; this module translates for psycopg when needed.
Rows are returned as plain dicts on both backends.
"""
import os
import sqlite3


class DB:
    def __init__(self, database_url=None, sqlite_path=None):
        self.database_url = database_url or os.environ.get("DATABASE_URL") or None
        self.sqlite_path = sqlite_path or os.environ.get(
            "SQLITE_PATH", os.path.join(os.path.dirname(__file__), "biasbeat.db"))
        self.is_postgres = bool(self.database_url)

    def connect(self):
        if self.is_postgres:
            import psycopg
            from psycopg.rows import dict_row
            url = self.database_url
            if url.startswith("postgres://"):
                url = "postgresql://" + url[len("postgres://"):]
            return psycopg.connect(url, row_factory=dict_row)
        conn = sqlite3.connect(self.sqlite_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _sql(self, sql):
        if self.is_postgres:
            return sql.replace("?", "%s")
        return sql

    @staticmethod
    def _rows(cursor):
        out = []
        for row in cursor.fetchall():
            d = dict(row)
            for k, v in d.items():
                if isinstance(v, memoryview):
                    d[k] = v.tobytes()
            out.append(d)
        return out

    def query(self, sql, params=()):
        conn = self.connect()
        try:
            cur = conn.execute(self._sql(sql), tuple(params))
            return self._rows(cur)
        finally:
            conn.close()

    def query_one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql, params=()):
        """Run a write; returns last inserted id when available."""
        conn = self.connect()
        try:
            cur = conn.execute(self._sql(sql), tuple(params))
            conn.commit()
            return cur.lastrowid if not self.is_postgres else None
        finally:
            conn.close()

    def insert(self, sql, params=()):
        """INSERT ... and return the new row id on both backends."""
        conn = self.connect()
        try:
            if self.is_postgres:
                cur = conn.execute(self._sql(sql) + " RETURNING id", tuple(params))
                new_id = cur.fetchone()["id"]
            else:
                cur = conn.execute(sql, tuple(params))
                new_id = cur.lastrowid
            conn.commit()
            return new_id
        finally:
            conn.close()

    def blob(self, data):
        if data is None:
            return None
        if self.is_postgres:
            import psycopg
            return psycopg.Binary(data)
        return sqlite3.Binary(data)

    def init_schema(self):
        pk = "SERIAL PRIMARY KEY" if self.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        blob = "BYTEA" if self.is_postgres else "BLOB"
        # Postgres REAL is float4 (98.76 -> 98.760002... in JSON);
        # accuracy/rate need float8 there. SQLite REAL is already 8.
        float8 = "DOUBLE PRECISION" if self.is_postgres else "REAL"
        statements = [
            f"""CREATE TABLE IF NOT EXISTS users (
                id {pk},
                username TEXT NOT NULL,
                username_lower TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )""",
            f"""CREATE TABLE IF NOT EXISTS beatmaps (
                id {pk},
                owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                mapper_name TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                artist TEXT NOT NULL DEFAULT '',
                genre TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'Community',
                tags TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                bpm REAL NOT NULL DEFAULT 0,
                length_sec INTEGER NOT NULL DEFAULT 0,
                file_name TEXT,
                file_blob {blob},
                file_size INTEGER NOT NULL DEFAULT 0,
                file_hash TEXT,
                file_r2_key TEXT,
                content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                has_audio INTEGER NOT NULL DEFAULT 0,
                audio_name TEXT,
                audio_mime TEXT,
                audio_size INTEGER NOT NULL DEFAULT 0,
                audio_checked INTEGER NOT NULL DEFAULT 0,
                preview_blob {blob},
                preview_size INTEGER NOT NULL DEFAULT 0,
                preview_checked INTEGER NOT NULL DEFAULT 0,
                cover_blob {blob},
                cover_mime TEXT,
                cover_size INTEGER NOT NULL DEFAULT 0,
                cover_hash TEXT,
                cover_checked INTEGER NOT NULL DEFAULT 0,
                external_url TEXT,
                seed_key TEXT UNIQUE,
                hidden INTEGER NOT NULL DEFAULT 0,
                downloads INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""",
            f"""CREATE TABLE IF NOT EXISTS difficulties (
                id {pk},
                beatmap_id INTEGER NOT NULL REFERENCES beatmaps(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                keys INTEGER NOT NULL DEFAULT 4,
                star_rating REAL NOT NULL DEFAULT 0,
                note_count INTEGER NOT NULL DEFAULT 0,
                -- Theoretical score ceiling (parsing._score_bounds).
                -- 0 = legacy row, backfilled lazily on first score
                -- submission for that difficulty.
                max_score INTEGER NOT NULL DEFAULT 0,
                -- Hold-note count; -1 = unknown (legacy row).
                hold_count INTEGER NOT NULL DEFAULT -1
            )""",
            # Leaderboard best scores: one row per user per
            # beatmap+difficulty (name+keys; difficulty rows are
            # deleted/reinserted on replace, so no FK to them).
            f"""CREATE TABLE IF NOT EXISTS scores (
                id {pk},
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                beatmap_id INTEGER NOT NULL REFERENCES beatmaps(id) ON DELETE CASCADE,
                difficulty_name TEXT NOT NULL,
                keys INTEGER NOT NULL,
                note_count INTEGER NOT NULL DEFAULT 0,
                score INTEGER NOT NULL,
                accuracy {float8} NOT NULL,
                max_combo INTEGER NOT NULL DEFAULT 0,
                grade TEXT NOT NULL DEFAULT '',
                counts_json TEXT NOT NULL DEFAULT '{{}}',
                rate {float8} NOT NULL DEFAULT 1,
                mods_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (user_id, beatmap_id, difficulty_name, keys)
            )""",
            # Game-client API tokens: only the SHA-256 hash is stored.
            f"""CREATE TABLE IF NOT EXISTS api_tokens (
                id {pk},
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS favourites (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                beatmap_id INTEGER NOT NULL REFERENCES beatmaps(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                PRIMARY KEY (user_id, beatmap_id)
            )""",
            f"""CREATE TABLE IF NOT EXISTS reports (
                id {pk},
                beatmap_id INTEGER NOT NULL REFERENCES beatmaps(id) ON DELETE CASCADE,
                reporter_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL
            )""",
            # Persistent key/value markers for one-time boot jobs
            # (e.g. the Dec 2026 full catalog wipe in seed.py), so a
            # job runs exactly once across restarts/deploys.
            """CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )""",
            # Monthly Cloudflare R2 usage counters for the free-tier
            # guardrails (r2_guard.py). One row per UTC month; ops are
            # reserved before the R2 call so caps cannot be raced.
            """CREATE TABLE IF NOT EXISTS r2_usage_monthly (
                month TEXT PRIMARY KEY,
                class_a_ops INTEGER NOT NULL DEFAULT 0,
                class_b_ops INTEGER NOT NULL DEFAULT 0,
                presigned_downloads INTEGER NOT NULL DEFAULT 0,
                put_ops INTEGER NOT NULL DEFAULT 0,
                head_ops INTEGER NOT NULL DEFAULT 0,
                bytes_uploaded INTEGER NOT NULL DEFAULT 0,
                blocked_writes INTEGER NOT NULL DEFAULT 0,
                blocked_downloads INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT
            )""",
            # Per-user daily upload quota counters (upload_guard.py).
            f"""CREATE TABLE IF NOT EXISTS upload_usage_daily (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                day TEXT NOT NULL,
                uploads INTEGER NOT NULL DEFAULT 0,
                bytes INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, day)
            )""",
            # Deduped admin alerts: quota hits, storage/R2 warnings.
            f"""CREATE TABLE IF NOT EXISTS admin_alerts (
                id {pk},
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                resolved INTEGER NOT NULL DEFAULT 0
            )""",
            f"""CREATE TABLE IF NOT EXISTS pending_uploads (
                id {pk},
                token TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                file_name TEXT NOT NULL,
                file_blob {blob} NOT NULL,
                parsed_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )""",
        ]
        conn = self.connect()
        try:
            for stmt in statements:
                conn.execute(stmt)
            conn.commit()
        finally:
            conn.close()
        self._migrate()

    # Columns added after the first release; applied to existing
    # databases (live Neon included) on boot. audio_checked=0 rows are
    # backfilled by inspecting their stored package (see app.py).
    _ADDED_COLUMNS = {
        "beatmaps": {
            "has_audio": "INTEGER NOT NULL DEFAULT 0",
            "audio_name": "TEXT",
            "audio_mime": "TEXT",
            "audio_size": "INTEGER NOT NULL DEFAULT 0",
            "audio_checked": "INTEGER NOT NULL DEFAULT 0",
            # Pre-cut ~30s preview clip (see parsing.make_preview_clip);
            # {blob} is substituted per-backend in _migrate.
            "preview_blob": "{blob}",
            "preview_size": "INTEGER NOT NULL DEFAULT 0",
            "preview_checked": "INTEGER NOT NULL DEFAULT 0",
            # Normalized background/cover image extracted from the
            # package (see parsing.build_package_cover). cover_hash
            # is the SHA-256 of the stored cover: ETag + cache-bust.
            # cover_checked=0 rows are backfilled on boot.
            "cover_blob": "{blob}",
            "cover_mime": "TEXT",
            "cover_size": "INTEGER NOT NULL DEFAULT 0",
            "cover_hash": "TEXT",
            "cover_checked": "INTEGER NOT NULL DEFAULT 0",
            # SHA-256 of the stored package; bulk-upload duplicate
            # detection. NULL on legacy rows until boot backfill.
            "file_hash": "TEXT",
            # Cloudflare R2 object key for the package (see
            # r2_storage.py / R2-MIGRATION.md). NULL = blob-only row;
            # downloads use the key only when R2 is enabled, else
            # fall back to file_blob. preview/cover keys may follow
            # the same pattern later.
            "file_r2_key": "TEXT",
        },
        "difficulties": {
            # 0 = legacy; lazily backfilled from the stored package
            # on first score submission (see app.ensure_max_score).
            "max_score": "INTEGER NOT NULL DEFAULT 0",
            "hold_count": "INTEGER NOT NULL DEFAULT -1",
        },
    }

    def _existing_columns(self, table):
        if self.is_postgres:
            rows = self.query(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_name = ?", (table,))
            return {r["column_name"] for r in rows}
        return {r["name"] for r in self.query(f"PRAGMA table_info({table})")}

    def _migrate(self):
        for table, columns in self._ADDED_COLUMNS.items():
            existing = self._existing_columns(table)
            for name, decl in columns.items():
                if name not in existing:
                    decl = decl.replace(
                        "{blob}", "BYTEA" if self.is_postgres else "BLOB")
                    self.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
