## SD6 - Analytics verification: expected vs computed - STATUS: APPLIED (2026-12-05)

SUMMARY:
Removes the interest SKIP from verify_demo_analytics and replaces it with expectations computed from the seed formulas. The new helper `interests_in_window` counts the customer chats (i, j) planned by `commerce.planned_actions` whose `commerce_base(i, j, now)` falls in the window. That count is the expected value for six metric keys. Three tests were added. Interest findings will only appear on the first real run.

FILES:
- analytics/management/commands/verify_demo_analytics.py (edited)
- analytics/tests/test_verify_demo_analytics.py (edited, 3 tests and the imports they need)

INTERFACES:
- `interests_in_window(j, traders, customers, date_from, date_to, now) -> int`
- `INTEREST_REASON` is removed. Nothing else in the context references it.
- `expected_for_trader(...)` signature is unchanged. These keys now hold numbers, no longer Skip:
  - ("interests", build_overview), ("interested_customers", build_overview), ("interests", build_product_rows), ("funnel.interests", build_funnel): the int count.
  - ("funnel.rate.views->interests", build_funnel): `ratio(interests, product_views)` if views_complete, else None.
  - ("funnel.rate.interests->orders", build_funnel): `ratio(ordering, interests)`.
- `is_view_derived` now also returns True for "funnel.rate.views->interests", so incomplete rollups give SKIP with the existing "rollups missing" reason.

DECISIONS:
- Expected interests equal `interested_customers`, the funnel stage and the PRODUCTS total, because there is one chat per (customer, trader) and one demo product per trader. This matches `build_funnel(interested=interests["customers"])`.
- The views->interests rate follows the pattern of `funnel.overall_rate`: None when views are incomplete, then SKIP via `skip_missing_rollups`. This needed the one-line `is_view_derived` change, which the brief did not list.
- The rate definitions were taken from `build_funnel`: `ratio(counts[b], counts[a])`. `ordering` is the distinct customers with orders in the window, as in the existing funnel expectations.
- The module docstring did not mention the interest skip, so it is unchanged.
- The new tests are pure: no database and no real seed. This also holds for the existing tests that need the seed (the first and last of the four); the new ones do not.

DEVIATIONS:
- The brief says trader-to-trader chats create no interest rows. The context does not settle it: `_seed_trader_chat` is not included (accounts/demo_commerce.py lines 231-250 are missing). Only the module docstring says trader chats have "start" and "reply" messages and no product message. I assumed no rows and counted none. If that helper passes a product to `start_conversation`, the first real run will show interest FAILs for traders with trader chats (t001 to t004, t006 at the test size), and that would be a finding.
- The brief asks whether rollups use `first_opened_at` or `created_at`. The context shows `first_opened_at` in both `rollups._product_rows` and `metrics.interest_counts`. So `ProductDailyStats.interests` and the live count use the same day definition. No difference by design. The verifier only checks the live counts, and the per-day trend rollup is not verified.
- The commerce timestamps make the order (base+10 min) and the interest (base) fall on the same UTC day, since base has zero minutes and the hour is at most 23. So `interests->orders` has no day-edge mismatch in the seed itself.

TESTS:
- NOT RUN: `py_compile` of both files, including by me.
- NOT RUN: the three new tests (test_interests_in_window_counts_planned_customer_chats, test_expected_interest_keys_are_not_skipped, test_interest_rates), and the existing 4 tests.
- NOT RUN: seed_demo followed by verify_demo_analytics --rollup. No metric result (PASS or FAIL) is known.
- The new tests assume 12 customer chats per trader at 6x24. That follows from the formulas and is checked there by the parity rule, not by a run.

CARRY-OVER:
- Run the FULL commands. Any interest FAIL becomes a new part, without fixing metrics here.
- Update docs/progress/SD6.md (applier): the interest SKIP and the CARRY-OVER entry are resolved.
- SD6 stays unverified until a real run with Docker and Postgres.

RISKS:
- `_seed_customer_chat` stamps interest rows only when the conversation is new (`new_conv`). If a conversation existed before `--commerce` ran, its interest keeps the real creation time (default `timezone.now`). The expected count would then be too high and give a FAIL that comes from the seed order, not from metrics.py. Use `seed_demo --reset` for the real run.
- `day_bounds` is not in the context. The verifier uses UTC dates in `_in_window`, as it already does for orders. If `day_bounds` uses another timezone, interests near midnight could mismatch.
- `ratio` behaviour with a zero denominator is assumed to return None, as the earlier parts assumed. The tests use the same helper, so they would not catch a wrong assumption.
- The test `test_expected_interest_keys_are_not_skipped` expects the views->interests rate to be a non-Skip value (possibly None) with a wide window. It does not assert a numeric value.

APPLIER NOTE (2026-12-05): FOLLOW-UP SD6b (interest metrics) on branch part/SD6b, based on part/SD6 (APPLIED, unverified). One Claude message (account 3, eduvia.ai, fresh chat); GPT step skipped, brief by the orchestrating agent. ONE HAND EDIT TO THE PATCH FILE (not to code): edit #7 of the test file had an ANCHOR that skipped a blank line, so apply_edits refused it; I changed that anchor to the blank line. Original kept at handoff/SD6b_claude.orig.txt. Both files compile (py_compile). NOT RUN: the three new tests, the existing tests, the real seed plus verify_demo_analytics run (Docker, Postgres, Django not available here). Trader chats start without a product (checked in _seed_trader_chat), so they create no interest rows.
