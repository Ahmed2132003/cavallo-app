## SD6 - Analytics verification: expected vs computed - STATUS: APPLIED (2026-12-05)


SUMMARY:
Adds `verify_demo_analytics`, which compares windowed expectations from the seed formulas with the five metric functions for at least 5 traders. It prints a PASS/FAIL/SKIP table, period notes, one line per FAIL and the SUMMARY line. Interest metrics are SKIP. No findings are available yet because the command has not been run.

FILES:
analytics/management/__init__.py (new, empty)
analytics/management/commands/__init__.py (new, empty)
analytics/management/commands/verify_demo_analytics.py (new)
analytics/tests/test_verify_demo_analytics.py (new, 4 tests)

INTERFACES:
python manage.py verify_demo_analytics [--traders 6] [--customers 24] [--sample 5] [--days 30] [--rollup] [--seeded-at ISO]
expected_for_trader(j, traders, customers, date_from, date_to, now, views_complete=True) -> {(metric, function): value | Skip}
actual_for_trader(business, date_from, date_to) -> {(metric, function): value}
compare(expected, actual) -> [Result(metric, function, expected, actual, result, reason)]
skip_missing_rollups(expected, coverage) -> dict
format_row(trader, result) -> str
format_failure(trader, result) -> str
check_seed_size(traders, customers) -> None, raises CommandError

DECISIONS:
Expected values count only actions and orders whose seed timestamp falls inside the period. expected_counts and expected_trader_totals have no dates, so they are used to report how much falls outside it.
"confirmed" follows C.SALES_STATUSES (confirmed and beyond). "completed" means delivered.
"saves" means content saves (the formulas give 0). Product saves are checked separately as "product_saves".
View-derived metrics are SKIP when rollup coverage of the period is incomplete.
--sample values below 5 are raised to 5. The first K traders are checked.

DEVIATIONS:
--rollup calls compute_daily_stats(day) before run_bi_rollups(day). The context shows run_bi_rollups only marks existing BusinessDailyStats rows, so calling it alone may leave days uncovered. This means --rollup also writes whatever compute_daily_stats writes.
Added the --seeded-at option, because seed timestamps depend on when the seed ran.
view_event_id is not used: the expected counts do not need it.

TESTS:
NOT RUN: the new test file (4 tests).
NOT RUN: the analytics and accounts seed suites.
NOT RUN: seed_demo followed by verify_demo_analytics --rollup (Docker and Postgres are not available to the applier).

CARRY-OVER:
Interest metrics (overview, product rows, funnel stage and its two conversion rates) are SKIP. The supplied formulas do not say which chats create ConversationProductInterest rows. A later part should confirm this in accounts/demo_commerce.py and add the expectation.
Any FAIL found on the first real run becomes a new part.

RISKS:
Assumption: compute_daily_stats can be called directly and creates a BusinessDailyStats row per business (its body is not fully in the context).
Assumption: orders.services.compute_total(quantity, price) returns a Decimal, and analytics.utils.ratio accepts zero denominators as metrics.py implies.
Assumption: sales currency is EGP, taken from the SD5 progress note.
Assumption: each viewer's view is a single event, so unique views equal views.
record_view_event may not keep an old occurred_at (EVENT_MAX_AGE_HOURS is 48). If so, view metrics can FAIL because of how the seed stored the events rather than because of metrics.py. Check this before assigning a fix.
Without --seeded-at, running the check later than the seed (especially on another day) can cause false FAILs.
The default period ends at default_date_to and may exclude seeded rows 30 days back. The notes show how many fall outside.
The two __init__.py files are written as NEW because the context does not show them. If analytics/tests.py exists, the analytics/tests/ path could clash with it.

APPLIER NOTE (2026-12-04): one Claude message (account 8, fresh chat); GPT analyst step skipped, brief written by the orchestrating agent; base part/SD5 (APPLIED, unverified). No hand edits to the patch. Claude said DONE; recorded PARTIAL because the interest metrics (overview interests, product rows interests, funnel interested stage and conversions) are SKIP: the seed formulas do not say which chats create interest rows. Both new Python files compile (py_compile); Docker, Postgres, pytest and the real run of verify_demo_analytics are NOT RUN. Not run means no analytics findings exist yet.

FOLLOW-UP (2026-12-05, branch part/SD6b): the interest metrics are no longer SKIP. `interests_in_window(j, traders, customers, date_from, date_to, now) -> int` fills overview interests and interested_customers, product interests, funnel.interests and the two funnel rates; INTEREST_REASON is removed. The CARRY-OVER entry for interest metrics is resolved.
APPLIER NOTE (2026-12-05): FOLLOW-UP SD6b (interest metrics) on branch part/SD6b, based on part/SD6 (APPLIED, unverified). One Claude message (account 3, eduvia.ai, fresh chat); GPT step skipped, brief by the orchestrating agent. ONE HAND EDIT TO THE PATCH FILE (not to code): edit #7 of the test file had an ANCHOR that skipped a blank line, so apply_edits refused it; I changed that anchor to the blank line. Original kept at handoff/SD6b_claude.orig.txt. Both files compile (py_compile). NOT RUN: the three new tests, the existing tests, the real seed plus verify_demo_analytics run (Docker, Postgres, Django not available here). Trader chats start without a product (checked in _seed_trader_chat), so they create no interest rows.
