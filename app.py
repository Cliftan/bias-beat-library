"""Bias Beat Beatmap Library — Flask app.

Catalog, accounts, uploads, favourites, reports and admin moderation.
Postgres when DATABASE_URL is set (Neon), SQLite otherwise.
Uploaded packages are stored as DB blobs (Render's disk is ephemeral).
"""
import hashlib
import json
import os
import re
import secrets
import time
from collections import defaultdict
from datetime import datetime, timezone
from functools import wraps

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   send_file, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash
import io

from db import DB
from parsing import (CONTENT_TYPES, MAX_UPLOAD_BYTES, UploadError,
                     extract_package_audio, find_package_audio, parse_upload)
from seed import RELEASE_URL, seed_catalog

CATEGORIES = ["K-Pop", "Community", "Other"]
DIFFICULTY_FILTERS = ["Trainee", "Debut", "Comeback", "Encore"]
PAGE_SIZE = 12
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,24}$")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fmt_length(sec):
    sec = int(sec or 0)
    return f"{sec // 60}:{sec % 60:02d}" if sec else "—"


def cover_hue(title, artist):
    digest = hashlib.md5(f"{artist}-{title}".encode()).hexdigest()
    return int(digest[:4], 16) % 360


class RateLimiter:
    """Tiny in-memory limiter (single-instance free tier is fine)."""
    def __init__(self):
        self.hits = defaultdict(list)

    def allow(self, key, limit, window_sec):
        now = time.time()
        bucket = [t for t in self.hits[key] if now - t < window_sec]
        if len(bucket) >= limit:
            self.hits[key] = bucket
            return False
        bucket.append(now)
        self.hits[key] = bucket
        return True


def backfill_audio_metadata(db):
    """Fill has_audio/audio_* for rows stored before previews existed
    (audio_checked = 0) by inspecting the package blob. Charts-only
    packages correctly end up has_audio = 0. Idempotent; each row is
    inspected once."""
    rows = db.query(
        "SELECT id, file_blob FROM beatmaps WHERE audio_checked = 0")
    for row in rows:
        audio = find_package_audio(bytes(row["file_blob"])) if row["file_blob"] else None
        if audio:
            db.execute(
                "UPDATE beatmaps SET has_audio = 1, audio_name = ?, audio_mime = ?,"
                " audio_size = ?, audio_checked = 1 WHERE id = ?",
                (audio["name"], audio["mime"], audio["size"], row["id"]))
        else:
            db.execute(
                "UPDATE beatmaps SET has_audio = 0, audio_name = NULL,"
                " audio_mime = NULL, audio_size = 0, audio_checked = 1 WHERE id = ?",
                (row["id"],))
    return len(rows)


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES + 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER_EXTERNAL_URL", "").startswith("https")),
        ADMIN_USERNAME=os.environ.get("ADMIN_USERNAME", ""),
        # None = decide from SEED_STARTER_CATALOG env (default off).
        SEED_STARTER_CATALOG=None,
        TESTING=False,
    )
    if config:
        app.config.update(config)

    db = DB(database_url=app.config.get("DATABASE_URL"),
            sqlite_path=app.config.get("SQLITE_PATH"))
    app.extensions["db"] = db
    limiter = RateLimiter()
    db.init_schema()
    # Deletes legacy in-game rows always, and the seeded starter rows
    # unless starter seeding is explicitly enabled (SEED_STARTER_CATALOG=1).
    seed_catalog(db, include_starters=app.config.get("SEED_STARTER_CATALOG"))
    backfill_audio_metadata(db)

    # ---------- helpers ----------
    @app.before_request
    def load_user():
        g.user = None
        uid = session.get("user_id")
        if uid:
            g.user = db.query_one("SELECT * FROM users WHERE id = ?", (uid,))
            if not g.user:
                session.clear()
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)

    @app.context_processor
    def inject():
        return {"current_user": g.get("user"), "csrf_token": session.get("csrf", ""),
                "release_url": RELEASE_URL, "fmt_length": fmt_length,
                "cover_hue": cover_hue, "categories": CATEGORIES}

    @app.after_request
    def security_headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; base-uri 'self'; form-action 'self'")
        return resp

    def check_csrf():
        token = request.form.get("csrf_token", "")
        if not token or not secrets.compare_digest(token, session.get("csrf", "")):
            abort(400, "Invalid form token. Go back and try again.")

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not g.user:
                flash("Log in to do that.", "error")
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)
        return wrapped

    def admin_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not g.user or not g.user["is_admin"]:
                abort(403)
            return view(*args, **kwargs)
        return wrapped

    def maybe_promote_admin(user):
        admin_name = (app.config.get("ADMIN_USERNAME") or "").strip().lower()
        if admin_name and user["username_lower"] == admin_name:
            if not user["is_admin"]:
                db.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (user["id"],))
                user["is_admin"] = 1
            # Claim any seeded listings (only present if starter
            # seeding was explicitly enabled).
            db.execute("UPDATE beatmaps SET owner_id = ? WHERE seed_key IS NOT NULL"
                       " AND owner_id IS NULL", (user["id"],))

    def beatmap_row(bid):
        return db.query_one(
            "SELECT b.*, (SELECT COUNT(*) FROM favourites f WHERE f.beatmap_id = b.id)"
            " AS fav_count FROM beatmaps b WHERE b.id = ?", (bid,))

    def visible_or_404(bm):
        if not bm:
            abort(404)
        if bm["hidden"] and not (g.user and (g.user["is_admin"] or g.user["id"] == bm["owner_id"])):
            abort(404)
        return bm

    def attach_difficulties(rows):
        if not rows:
            return rows
        ids = [r["id"] for r in rows]
        marks = ", ".join("?" for _ in ids)
        diffs = db.query(f"SELECT * FROM difficulties WHERE beatmap_id IN ({marks})"
                         " ORDER BY star_rating ASC, id ASC", ids)
        by_map = defaultdict(list)
        for d in diffs:
            d["key_count"] = d["keys"]  # Jinja would resolve .keys to dict.keys
            by_map[d["beatmap_id"]].append(d)
        for r in rows:
            r["difficulties"] = by_map.get(r["id"], [])
        return rows

    # ---------- catalog ----------
    @app.route("/")
    def index():
        q = (request.args.get("q") or "").strip()
        mode = request.args.get("mode") or ""
        category = request.args.get("category") or ""
        difficulty = request.args.get("difficulty") or ""
        sort = request.args.get("sort") or "featured"
        try:
            page = max(1, int(request.args.get("page", 1)))
        except ValueError:
            page = 1

        where = ["b.hidden = 0"]
        params = []
        if q:
            like = f"%{q.lower()}%"
            where.append("(LOWER(b.title) LIKE ? OR LOWER(b.artist) LIKE ?"
                         " OR LOWER(b.mapper_name) LIKE ? OR LOWER(b.tags) LIKE ?)")
            params += [like] * 4
        if category in CATEGORIES:
            where.append("b.category = ?")
            params.append(category)
        if mode in ("4", "7"):
            where.append("EXISTS (SELECT 1 FROM difficulties d WHERE d.beatmap_id = b.id"
                         " AND d.keys = ?)")
            params.append(int(mode))
        if difficulty in DIFFICULTY_FILTERS:
            where.append("EXISTS (SELECT 1 FROM difficulties d WHERE d.beatmap_id = b.id"
                         " AND LOWER(d.name) LIKE ?)")
            params.append(f"%{difficulty.lower()}%")
        order = {
            "featured": "CASE b.category WHEN 'K-Pop' THEN 0 ELSE 1 END,"
                        " b.downloads DESC, b.id ASC",
            "newest": "b.created_at DESC, b.id DESC",
            "downloads": "b.downloads DESC, b.id DESC",
            "favourites": "fav_count DESC, b.id DESC",
            "difficulty": "(SELECT COALESCE(MAX(star_rating),0) FROM difficulties d"
                          " WHERE d.beatmap_id = b.id) DESC, b.id DESC",
        }.get(sort, "b.created_at DESC, b.id DESC")
        where_sql = " AND ".join(where)
        total = db.query_one(f"SELECT COUNT(*) AS n FROM beatmaps b WHERE {where_sql}",
                             params)["n"]
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, pages)
        rows = db.query(
            "SELECT b.*, (SELECT COUNT(*) FROM favourites f WHERE f.beatmap_id = b.id)"
            f" AS fav_count FROM beatmaps b WHERE {where_sql} ORDER BY {order}"
            " LIMIT ? OFFSET ?",
            params + [PAGE_SIZE, (page - 1) * PAGE_SIZE])
        attach_difficulties(rows)
        stats = db.query_one(
            "SELECT COUNT(*) AS maps, COALESCE(SUM(downloads),0) AS downloads"
            " FROM beatmaps WHERE hidden = 0")
        return render_template("index.html", beatmaps=rows, q=q, mode=mode,
                               category=category, difficulty=difficulty, sort=sort,
                               page=page, pages=pages, total=total, stats=stats,
                               difficulty_filters=DIFFICULTY_FILTERS)

    @app.route("/beatmaps/<int:bid>")
    def beatmap_detail(bid):
        bm = visible_or_404(beatmap_row(bid))
        attach_difficulties([bm])
        is_fav = False
        if g.user:
            is_fav = bool(db.query_one(
                "SELECT 1 AS x FROM favourites WHERE user_id = ? AND beatmap_id = ?",
                (g.user["id"], bid)))
        return render_template("detail.html", bm=bm, is_fav=is_fav)

    @app.route("/beatmaps/<int:bid>/download")
    def beatmap_download(bid):
        bm = visible_or_404(db.query_one("SELECT * FROM beatmaps WHERE id = ?", (bid,)))
        if not bm["file_blob"]:
            abort(404)
        db.execute("UPDATE beatmaps SET downloads = downloads + 1 WHERE id = ?", (bid,))
        return send_file(io.BytesIO(bytes(bm["file_blob"])),
                         mimetype=bm["content_type"] or "application/octet-stream",
                         as_attachment=True, download_name=bm["file_name"] or "beatmap.biasbeatset")

    @app.route("/beatmaps/<int:bid>/preview")
    def beatmap_preview(bid):
        """Stream the song audio embedded in the uploaded package.

        The full audio entry is served (byte-range slicing an mp3 into
        a clip server-side is unreliable without transcoding); the
        player UI starts ~25% in and stops after 30 seconds, like an
        osu! preview. Only the stored audio entry is reachable.
        """
        bm = visible_or_404(db.query_one("SELECT * FROM beatmaps WHERE id = ?", (bid,)))
        if not bm["has_audio"] or not bm["audio_name"] or not bm["file_blob"]:
            abort(404)
        audio = extract_package_audio(bytes(bm["file_blob"]), bm["audio_name"])
        if audio is None:
            abort(404)
        resp = send_file(io.BytesIO(audio),
                         mimetype=bm["audio_mime"] or "application/octet-stream",
                         as_attachment=False,
                         download_name=os.path.basename(bm["audio_name"]),
                         conditional=True, max_age=3600)
        # Private: a hidden map's preview must not sit in shared caches.
        resp.headers["Cache-Control"] = "private, max-age=3600"
        resp.headers["Accept-Ranges"] = "bytes"
        return resp

    # ---------- auth ----------
    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            check_csrf()
            if not limiter.allow(f"auth:{request.remote_addr}", 20, 600):
                flash("Too many attempts. Try again in a few minutes.", "error")
                return render_template("register.html"), 429
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            if not USERNAME_RE.match(username):
                flash("Username must be 3–24 characters: letters, numbers, underscores.", "error")
            elif len(password) < 8:
                flash("Password must be at least 8 characters.", "error")
            elif db.query_one("SELECT id FROM users WHERE username_lower = ?",
                              (username.lower(),)):
                flash("That username is taken.", "error")
            else:
                uid = db.insert(
                    "INSERT INTO users (username, username_lower, password_hash, is_admin,"
                    " created_at) VALUES (?, ?, ?, 0, ?)",
                    (username, username.lower(), generate_password_hash(password), now_iso()))
                user = db.query_one("SELECT * FROM users WHERE id = ?", (uid,))
                maybe_promote_admin(user)
                session.clear()
                session["user_id"] = uid
                session["csrf"] = secrets.token_hex(16)
                flash(f"Welcome to Bias Beat, {username}!", "ok")
                return redirect(url_for("index"))
        return render_template("register.html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            check_csrf()
            if not limiter.allow(f"auth:{request.remote_addr}", 20, 600):
                flash("Too many attempts. Try again in a few minutes.", "error")
                return render_template("login.html"), 429
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            user = db.query_one("SELECT * FROM users WHERE username_lower = ?",
                                (username.lower(),))
            if user and check_password_hash(user["password_hash"], password):
                maybe_promote_admin(user)
                session.clear()
                session["user_id"] = user["id"]
                session["csrf"] = secrets.token_hex(16)
                nxt = request.args.get("next") or ""
                if nxt.startswith("/") and not nxt.startswith("//"):
                    return redirect(nxt)
                return redirect(url_for("index"))
            flash("Wrong username or password.", "error")
        return render_template("login.html")

    @app.route("/logout", methods=["POST"])
    def logout():
        check_csrf()
        session.clear()
        flash("Logged out.", "ok")
        return redirect(url_for("index"))

    # ---------- upload ----------
    @app.route("/upload", methods=["GET", "POST"])
    @login_required
    def upload():
        if request.method == "POST":
            check_csrf()
            if not limiter.allow(f"upload:{g.user['id']}", 20, 3600):
                flash("Upload limit reached for now. Try again later.", "error")
                return render_template("upload.html"), 429
            file = request.files.get("file")
            if not file or not file.filename:
                flash("Choose a beatmap file to upload.", "error")
                return render_template("upload.html")
            data = file.read()
            try:
                parsed = parse_upload(file.filename, data)
            except UploadError as exc:
                flash(str(exc), "error")
                return render_template("upload.html")
            token = secrets.token_urlsafe(24)
            db.execute("DELETE FROM pending_uploads WHERE user_id = ?", (g.user["id"],))
            db.insert("INSERT INTO pending_uploads (token, user_id, file_name, file_blob,"
                      " parsed_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (token, g.user["id"], os.path.basename(file.filename),
                       db.blob(data), json.dumps(parsed), now_iso()))
            return redirect(url_for("upload_confirm", token=token))
        return render_template("upload.html")

    @app.route("/upload/confirm/<token>", methods=["GET", "POST"])
    @login_required
    def upload_confirm(token):
        pending = db.query_one(
            "SELECT * FROM pending_uploads WHERE token = ? AND user_id = ?",
            (token, g.user["id"]))
        if not pending:
            abort(404)
        parsed = json.loads(pending["parsed_json"])
        for d in parsed["difficulties"]:
            d["key_count"] = d["keys"]
        if request.method == "POST":
            check_csrf()
            if not request.form.get("rights"):
                flash("Please confirm you have the rights to share this content.", "error")
                return render_template("confirm.html", parsed=parsed, token=token,
                                       file_name=pending["file_name"])
            title = (request.form.get("title") or parsed["title"]).strip()[:200] or "Untitled"
            artist = (request.form.get("artist") or parsed["artist"]).strip()[:200]
            genre = (request.form.get("genre") or parsed["genre"]).strip()[:60]
            tags = (request.form.get("tags") or parsed["tags"]).strip()[:300]
            description = (request.form.get("description") or "").strip()[:2000]
            category = request.form.get("category") or "Community"
            if category not in CATEGORIES:
                category = "Community"
            ext = parsed["ext"]
            audio = parsed.get("audio")
            if audio is None and "audio" not in parsed:
                # Pending upload parsed before previews existed.
                audio = find_package_audio(bytes(pending["file_blob"]))
            bid = db.insert(
                "INSERT INTO beatmaps (owner_id, mapper_name, title, artist, genre, category,"
                " tags, description, bpm, length_sec, file_name, file_blob, file_size,"
                " content_type, has_audio, audio_name, audio_mime, audio_size,"
                " audio_checked, external_url, seed_key, hidden, downloads,"
                " created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1,"
                " NULL, NULL, 0, 0, ?, ?)",
                (g.user["id"], g.user["username"], title, artist, genre, category, tags,
                 description, parsed["bpm"], parsed["length_sec"], pending["file_name"],
                 db.blob(bytes(pending["file_blob"])), len(pending["file_blob"]),
                 CONTENT_TYPES.get(ext, "application/octet-stream"),
                 1 if audio else 0,
                 audio["name"] if audio else None,
                 audio["mime"] if audio else None,
                 audio["size"] if audio else 0,
                 now_iso(), now_iso()))
            for d in parsed["difficulties"]:
                db.execute("INSERT INTO difficulties (beatmap_id, name, keys, star_rating,"
                           " note_count) VALUES (?, ?, ?, ?, ?)",
                           (bid, d["name"], d["keys"], d["star_rating"], d["note_count"]))
            db.execute("DELETE FROM pending_uploads WHERE id = ?", (pending["id"],))
            flash("Beatmap published!", "ok")
            return redirect(url_for("beatmap_detail", bid=bid))
        return render_template("confirm.html", parsed=parsed, token=token,
                               file_name=pending["file_name"])

    @app.route("/beatmaps/<int:bid>/replace", methods=["GET", "POST"])
    @login_required
    def replace_package(bid):
        """Swap the package file behind an existing listing (owner/admin).

        Keeps the listing id, download/favourite counts and favourites;
        file, BPM/length, difficulties and preview-audio metadata are
        re-parsed from the new package. This is how a charts-only
        listing gains its song: replace it with the audio package.
        """
        bm = visible_or_404(beatmap_row(bid))
        if not (g.user["is_admin"] or g.user["id"] == bm["owner_id"]):
            abort(403)
        if request.method == "POST":
            check_csrf()
            if not limiter.allow(f"upload:{g.user['id']}", 20, 3600):
                flash("Upload limit reached for now. Try again later.", "error")
                return render_template("replace.html", bm=bm), 429
            if not request.form.get("rights"):
                flash("Please confirm you have the rights to share this content.", "error")
                return render_template("replace.html", bm=bm)
            file = request.files.get("file")
            if not file or not file.filename:
                flash("Choose a beatmap file to upload.", "error")
                return render_template("replace.html", bm=bm)
            data = file.read()
            try:
                parsed = parse_upload(file.filename, data)
            except UploadError as exc:
                flash(str(exc), "error")
                return render_template("replace.html", bm=bm)
            audio = parsed.get("audio")
            db.execute(
                "UPDATE beatmaps SET file_name = ?, file_blob = ?, file_size = ?,"
                " content_type = ?, bpm = ?, length_sec = ?, has_audio = ?,"
                " audio_name = ?, audio_mime = ?, audio_size = ?, audio_checked = 1,"
                " updated_at = ? WHERE id = ?",
                (os.path.basename(file.filename), db.blob(data), len(data),
                 CONTENT_TYPES.get(parsed["ext"], "application/octet-stream"),
                 parsed["bpm"], parsed["length_sec"],
                 1 if audio else 0,
                 audio["name"] if audio else None,
                 audio["mime"] if audio else None,
                 audio["size"] if audio else 0,
                 now_iso(), bid))
            db.execute("DELETE FROM difficulties WHERE beatmap_id = ?", (bid,))
            for d in parsed["difficulties"]:
                db.execute("INSERT INTO difficulties (beatmap_id, name, keys, star_rating,"
                           " note_count) VALUES (?, ?, ?, ?, ?)",
                           (bid, d["name"], d["keys"], d["star_rating"], d["note_count"]))
            flash("Package replaced — downloads now include the new file"
                  + (" with its song preview." if audio else "."), "ok")
            return redirect(url_for("beatmap_detail", bid=bid))
        return render_template("replace.html", bm=bm)

    # ---------- favourites / reports ----------
    @app.route("/beatmaps/<int:bid>/favourite", methods=["POST"])
    @login_required
    def favourite(bid):
        check_csrf()
        visible_or_404(beatmap_row(bid))
        existing = db.query_one(
            "SELECT 1 AS x FROM favourites WHERE user_id = ? AND beatmap_id = ?",
            (g.user["id"], bid))
        if existing:
            db.execute("DELETE FROM favourites WHERE user_id = ? AND beatmap_id = ?",
                       (g.user["id"], bid))
        else:
            db.execute("INSERT INTO favourites (user_id, beatmap_id, created_at)"
                       " VALUES (?, ?, ?)", (g.user["id"], bid, now_iso()))
        return redirect(url_for("beatmap_detail", bid=bid))

    @app.route("/beatmaps/<int:bid>/report", methods=["POST"])
    @login_required
    def report(bid):
        check_csrf()
        visible_or_404(beatmap_row(bid))
        reason = (request.form.get("reason") or "").strip()[:1000]
        if not reason:
            flash("Tell us what's wrong with this beatmap.", "error")
        else:
            db.insert("INSERT INTO reports (beatmap_id, reporter_id, reason, status, created_at)"
                      " VALUES (?, ?, ?, 'open', ?)", (bid, g.user["id"], reason, now_iso()))
            flash("Report sent. Thanks — a moderator will take a look.", "ok")
        return redirect(url_for("beatmap_detail", bid=bid))

    # ---------- profiles / account ----------
    @app.route("/users/<username>")
    def profile(username):
        user = db.query_one("SELECT * FROM users WHERE username_lower = ?",
                            (username.lower(),))
        if not user:
            abort(404)
        maps = db.query(
            "SELECT b.*, (SELECT COUNT(*) FROM favourites f WHERE f.beatmap_id = b.id)"
            " AS fav_count FROM beatmaps b WHERE b.owner_id = ? AND b.hidden = 0"
            " ORDER BY b.created_at DESC", (user["id"],))
        attach_difficulties(maps)
        favs = []
        if g.user and g.user["id"] == user["id"]:
            favs = db.query(
                "SELECT b.*, (SELECT COUNT(*) FROM favourites f2 WHERE f2.beatmap_id = b.id)"
                " AS fav_count FROM favourites f JOIN beatmaps b ON b.id = f.beatmap_id"
                " WHERE f.user_id = ? AND b.hidden = 0 ORDER BY f.created_at DESC",
                (user["id"],))
            attach_difficulties(favs)
        return render_template("profile.html", profile_user=user, maps=maps, favs=favs)

    @app.route("/account")
    @login_required
    def account():
        maps = db.query("SELECT * FROM beatmaps WHERE owner_id = ? ORDER BY created_at DESC",
                        (g.user["id"],))
        attach_difficulties(maps)
        return render_template("account.html", maps=maps)

    @app.route("/beatmaps/<int:bid>/delete", methods=["POST"])
    @login_required
    def delete_beatmap(bid):
        check_csrf()
        bm = db.query_one("SELECT * FROM beatmaps WHERE id = ?", (bid,))
        if not bm:
            abort(404)
        if not (g.user["is_admin"] or g.user["id"] == bm["owner_id"]):
            abort(403)
        db.execute("DELETE FROM beatmaps WHERE id = ?", (bid,))
        flash("Beatmap deleted.", "ok")
        return redirect(url_for("account") if not g.user["is_admin"] else url_for("admin"))

    # ---------- admin ----------
    @app.route("/admin")
    @admin_required
    def admin():
        reports = db.query(
            "SELECT r.*, b.title AS map_title, u.username AS reporter FROM reports r"
            " JOIN beatmaps b ON b.id = r.beatmap_id"
            " LEFT JOIN users u ON u.id = r.reporter_id"
            " ORDER BY CASE WHEN r.status = 'open' THEN 0 ELSE 1 END, r.created_at DESC")
        maps = db.query("SELECT * FROM beatmaps ORDER BY created_at DESC LIMIT 100")
        return render_template("admin.html", reports=reports, maps=maps)

    @app.route("/admin/beatmaps/<int:bid>/toggle-hidden", methods=["POST"])
    @admin_required
    def toggle_hidden(bid):
        check_csrf()
        bm = db.query_one("SELECT * FROM beatmaps WHERE id = ?", (bid,))
        if not bm:
            abort(404)
        db.execute("UPDATE beatmaps SET hidden = ?, updated_at = ? WHERE id = ?",
                   (0 if bm["hidden"] else 1, now_iso(), bid))
        flash("Beatmap hidden." if not bm["hidden"] else "Beatmap unhidden.", "ok")
        return redirect(request.referrer or url_for("admin"))

    @app.route("/admin/reports/<int:rid>/resolve", methods=["POST"])
    @admin_required
    def resolve_report(rid):
        check_csrf()
        db.execute("UPDATE reports SET status = 'resolved' WHERE id = ?", (rid,))
        flash("Report resolved.", "ok")
        return redirect(url_for("admin"))

    # ---------- misc ----------
    @app.route("/terms")
    def terms():
        return render_template("terms.html")

    @app.route("/healthz")
    def healthz():
        db.query_one("SELECT COUNT(*) AS n FROM beatmaps")
        return {"status": "ok"}

    @app.errorhandler(404)
    def not_found(_):
        return render_template("404.html"), 404

    @app.errorhandler(413)
    def too_large(_):
        flash("That file is too large (25 MB max).", "error")
        return redirect(url_for("upload"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
