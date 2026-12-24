# Bias Beat Beatmap Library 💜

The osu!-style beatmap library website for [Bias Beat](https://github.com/Cliftan/bias-beat),
Clifton's K-pop rhythm game. Browse and search beatmaps, download them straight into the
game, create an account, and upload your own charts.

**Game:** https://github.com/Cliftan/bias-beat/releases/tag/v1.1.0

## Features

- **Catalog** — search (title/artist/mapper/tags), filters (4K/7K, category, difficulty),
  sorting (featured/newest/downloads/favourites/hardest), pagination.
- **Beatmap pages** — `/beatmaps/<id>` with difficulties, star ratings, note counts,
  BPM/length, download + favourite counts.
- **Accounts** — register/login/logout, hashed passwords, CSRF-protected forms,
  mapper profiles at `/users/<username>`, favourites.
- **Uploads** — `.biasbeatset`, `.biasbeat`, `.osz`, `.qp`, `.osu`, `.qua` (25 MB max).
  Metadata (title, artist, BPM, difficulties, note counts, keys) is parsed server-side;
  you confirm/edit details and attest you have the rights to share before publishing.
  Uploads are validated: zip magic bytes, entry/uncompressed-size caps, path-traversal
  and executable rejection.
- **Moderation** — report button on every map; admin queue to hide/unhide/delete maps
  and resolve reports. Hidden maps 404 for the public.
- **Seed catalog** — on first boot the library seeds itself (idempotently) with the
  6 official K-pop starter sets (packaged from `seed_data/charts/`). Download counts
  start at 0. (The game's built-in tutorials/original stages are not listed here;
  legacy in-game seed rows from earlier versions are deleted automatically on boot.)

## Architecture

- Python **Flask**, server-rendered templates + vanilla JS, no build step.
- **Postgres** when `DATABASE_URL` is set (Neon in production), **SQLite** otherwise —
  one small dual DB layer in `db.py`.
- Uploaded packages are stored as **blobs in the database** (Render's free disk is
  ephemeral and there's no object storage). 25 MB cap keeps this sane.
- `app.py` routes · `parsing.py` upload validation/metadata · `seed.py` seed catalog ·
  `templates/` + `static/` dark neon UI matching the game.

## Run locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
SECRET_KEY=dev ADMIN_USERNAME=Cliftan python app.py
# open http://127.0.0.1:5000
```

Without `DATABASE_URL` it uses a local `biasbeat.db` SQLite file and seeds the catalog.

Tests:

```bash
pip install pytest
python -m pytest tests/ -q
```

## Environment variables

| Variable | Required | Purpose |
|---|---|---|
| `SECRET_KEY` | yes (prod) | Session signing key. Render generates one via `render.yaml`. |
| `DATABASE_URL` | prod | Neon Postgres connection string. Unset = SQLite. |
| `ADMIN_USERNAME` | recommended | The account with this username becomes admin on register/login and claims the seeded official listings. |
| `SQLITE_PATH` | no | SQLite file location (local dev only). |
| `PORT` | no | Port for `python app.py` (gunicorn/Render set their own). |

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
4. Deploy. First boot creates the schema and seeds the catalog automatically.
5. Open the site, **register the username `Cliftan`** — that account becomes admin and
   owns the seeded listings. Check `/admin` loads and a starter map downloads.

Notes: Render's free tier sleeps after inactivity (first request takes ~30–60 s to wake).
Neon's free Postgres does not expire. Pushes to `main` auto-deploy.

## Updating the starter packages with audio later

The 6 starter sets currently package the charts from `seed_data/charts/`. When audio
files are ready, either:

- upload replacement `.biasbeatset` packages through the site as admin and hide/delete
  the seeded copies, or
- drop the audio into the seed packaging (`seed.py` / `parsing.build_biasbeatset`),
  delete the seeded rows (`DELETE FROM beatmaps WHERE seed_key LIKE 'starter-%'`),
  and redeploy — seeding recreates them with audio included.

## Known limitations

- Files live in the DB as blobs — fine at this scale, but move to object storage
  (e.g. Cloudflare R2) if uploads grow.
- No email verification or password reset yet.
- Rate limiting is in-memory (single instance).
- Render free tier cold starts.

## License

MIT — see `LICENSE`. Beatmaps belong to their mappers; see the site's
upload rules & copyright page.
