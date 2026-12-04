## SD8 - Demo QA guide + one-command run - STATUS: APPLIED (2026-12-05)

SUMMARY:
Adds `seed_demo --all`. It turns on --media, --engagement, --commerce and --verify, so SD1 to SD5 run in their existing order. It then runs verify_demo_feed and verify_demo_analytics --rollup, and raises CommandError on a missing SUMMARY line or any FAIL. Adds docs/DEMO_QA.md and 4 tests.

FILES:
EDIT accounts/management/commands/seed_demo.py
NEW docs/DEMO_QA.md
NEW accounts/tests/test_seed_demo_all.py

INTERFACES:
python manage.py seed_demo --all [--reset] [--traders N] [--customers N] [--password-file PATH]
accounts.management.commands.seed_demo.parse_summary(text) -> (passed, failed, skipped) | None
accounts.management.commands.seed_demo.run_verifier(name, buffer_out, *args) -> None
Command._run_verifiers(traders, customers, seeded_at) -> None
Output lines under --all: "Seeded at <iso>", "Demo verification: feed X PASS/Y FAIL/Z SKIP, analytics X PASS/Y FAIL/Z SKIP", "Demo seed complete and verified.", "Verifiers skipped: need at least 1 trader and 1 customer."

DECISIONS:
- seeded_at is taken just before the seeding transaction and passed to verify_demo_analytics.
- A "Seeded at" line is printed so the analytics check can be repeated with --seeded-at.
- Each verifier's output is echoed before its summary is judged. If the feed verifier fails, the analytics verifier does not run.
- If a verifier itself raises CommandError, it propagates, and its captured output is not echoed.
- When the verifiers are skipped, "Demo seed complete and verified." is not printed.

DEVIATIONS:
- The spec's port 8090 is wrong. The context shows dev web on 8095.
- The django imports of seed_demo.py are outside the visible ranges. The two helpers and the new stdlib imports therefore sit after `from pathlib import Path`, above the django imports. This keeps every anchor verbatim, but a linter may report E402 on the later imports.
- timezone is imported inside handle() as `django_timezone`, and call_command inside run_verifier, to avoid colliding with unseen imports.
- The brief says --media needs ffmpeg. The context shows ffmpeg is needed only when the demo reel asset is missing, and SD2 says that asset was committed. The doc says this.
- The standalone verifier commands in the doc pass --traders 100 --customers 100, because their defaults (6/24) do not match the default seed.
- Staging: no manual start command, env file or permanent port is visible in the supplied context. docker-compose.staging.yml was not included. The doc quotes only the P-104 script and marks the rest "not verified here". The "exact staging commands" goal is therefore only partly met.
- The doc lists a .env file as a prerequisite to the two commands.

TESTS:
NOT RUN: py_compile.
NOT RUN: accounts/tests/test_seed_demo_all.py (4 tests).
NOT RUN: test_seed_demo.py and test_seed_demo_commerce.py.
NOT RUN: the two-command run on a fresh database.
NOT RUN: every command in docs/DEMO_QA.md, including staging and the phone checklist.
QUICK note: test_parse_summary uses no database, but it needs Django and the project settings to load on the applier host.

CARRY-OVER:
- Add exact staging start and stop commands once docker-compose.staging.yml and its env setup are supplied.
- Any verifier FAIL found on the first real run becomes a new part.

RISKS:
- The real two-command run may end in CommandError. verify_demo_feed and verify_demo_analytics have never been run, and SD6 warns that view metrics may FAIL (record_view_event age limit). --all now treats any FAIL as fatal.
- test_all_enables_media_engagement_commerce calls the real verifiers at 6/24, so it fails for the same reason if they report a FAIL. It may also be slow.
- test_all_skips_verifiers_without_customers assumes the media, engagement and commerce seed and verify steps work with 0 customers. The context does not show this. If it fails inside those steps, remove the test or fix it in a new part.
- A 100x100 seed has not completed in any earlier progress note supplied for engagement or commerce. Runtime, including feed scanning, is unknown.
- ffmpeg and Pillow in the container image are not confirmed.
- The apply tool must handle the short ANCHOR lines (`        )`, `            )`) by matching them together with their unique BEFORE blocks.

APPLIER NOTE (2026-12-05): one Claude message (account 4, codecreativity49, fresh chat); GPT analyst step skipped, brief written by the orchestrating agent; base part/SD7 (APPLIED, unverified). No hand edits to the patch. STATUS is PARTIAL because the staging commands in docs/DEMO_QA.md are not complete (see DEVIATIONS). Only py_compile was run here; Django, Docker and Postgres are not available.

FOLLOW-UP (2026-12-05): the staging gap is closed. Section 4 of docs/DEMO_QA.md now has the exact staging start, migrate, status, logs and stop commands, the .env rules, deploy.sh and the P-104 local check, written by Claude from docker-compose.staging.yml, scripts/deploy/deploy.sh, config/settings/staging.py and .env.example (account 2, one message, no hand edits). NOT RUN: every staging command. Known doc/code mismatch left for a later part: .env.example says blank NUM_PROXIES is 0 but staging.py defaults to 1; OBJECT_STORAGE_ENDPOINT_URL is missing from .env.example. SD8 itself is still unverified.
