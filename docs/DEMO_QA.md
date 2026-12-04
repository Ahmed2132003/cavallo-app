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

**Demo data is dev only.** `seed_demo` refuses to run when the settings module is prod, production or staging. There is no staging seed path.

The staging stack is defined in `docker-compose.staging.yml` (db, redis, web, celery_worker, celery_beat, with resource limits). `STAGING_DEPLOYMENT_NOTES.md` records a local check of that stack: isolated compose project `scd-p104`, web on port 8010. The only command given there is this script, run from `D:\Cavallo\scd-backend`:

```powershell
& D:\Cavallo\_scripts\p104_step2.ps1
```

It is a resource-limit test. The script is outside the repo, and it removes the `scd-p104` containers and volumes when it ends, so it does not leave a staging server running.

A manual start command, the staging env file and a permanent staging port are not verified here. Deployment to the VPS is marked BLOCKED in the staging notes. Ports 8095, 5435 and 6381 above are the dev ports.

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
| `ffmpeg not found` | ffmpeg is only needed when `scripts/demo_assets/demo_reel.mp4` is missing. Restore that file from git, or install ffmpeg in the image (untested here). |
| `Pillow is not installed` | Rebuild: `docker compose up -d --build`. |
| `seed_demo refuses to run on ...` | You are on prod or staging settings. Use the dev compose stack. |
| `No demo traders found` | Seed first, then run the verifier. |
| `Seed size mismatch` | Pass the same `--traders` and `--customers` you seeded with. |
| `<verifier> reported n FAIL` | Read that verifier's table above the error. Report the FAIL rows as a finding. |
| Port already in use | Find the process with `netstat -ano \| findstr :8095` (or 5435, 6381, 9010, 9011) and stop it. |
| Something else fails | `docker compose ps` and `docker compose logs web --tail 100`. |
