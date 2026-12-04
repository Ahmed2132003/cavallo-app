## SD7 - Feed, search and discover verification + featured traders - STATUS: APPLIED (2026-12-05)
SUMMARY: Adds `python manage.py verify_demo_feed`. It is read-only except `--mark-featured F`, which activates a Featured subscription for demo_t001..tF through `activate_subscription` with a plan accepted by `plan_grants_featured`, and skips traders that already have an active, unexpired subscription. It calls the real `get_home_feed`, `get_discover_feed` and `get_search_results` and prints a PASS/FAIL/SKIP table. After the table come the first 10 items per feed for each sampled user, a MANUAL STEPS ON THE PHONE block (8 steps) and a final `SUMMARY: n PASS, n FAIL, n SKIP` line. The command writes nothing without the flag. Nothing was run.
FILES: feed/management/__init__.py (new), feed/management/commands/__init__.py (new), feed/management/commands/verify_demo_feed.py (new), feed/tests/test_verify_demo_feed.py (new)
INTERFACES: `Row(user, check, expected, actual, result)`; `check_tier_order(tiers, order=TIER_ORDER) -> (result, actual)`; `check_featured_first(flags) -> (result, actual)`; `format_table(rows) -> str`; `summarize(rows) -> (pass, fail, skip)`; `sample_indices(n, k)`; `find_featured_plan()`; `scan(page_fn, max_pages)`. All are in feed.management.commands.verify_demo_feed. Options are `--traders` (6), `--customers` (24), `--sample` (5), `--mark-featured` (0).
DECISIONS:
- The home-feed tier comes from `FeedEntry.tier`, which the service sets. Home is checked for non-decreasing order along TIER_ORDER, discover along DISCOVER_TIER_ORDER.
- In discover, "featured first" is checked inside tier b only (the suggestions tier), because that is the only tier the service ranks Featured first. Non-b tiers are ordered by recency.
- Featured plan: the active Plan with code in FEATURED_PLAN_CODES and `plan_grants_featured` true, lowest sort_order first. If there is none, CommandError; no plan is ever created. The test fixture does create an "ultra" plan if the test DB has none.
- Check (3) works like this:
  - Posts and reels are checked from the trader's own home plus discover feeds, walked page by page (20 per page, at most 40 pages, stopping when a page adds nothing new).
  - Products are checked from the search service, because no product feed service is shown.
  - If a scan hits the page limit with items still missing, the row is SKIP, not FAIL.
- Check (4): a customer passes if the first home or discover page contains any item of a demo trader business.
- FAIL does not change the exit code.
DEVIATIONS:
- Search takes no user, so the search checks run once under the user "(search)", not per sampled user.
- Product visibility in check (3) comes from the anonymous search service, not from "as that trader".
- Tests 1 and 2 of the brief are separate functions; the 4 tests are test_mark_featured_and_output_structure, test_mark_featured_is_idempotent, test_pure_checks and test_without_mark_featured_writes_nothing.
- No conflict with the context file otherwise.
TESTS: NOT RUN (quick, full, and manual seed/verify). No Docker, no Postgres, nothing executed here.
CARRY-OVER: none. Everything in the brief is delivered, but all of it is unrun.
RISKS:
- Business name: the BusinessProfile name field is not shown. `_biz_name` tries `name`, `business_name`, `display_name`, then `str(obj)`. If none fits, the name column and the search-by-name query will be wrong.
- Product business: product search results are assumed to have `obj.business_id`. If not, product rows give FAIL or SKIP for the wrong reason.
- Package files: I assumed feed/management/, its commands package, and feed/tests/__init__.py (if the repo needs it) do not already exist. A NEW on an existing file will fail on apply.
- Test DB: the fixture assumes a "ultra" Plan can be created with name, code, duration_days, price and currency="EGP". If a migration or the Product currency choices differ, the fixture needs adjusting.
- Featured plan: `activate_subscription` creates a FeaturedSubscription with a storage-plan Plan (ultra/infinity), because only those pass `plan_grants_featured`. Its duration comes from that plan's `duration_days`.
- `discover featured first` assumes `FeedEntry.is_featured` is filled for tier b items. This is true in the shown `_fetch_suggestions_tier`, but the featured source (is_featured or is_featured_effective) lives in `fetch_backfill_tier`, which is not shown.
- Runtime: scanning at large seed sizes (100x100) is bounded but slow. Page size 20 is assumed valid for all three services (it is the documented default).

APPLIER NOTE (2026-12-04): one Claude message (account 9, fresh chat); GPT analyst step skipped, brief written by the orchestrating agent; base part/SD6 (APPLIED, unverified). No hand edits to the patch. Both new Python files compile (py_compile). NOT RUN: Docker, Postgres, pytest, the real seed and verify_demo_feed run. Check (3) reads products through the anonymous search service, and the search checks run once, not per user (Claude's deviations above).
