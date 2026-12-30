# Bias Beat Beatmap Library 💜

The Photocard Stage beatmap library website (matching the game's v1.7 design: photocard binder cards, Daily Spotlight hero) for [Bias Beat](https://github.com/Cliftan/bias-beat),
Clifton's K-pop rhythm game. Browse and search beatmaps, download them straight into the
game, create an account, and upload your own charts.

**Live site:** https://bias-beat-library.onrender.com (Render free tier — the
first request after idle can take ~30–60 s while the service wakes up)

**Game:** https://github.com/Cliftan/bias-beat — download the newest release at
https://github.com/Cliftan/bias-beat/releases/latest (the site's Download Game
button redirects via `/download-game` straight to the newest installer asset on
GitHub, resolved from the release's latest.yml manifest, GitHub API as
fallback, cached for an hour — so it always tracks the latest release with no
manual link updates)

## Features

- **Catalog** — search (title/artist/mapper/tags), filters (4K/7K, category, difficulty),
  sorting (featured/newest/downloads/favourites/hardest), pagination.
- **Beatmap pages** — `/beatmaps/<id>` with difficulties, star ratings, note counts,
  BPM/length, download + favourite counts.
- **Cover images** — when an uploaded package contains a background image
  (manifest/chart-declared, `background.*`, or the largest image entry), it is
  validated by magic bytes, downscaled to ≤1600 px and re-encoded as JPEG
  (Pillow; stored as `cover_blob`), then shown on catalog cards and the
  beatmap page hero via `GET /beatmaps/<id>/cover` (ETag + immutable
  private caching, `?v=<hash>` cache-busting). Listings without a usable
  image keep the gradient cover. Existing rows are backfilled on boot.
- **Song previews** — when an uploaded package contains audio (mp3/ogg/wav/m4a),
  its catalog card and beatmap page get a ▶ Preview button. Like osu!, playback
  starts ~25% into the track and stops after 30 s. For MP3s a ~30 s clip is
  pre-cut at upload (frame-aligned byte slice, stored as `preview_blob`) and
  served from `GET /beatmaps/<id>/preview`, so playback starts immediately
  with no seeking; other formats serve the full audio entry with HTTP range
  support and the player seeks. Charts-only listings have no preview button.
- **Replace package** — a listing's owner (or admin) can swap the file behind it
  from the beatmap page or My maps, keeping the listing id, download/favourite
  counts and favourites. Difficulties, BPM/length and preview audio are re-parsed
  from the new file. Downloads always serve the exact stored package bytes, song
  included when the package has one.
- **Accounts** — register/login/logout, hashed passwords, CSRF-protected forms,
  mapper profiles at `/users/<username>`, an account page (`/account`) to manage
  or delete your own uploads, and favourites (toggle on any map, listed on your
  profile, counted across the site).
- **Uploads** — `.biasbeatset`, `.biasbeat`, `.osz`, `.qp`, `.osu`, `.qua` (25 MB max).
  Metadata (title, artist, BPM, difficulties, note counts, keys) is parsed server-side;
  you confirm/edit details and attest you have the rights to share before publishing.
  Uploads are validated: zip magic bytes, entry/uncompressed-size caps, path-traversal
  and executable rejection.
- **Bulk upload** — select/drop up to 20 beatmaps at once (250 MB total), or drop a
  `.zip` bundle containing beatmap packages and it unpacks them. Each map publishes
  from its parsed metadata (mapper credit preserved) with a shared category/tags and
  one rights attestation; per-file results report published/updated/skipped/failed.
  Re-running a batch is safe: an identical file (same hash) is skipped, a changed
  package matching your own listing (title+artist+mapper) updates that listing in
  place (id, downloads and favourites preserved), and a package matching someone
  else's listing is skipped.
- **Moderation** — report button on every map; admin queue to hide/unhide/delete maps
  and resolve reports. Hidden maps 404 for the public (owner/admin still see them).
- **Leaderboards** — each beatmap page shows a top-10 board per difficulty (score,
  accuracy, max combo, grade, date; your own row highlighted). The game submits
  scores through a small JSON API: `POST /api/auth/login` (`{username, password}` →
  Bearer token, only its SHA-256 hash is stored), `GET /api/me`,
  `POST /api/auth/logout`, `GET /api/leaderboard?title=&artist=&mapper=&difficulty=&keys=&note_count=`
  (guests allowed; optional Bearer adds `me`), and `POST /api/scores` (Bearer,
  best-only per user+difficulty). Charts match by normalized title+artist+difficulty
  name+keys+note count (mapper breaks ties between duplicate listings; ambiguous
  matches nothing). Submissions are validated server-side: judgement counts must sum
  to the note count, accuracy/grade are recomputed from the counts, score must fall
  in the range those counts can produce (game scoring formula plus the chart's
  hold allowance) and under the chart's theoretical ceiling
  (`difficulties.max_score`, computed at parse time; legacy listings backfill it
  from the stored package on first submission), max combo must match the counts
  (Bad/Miss break combo; completed holds add to it), and only 1.00x plays without
  Mirror/Random mods submit. Admins can delete scores from the beatmap page, the admin
  page's recent-scores list, or `DELETE /api/admin/scores/<id>`.
- **Upload rules & copyright** — `/terms` page: every upload requires a rights
  attestation (you confirm you have the right to share the file), and the page
  documents the copyright/takedown request process. Beatmaps belong to their
  mappers; infringing content is removed on request.
- **Catalog contents** — the library starts empty; listings come from user uploads.
  (Earlier versions seeded 6 official K-pop starter sets and, before that, the
  game's built-in tutorials/originals. Those seeded rows are deleted automatically
  on boot — matched by exact seed key, so user uploads are never touched. Starter
  seeding can be re-enabled with `SEED_STARTER_CATALOG=1`, see below.)

## Architecture

- Python **Flask**, server-rendered templates + vanilla JS, no build step.
- **Postgres** when `DATABASE_URL` is set (Neon in production), **SQLite** otherwise —
  one small dual DB layer in `db.py`.
- Uploaded packages are stored as **blobs in the database** (Render's free disk is
  ephemeral and there's no object storage), along with the derived preview clip
  and cover image. 25 MB cap keeps this sane. A background thread on boot
  backfills preview clips/covers for older rows, one package at a time.
- **Pillow** validates/downscales cover images; everything else is stdlib + Flask
  (+ `psycopg` for Postgres, `gunicorn` in production).
- `app.py` routes · `parsing.py` upload validation/metadata/preview+cover
  extraction · `db.py` dual DB layer · `seed.py` seed catalog + legacy cleanup ·
  `templates/` + `static/` dark neon UI matching the game. `/healthz` for
  Render health checks.

## Run locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
SECRET_KEY=dev ADMIN_USERNAME=Cliftan python app.py
# open http://127.0.0.1:5000
```

Without `DATABASE_URL` it uses a local `biasbeat.db` SQLite file. The catalog
starts empty unless `SEED_STARTER_CATALOG=1` is set.

Tests (64 tests: catalog, accounts, uploads/bulk/replace, previews, covers,
moderation, download-game resolution):

```bash
pip install pytest
python -m pytest tests/ -q
```

## Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `SECRET_KEY` | yes (prod) | Session signing key. Render generates one via `render.yaml`. |
| `DATABASE_URL` | prod | Neon Postgres connection string. Unset = SQLite. |
| `ADMIN_USERNAME` | recommended | The account with this username becomes admin on register/login (and claims seeded listings if seeding is enabled). |
| `SEED_STARTER_CATALOG` | no | Set to `1` to seed the 6 starter sets from `seed_data/charts/` on boot. Default off: seeded starter rows are deleted on boot instead. |
| `SQLITE_PATH` | no | SQLite file location (local dev only). |
| `PORT` | no | Port for `python app.py` (gunicorn/Render set their own). |
| `R2_ACCOUNT_ID` / `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` / `R2_BUCKET` | no | Cloudflare R2 credentials; see `R2-MIGRATION.md`. |
| `R2_ENABLED` | no | `1` turns R2 dual-write + presigned downloads on (needs the credentials above). Default off = DB blobs only. |
| `R2_PRESIGN_TTL` | no | Presigned download URL lifetime in seconds (default 300, clamped 30–3600). |
| `R2_DROP_BLOB_AFTER_UPLOAD` | no | Keep `0`: retain the DB blob as fallback after a verified R2 upload. See `R2-MIGRATION.md` before enabling. |

See `.env.example`.

## Deploy free on Render + Neon

1. **Neon** (database): sign in at neon.tech → *New Project* (free plan) →
   copy the connection string (`postgresql://…?sslmode=require`).
2. **Render** (web service): sign in at render.com → *New → Blueprint* →
   connect the `Cliftan/bias-beat-library` GitHub repo. Render reads `render.yaml`
   (free web service, gunicorn, health check `/healthz`, `SECRET_KEY` auto-generated,
   `ADMIN_USERNAME=Cliftan`).
3. When prompted (or in the service's *Environment* tab), set **`DATABASE_URL`** to the
   Neon connection string from step 1.
4. Deploy. First boot creates the schema; the catalog starts empty (any legacy
   seeded starter/in-game rows are deleted on boot).
5. Open the site, **register the username `Cliftan`** — that account becomes admin.
   Check `/admin` loads, then upload beatmaps to populate the catalog.

Notes: Render's free tier sleeps after inactivity (first request takes ~30–60 s to wake).
Neon's free Postgres does not expire. The production service was created from the
public repo URL without a connected-repo webhook, so pushes to `main` do **not**
auto-deploy — use Manual Deploy → Deploy latest commit in the Render dashboard.

## Populating the catalog

Upload `.biasbeatset` packages (with the song inside) through the site's Upload
flow while logged in — bulk upload accepts many packages at once, or a `.zip`
bundle of them. Downloads then serve the exact uploaded package, audio
included, and the Preview button appears on cards/pages. For an existing listing,
the owner/admin **Replace package** action swaps the file in place, keeping the
listing id and counts.

The old seeded starter sets were charts-only and have been removed; they only
come back if `SEED_STARTER_CATALOG=1` is set in the environment.

## Known limitations

- Files live in the DB as blobs by default. Optional Cloudflare R2
  dual-write + presigned downloads are implemented but off until enabled —
  see `R2-MIGRATION.md` (note: enabling R2 needs a payment method on the
  Cloudflare account, even for the free tier).
- No email verification or password reset yet.
- Rate limiting is in-memory (single instance).
- Render free tier cold starts.
- Memory (512 MB free tier): listing queries never select `file_blob`,
  bulk uploads spool to disk and process one package at a time, and
  gunicorn runs 1 worker × 2 threads with periodic recycling. Keep it
  that way — `SELECT b.*` on the catalog cost ~84 MB per request once
  real ~7 MB packages were uploaded and OOM-killed the worker.

## License

MIT — see `LICENSE`. Beatmaps belong to their mappers; see the site's
upload rules & copyright page.
