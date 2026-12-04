# Cavallo demo QA guide

## 1. Two commands: fresh DEV database to verified demo data

Run these in PowerShell from the backend repo folder (the one with `docker-compose.yml`).

Before you start:

- Docker Desktop is running.
- A `.env` file exists in the repo folder. The compose file reads it. If you do not have one, create it from `.env.example` and fill in the values.

```powershell
docker compose up -d --build
docker compose exec web sh -c "python manage.py migrate --noinput && python manage.py seed_demo --reset --all"
```

The `sh -c "..."` quoting works as written in PowerShell. `&&` runs inside the container, so it also works in Windows PowerShell 5.

What the second command does:

1. `migrate` creates the tables. It also seeds the plans and categories, so it must run before the seed.
2. `seed_demo --reset --all` removes old demo rows, then seeds 100 traders and 100 customers with follows, media (SD2), engagement (SD4), chats and orders (SD5).
3. It runs its own checks and prints `Verification OK.`
4. It runs `verify_demo_feed`, then `verify_demo_analytics --rollup`. Each prints a table and a `SUMMARY: n PASS, n FAIL, n SKIP` line.

Expected end of a successful run:

- `Verification OK.`
- the two verifier outputs, each with its `SUMMARY:` line and `0 FAIL`
- `Demo verification: feed ... PASS/0 FAIL/... SKIP, analytics ... PASS/0 FAIL/... SKIP`
- `Demo seed complete and verified.`

Any verifier FAIL makes the command end with an error. The demo data is already saved at that point. SKIP is not a failure, but read the SKIP rows: those checks were not verified.

The first run is expected to take several minutes (100 traders and 100 customers). The duration has not been measured here.

## 2. Ports (dev)

| Service       | Host port |
|---------------|-----------|
| web (API)     | 8095      |
| Postgres (db) | 5435      |
| Redis         | 6381      |
| MinIO API     | 9010      |
| MinIO console | 9011      |

Base URL on the PC: `http://localhost:8095`

From a phone on the same Wi-Fi, use `http://<PC-LAN-IP>:8095`. How the mobile app is pointed at this URL, and whether the backend allows that host, are not verified here.

## 3. Dev commands

Start:

```powershell
docker compose up -d --build
```

Stop (keeps the data):

```powershell
docker compose down
```

Wipe everything. **Warning:** `-v` deletes the database and MinIO volumes.

```powershell
docker compose down -v
```

Migrate and seed (full run):

```powershell
docker compose exec web sh -c "python manage.py migrate --noinput && python manage.py seed_demo --reset --all"
```

Re-seed. This is safe to repeat: `--reset` only removes demo users (usernames `demo_...` with `@demo.cavallo.test` emails) and their demo data.

```powershell
docker compose exec web python manage.py seed_demo --reset --all
```

Keep `--reset` when you use `--all`. Without it, old rows keep their old timestamps and the analytics check may report false FAILs.

Pure reset (remove demo data, seed nothing):

```powershell
docker compose exec web python manage.py seed_demo --reset --traders 0 --customers 0
```

Seed check without reset (this still runs the seed steps, then verifies):

```powershell
docker compose exec web python manage.py seed_demo --traders 100 --customers 100 --media --engagement --commerce --verify
```

Feed and analytics verifiers alone. Pass the sizes, because their defaults are 6 and 24.

```powershell
docker compose exec web python manage.py verify_demo_feed --traders 100 --customers 100
docker compose exec web python manage.py verify_demo_analytics --rollup --traders 100 --customers 100 --seeded-at "<value from the 'Seeded at' line>"
```

`--rollup` writes daily statistics. Without `--seeded-at`, a later run (especially on another day) can show false FAILs.

Tests:

```powershell
docker compose exec web pytest accounts/tests/test_seed_demo_all.py
```

## 4. Staging

**Demo data is dev only.** `seed_demo` refuses to run when the settings module is prod, production or staging. There is no staging seed path. For demo QA, including a staging-like rehearsal, use the dev stack (sections 1 to 3).

VPS deployment is BLOCKED according to `STAGING_DEPLOYMENT_NOTES.md`: the VPS details and the domain are still open. Ports 8095, 5435 and 6381 above are the dev ports, not staging ports.

### 4.1 What the staging stack is

Defined in `docker-compose.staging.yml`, with settings `config.settings.staging`:

- Services: `db` (Postgres 16), `redis` (Redis 7), `web` (daphne), `celery_worker` (`--concurrency=2`), `celery_beat`. Each has CPU, memory and swap limits.
- No source bind mount. The image is built from the checked-out commit, so rebuild after changing code.
- No MinIO. Media and backups use real object storage (`OBJECT_STORAGE_*`).
- `web` is published only on `127.0.0.1:${WEB_HOST_PORT:-8000}`. `db` and `redis` publish no ports.

### 4.2 The `.env` file

Put `.env` next to `docker-compose.staging.yml`. Never commit it. `.env.example` shows most of the variable names.

| Variable | Rule |
|---|---|
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | Required. |
| `SECRET_KEY` | Required. |
| `ALLOWED_HOSTS` | Required. There is no default. |
| `CORS_ALLOWED_ORIGINS` | Listed as required by the compose file. The settings fall back to an empty list. |
| `DATABASE_URL` | Required. The host must be `db`, and the user, password and database must match the `POSTGRES_*` values. |
| `REDIS_URL` | Required. The host must be `redis`. |
| `OBJECT_STORAGE_*` | Required. Also set `OBJECT_STORAGE_ENDPOINT_URL` if the storage is not AWS S3 (this name is not in `.env.example`). |
| `JWT_ACCESS_TTL_MINUTES` | Must be 15 or less, or the app refuses to start. |
| `NUM_PROXIES` | Defaults to 1 in staging. Use 2 if Cloudflare is also in front of the VPS proxy. |
| `WEB_HOST_PORT` | Optional. Defaults to 8000. |

If you start from `.env.example`, change `NUM_PROXIES=0` to `1` (or `2`). A copied `0` overrides the staging default.

Staging always sends email through SMTP, so fill in the `EMAIL_*` values from `.env.example` for password reset emails. `SENTRY_DSN` may stay empty, which disables Sentry.

### 4.3 Manual commands

**Warning:** the compose file sets no project name, so by default Docker Compose takes it from the folder name. Do not run these commands in a folder that also runs your dev stack: they can act on the dev containers and data. Use a separate checkout in a differently named folder, or add `-p <separate-name>` to every command.

These commands are the same in PowerShell and in a Linux shell. Run them from the checkout that holds the staging `.env`.

Build and start:

```
docker compose -f docker-compose.staging.yml up -d --build
```

Migrate (needed on a fresh database and after an update with new migrations):

```
docker compose -f docker-compose.staging.yml exec web python manage.py migrate --noinput
```

Status and logs:

```
docker compose -f docker-compose.staging.yml ps
docker compose -f docker-compose.staging.yml logs web --tail 100
docker compose -f docker-compose.staging.yml logs celery_worker --tail 100
docker compose -f docker-compose.staging.yml logs celery_beat --tail 100
```

Stop (keeps the volumes):

```
docker compose -f docker-compose.staging.yml down
```

**Warning:** `down -v` also deletes the `postgres_data` and `celerybeat_data` volumes. This destroys the staging database.

```
docker compose -f docker-compose.staging.yml down -v
```

### 4.4 Updating with `deploy.sh`

Prefer the script over the manual commands when updating the VPS, because it takes a database backup before it migrates. It is a bash script, run on the VPS from the repository checkout. Replace `<git-sha>` with the commit to deploy (7 to 40 lowercase hex characters):

```bash
bash scripts/deploy/deploy.sh staging <git-sha>
```

What it does, in order:

1. Fetches from `origin` and checks out that commit (detached).
2. Builds the images.
3. Starts `db` and `redis` and waits for them.
4. Backs up the database with `scripts/deploy/backup_db.sh`. It stops if no backup object key is reported.
5. Runs migrations.
6. Starts all services with `--remove-orphans` and prints their status.

It refuses to run while another staging deploy holds the lock. The manual commands above take no backup.

### 4.5 Health check

Run `docker compose -f docker-compose.staging.yml ps`. All five services should be up, and `db` and `redis` should be healthy. The compose file defines no health check for `web`, `celery_worker` or `celery_beat`.

No health URL is documented. The local P-104 check saw HTTP 404 on `/`, which shows only that the web server answers. Replace 8000 if you set `WEB_HOST_PORT`.

Linux:

```bash
curl -i http://127.0.0.1:8000/
```

PowerShell:

```powershell
curl.exe -i http://127.0.0.1:8000/
```

A different status may mean, for example, that `127.0.0.1` is not in `ALLOWED_HOSTS`. This request was not verified here.

### 4.6 Local resource-limit check (P-104)

`STAGING_DEPLOYMENT_NOTES.md` records a local check of this stack: isolated compose project `scd-p104`, web on port 8010. The script is outside the repo. Run it from `D:\Cavallo\scd-backend`:

```powershell
& D:\Cavallo\_scripts\p104_step2.ps1
```

It is a resource-limit test, and it removes the `scd-p104` containers and volumes when it ends, so it does not leave a staging server running.

## 5. Demo credentials

- Traders: `demo_t001` to `demo_t100`
- Customers: `demo_c001` to `demo_c100`
- Emails: `<username>@demo.cavallo.test`
- All demo users share one password, saved in `.demo_seed_password` in the repo folder. The file is gitignored. Never commit it or paste it into docs or chats.

Read it:

```powershell
Get-Content .demo_seed_password
```

The password is also printed once, when the file is first created. Later runs reuse the file and do not print it. Whether the app's login screen takes the username, the email or both is not verified here.

## 6. Manual checklist on the phone

Demo users follow every demo trader, which affects the discover and suggestion checks.

- [ ] Log in as `demo_c001`.
- [ ] Home feed order: follows first, then interested, similar, nearby, suggestions, older follows, own. Compare with the lists printed by `verify_demo_feed` (some tiers may be empty).
- [ ] Search for a trader by name (take a name from the `verify_demo_feed` output). The trader appears.
- [ ] Discover: traders you already follow are hidden. With only demo data the screen may have little or nothing to show.
- [ ] Open the product `Demo Product demo_t001`: it shows 3 images.
- [ ] Open the post `Demo post demo_t001`: it shows 3 images.
- [ ] Open comments on a demo post or reel: each comment shows the author's name.
- [ ] Open a chat with a demo trader: seeded messages are there, and a new message sends.
- [ ] Check this customer's orders and their link to the chat.
- [ ] Log out, then log in as `demo_t001`.
- [ ] Trader side: orders show all six statuses (pending, confirmed, processing, shipped, delivered, cancelled).
- [ ] Open the trader analytics screen and compare with the `demo_t001` rows from `verify_demo_analytics`. Use the same period (the command defaults to 30 days).
- [ ] Optional, featured trader first. **This changes data** (it activates Featured subscriptions for `demo_t001` to `demo_t005`):

```powershell
docker compose exec web python manage.py verify_demo_feed --traders 100 --customers 100 --mark-featured 5
```

Then check that featured traders come first among suggestions. Because demo users already follow them, you may need an account that does not. This phone step is not verified here.

## 7. Troubleshooting

| Message or symptom | What to do |
|---|---|
| `No Plan with code='free'` | Run `docker compose exec web python manage.py migrate --noinput`, then seed again. |
| `ffmpeg not found` | The Dockerfile installs ffmpeg, so this means the image is stale. Rebuild: `docker compose up -d --build`. |
| `Pillow is not installed` | Rebuild: `docker compose up -d --build`. |
| `seed_demo refuses to run on ...` | You are on prod or staging settings. Use the dev compose stack. |
| `No demo traders found` | Seed first, then run the verifier. |
| `Seed size mismatch` | Pass the same `--traders` and `--customers` you seeded with. |
| `<verifier> reported n FAIL` | Read that verifier's table above the error. Report the FAIL rows as a finding. |
| Port already in use | Find the process with `netstat -ano \| findstr :8095` (or 5435, 6381, 9010, 9011) and stop it. |
| Something else fails | `docker compose ps` and `docker compose logs web --tail 100`. |
