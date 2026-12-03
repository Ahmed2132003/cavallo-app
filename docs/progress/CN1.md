## CN1 - Comments: author name in every response (audit + tests) - STATUS: APPLIED (2026-12-03)
SUMMARY: Verified on Linux/Postgres 14. makemigrations clean. social/tests/test_comment_user_public.py, accounts/tests/test_user_public_serializer.py and social/tests/test_api.py: 125 passed; the 4 concurrency tests pass when run alone (they error only under xdist). No code change needed.
FILES: none changed
INTERFACES: none changed
DECISIONS: none
TESTS: Postgres14 as above. Not run: rest of accounts (password reset tests need real Redis), other apps, Windows.
CARRY-OVER: none found; social/views.py comment responses go through CommentSerializer (grep).
RISKS: "User" fallback is not localized.
DEVIATIONS: none
