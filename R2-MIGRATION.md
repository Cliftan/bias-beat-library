# Cloudflare R2 migration — runbook

Move beatmap package files out of the Neon database (where they live as
`file_blob` blobs today) into a **private** Cloudflare R2 bucket, without
ever breaking downloads. The code for this is already in the repo
(`r2_storage.py`, dual-write in `app.py`, `scripts/migrate_blobs_to_r2.py`)
and is **inert until you turn it on**: with no `R2_*` env vars set, the
site behaves exactly as before.

## How it works

- Each package gets a content-addressed object key:
  `packages/<sha256-of-package>.biasbeatset`, recorded on the row as
  `beatmaps.file_r2_key` (new column, added automatically on boot;
  `NULL` = blob-only row). Identical packages share one object.
- **Uploads / bulk updates / replace-package** dual-write: when R2 is
  enabled the package is PUT to R2 and verified (HEAD: size + SHA-256
  metadata) before the row is keyed. The DB blob is still stored too
  (fallback + rollback), unless `R2_DROP_BLOB_AFTER_UPLOAD=1`.
  If the R2 write fails for any reason the upload still succeeds
  blob-only and the row's key is cleared — an R2 outage cannot break
  uploads or leave a stale key pointing at the previous package.
- **Downloads** check visibility first (hidden maps 404 for the public,
  exactly as before), then — if the row has a key and R2 is enabled —
  redirect (302, `Cache-Control: private, no-store`) to a presigned GET
  URL that expires after `R2_PRESIGN_TTL` seconds (default 300). The
  download counter increments before the redirect. Otherwise the blob
  is served as today. When R2 serves the file the blob is never loaded
  into the web worker.
- **Preview clips and covers stay in the DB** (`preview_blob`,
  `cover_blob`) for now. They are small; `preview_r2_key` /
  `cover_r2_key` can follow the same pattern later.
- Listing deletion does **not** delete the R2 object: keys are
  content-addressed and may be shared by another listing, and keeping
  objects makes rollback trivial. Orphans are cheap; clean them up
  manually later if ever needed (`R2Client.delete_object` exists for
  that).

### Safety properties

| Situation | Behaviour |
|---|---|
| No `R2_*` env vars | Exactly today's behaviour. |
| Credentials set, `R2_ENABLED` unset/`0` | Still blob-only. Adding credentials changes nothing. |
| `R2_ENABLED=1`, credentials incomplete | Warning in the log; blob-only. Nothing breaks. |
| R2 down during an upload | Upload succeeds blob-only, key `NULL`. |
| R2 down during a download | Presigning is local (no network); the redirect still issues. If R2 itself is unreachable the user can retry — the blob fallback only covers signing/config failures, not an R2 outage mid-download. |
| Hidden map | 404 for public/anonymous; no presigned URL is minted, counter not incremented. Owner/admin get the redirect. |
| Presigned URL leaks | It is a bearer link until expiry (default 5 min). Keep the TTL short; never log or share download redirect URLs. |

## ⚠️ Card flag — read before starting

**Enabling R2 requires a payment method on the Cloudflare account, even
for the free tier.** Cloudflare's R2 free allowance (10 GB-month storage,
1M Class A write ops, 10M Class B read ops per month, egress free) is
generous for this catalog, but turning R2 on goes through a checkout and
asks for a card (or PayPal etc.). There is no hard spending cap: usage
past the free allowance bills to that card (storage is roughly
US$0.015/GB-month past 10 GB; check Cloudflare's current R2 pricing page
before enabling, prices change). If you're not comfortable putting a
card on file, stop here — the site keeps working blob-only, and this
migration can wait. Set Cloudflare billing/usage alerts after enabling
(see "Limit guardrails" below — required, not optional).

## Step 1 — Clifton: create the bucket + token (Cloudflare dashboard)

1. Sign in / create a Cloudflare account at cloudflare.com.
2. **R2 Object Storage** → enable/purchase R2 (this is the card step
   above; total due should be $0 on the free allowance).
3. **Create bucket**: name it e.g. `bias-beat-packages`. Standard storage
   class, no jurisdiction (the code uses the standard endpoint
   `https://<account-id>.r2.cloudflarestorage.com`). **Keep it private**:
   do not enable public access, an `r2.dev` subdomain, or a custom
   domain — downloads go through presigned URLs only.
4. **Manage R2 API tokens** → **Create API token**:
   - Permissions: **Object Read & Write**.
   - Scope it to **only this bucket** if the dashboard offers bucket
     scoping.
   - Copy the **Access Key ID** and **Secret Access Key** when shown —
     the secret is shown once. Treat them like passwords: they go only
     into Render's env vars (and your shell when running the migration),
     never into git, chat, or screenshots.
5. Note your **Account ID** (R2 overview page / account home).

## Step 2 — Deploy the code with R2 still off

Deploy this code as usual (Render: Manual Deploy → Deploy latest commit;
pushes do not auto-deploy). On boot the `file_r2_key` column is added to
Neon automatically. With no `R2_*` vars set nothing else changes —
verify the site, an upload, and a download work as before.

## Step 3 — Turn R2 on for new uploads

In Render → the service → **Environment**, set:

| Variable | Value |
|---|---|
| `R2_ACCOUNT_ID` | from step 1.5 |
| `R2_ACCESS_KEY_ID` | from step 1.4 |
| `R2_SECRET_ACCESS_KEY` | from step 1.4 |
| `R2_BUCKET` | e.g. `bias-beat-packages` |
| `R2_ENABLED` | `1` |
| `R2_PRESIGN_TTL` | `300` (optional; seconds, clamped 30–3600) |
| `R2_DROP_BLOB_AFTER_UPLOAD` | `0` — **leave at 0** (see below) |

Save (Render restarts the service). Then verify with a throwaway upload:

1. Upload a package; its download should 302 to a
   `*.r2.cloudflarestorage.com` URL and the file should arrive intact.
2. Hide a map (admin) and confirm an anonymous download 404s.
3. Check the bucket in the Cloudflare dashboard: one object under
   `packages/`.

From now on new/replaced packages dual-write. Existing rows still serve
from blobs until step 4.

## Step 4 — Migrate existing blobs

**Easiest: the admin button.** With R2 enabled (step 3), sign in as
admin, open `/admin`, and click **Migrate existing packages to R2**
under "R2 usage guard". It runs server-side with the service's own
env vars (no secrets to copy), migrating a few packages per request
(`POST /admin/r2-migrate`, admin + CSRF only, batch clamped to 5)
and looping until the status line reads "0 still blob-only". Safe to
close the tab mid-run and click again later — keyed rows are skipped
and blobs are kept. Progress counts also appear in
`/admin/r2-usage.json` under `migration`.

Alternatively run the migration script somewhere that can reach
Neon + R2 — your own machine is fine. You need the Neon
`DATABASE_URL` (Neon dashboard / Render env) and the same `R2_*`
values, in your shell environment only:

```bash
cd bias-beat-library
export DATABASE_URL='postgresql://…'        # from Neon, do not commit
export R2_ACCOUNT_ID='…' R2_ACCESS_KEY_ID='…' \
       R2_SECRET_ACCESS_KEY='…' R2_BUCKET='bias-beat-packages'

# 1. Dry run (default): report only, no uploads, no DB writes,
#    works even without the R2 vars.
python3 scripts/migrate_blobs_to_r2.py

# 2. Smoke test on a couple of rows, then the full run.
python3 scripts/migrate_blobs_to_r2.py --apply --limit 2
python3 scripts/migrate_blobs_to_r2.py --apply

# 3. Re-run: everything should report "already in R2, verified"
#    with uploaded=0 (idempotent).
python3 scripts/migrate_blobs_to_r2.py --apply
```

The script uploads each blob to its content-addressed key, verifies via
HEAD (size + SHA-256 metadata), and only then writes `file_r2_key`.
Rows that fail keep their old key and are reported; fix the cause and
re-run. **It never deletes or modifies `file_blob`.** Exit code is
non-zero if any row errored. `R2_ENABLED` is not required for the script
(running it is the explicit intent), but downloads only redirect once
the web service has `R2_ENABLED=1` (step 3).

Afterwards, spot-check downloads of a few older maps (they should now
redirect), and watch Neon storage / Render logs for a few days.

## Rollback

- **Instant**: set `R2_ENABLED=0` in Render (or remove it). Downloads
  fall back to DB blobs, uploads go blob-only, keys are ignored. This
  works because blobs were kept (`R2_DROP_BLOB_AFTER_UPLOAD=0` and the
  migration never deletes them).
- **Code rollback**: reverting to pre-R2 code is also safe; the
  `file_r2_key` column is simply unused. Objects left in R2 are inert.
- **Token compromise**: revoke the R2 API token in Cloudflare (existing
  presigned URLs die with it), create a new one, update Render env.

## About `R2_DROP_BLOB_AFTER_UPLOAD` — leave it off for now

Setting it to `1` makes new/replaced uploads store `file_blob = NULL`
after a verified R2 write, which is where the Neon space saving comes
from. Do not enable it until R2 downloads have run cleanly for a while,
because for those rows rollback stops being instant (no blob to fall
back to — you'd re-enable R2 or restore from backup), and two features
still read the package blob: non-MP3 song previews (served by extracting
audio from the package) and legacy leaderboard max-score backfill.
Existing rows' blobs are never dropped by any code path here; reclaiming
that space later is a separate, deliberate step (verify every row has a
key + object first, take a Neon backup, then null blobs in a one-off
script — not included on purpose).

## Reference

- Code: `r2_storage.py` (stdlib SigV4 client — presigned GET, signed
  PUT/HEAD/DELETE; no boto3), `app.py` (`store_package_r2`, download
  redirect), `db.py` (`file_r2_key` column + boot migration),
  `scripts/migrate_blobs_to_r2.py`, tests in `tests/test_r2.py`
  (fake R2; no network or credentials needed).
- Endpoint/region: `https://<R2_ACCOUNT_ID>.r2.cloudflarestorage.com`,
  SigV4 region `auto`, path-style `/<bucket>/<key>`.


## Limit guardrails — staying inside the free tier

Cloudflare has **no hard spend cap**, so the app enforces its own
conservative caps and falls back to DB blobs before the free
allowance (10 GB-month storage, 1M Class A, 10M Class B) is reached:

| Metric | Warn (70%) | Hard stop (90%) | At hard stop |
|---|---|---|---|
| Catalogued R2 storage | 7 GB | 9 GB | New dual-writes skipped, blob-only |
| Class A ops/month (PUT) | 700k | 900k | Dual-writes skipped, blob-only |
| Class B ops/month (HEAD/GET) | 7M | 9M | Downloads serve DB blob, no presign |

- Counters live in `r2_usage_monthly` (one row per UTC month),
  reserved atomically **before** each PUT/HEAD/presigned download,
  so concurrent workers cannot race past a cap and failed requests
  still count. The migration script reserves through the same guard.
- Warn/hard/blocked events log a warning and create a deduped
  `admin_alerts` row shown on `/admin`. Live status:
  `/admin` (R2 usage guard + Upload guard sections) and
  `GET /admin/r2-usage.json` (admin session required).
- Tune via `R2_GUARD_*` env vars (see `.env.example`); values clamp
  to the free tier. `R2_GUARD_ENABLED=0` disables — do not, unless
  you accept uncapped billing.
- **Limits of internal counters:** they cannot see dashboard/other-
  tool operations, orphaned objects from deleted listings, or a
  Cloudflare billing cycle offset from the UTC calendar month.
  Storage shown is distinct catalogued objects only. The 90% caps
  are the buffer for that blindness.

### Cloudflare billing alerts (Clifton, after enabling R2)

1. Cloudflare dashboard → **Billing** → **Notifications** (or
   **Manage Account → Notifications**): create a billing/usage alert
   at the lowest threshold offered (e.g. US$1, then US$5) to your
   email. Any alert firing means usage left the free tier —
   immediately set `R2_ENABLED=0` in Render and investigate.
2. R2 → your bucket → **Metrics**: glance monthly at storage,
   Class A and Class B operations; compare with `/admin/r2-usage.json`.
   A big gap means something outside the app is using the bucket.
3. Keep the API token bucket-scoped (Object Read & Write, this
   bucket only) so a leaked token cannot touch anything else.

### Periodic usage check

`scripts/check_r2_usage.py` reads the internal counters and exits
0 (ok) / 2 (warn) / 3 (hard) for schedulers:

```bash
DATABASE_URL=… python3 scripts/check_r2_usage.py [--json]
```

Run it weekly (cron, Render cron job, or manually) and after any
reel/traffic spike. Warn = check the Cloudflare metrics page;
hard = R2 is already falling back to blobs, decide whether to wait
for the month rollover, clean orphans, or raise caps deliberately.

## Upload abuse protections

Independent of R2, uploads are bounded so one account cannot fill
storage (defaults in `upload_guard.py`, tune via `UPLOAD_*` env):

| Protection | Default |
|---|---|
| Per-user daily quota | 50 files / 1 GB (established) |
| New accounts (<7 days) | 10 files / 250 MB per day |
| Hourly rate | 60/hour (new: 20/hour) |
| Package size | 25 MB (existing cap) |
| Song/chart duration | 600 s max |
| Exact duplicate | Same-owner re-upload rejected; bulk exact-hash skipped; R2 keys content-addressed |
| Global storage | Warn 7 GB, hard stop new unique packages at 9 GB distinct bytes |
| Admins | Exempt from per-user quotas, not from global/duration caps |
| Alerts | Quota hits, global warn/hard, R2 warn/hard → deduped `admin_alerts` on `/admin` with Resolve |

Quota is reserved atomically per publish/replace/bulk item
(`upload_usage_daily`); skipped duplicates do not consume quota.
