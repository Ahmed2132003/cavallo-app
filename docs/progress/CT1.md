## CT1 - Countries list API + country validation (Arab world) - STATUS: APPLIED (2026-12-03)
SUMMARY: Ran on Linux/Postgres 14. Strict ISO2 validation broke existing tests that posted country "Egypt"; updated those fixtures to "EG"/"SA". makemigrations --check clean. businesses 116 pass (2 failures in test_me_featured_fields also fail on baseline CV00B). search 63 pass. core pass. products 74, ratings 27 pass.
FILES: businesses/tests/test_api.py, businesses/tests/test_permission_sweep.py, search/tests/tests/test_services.py (fixture country values only)
INTERFACES: none changed
DECISIONS: Kept strict ISO2 validation; fixed tests instead of accepting legacy names.
TESTS: Linux Postgres14: businesses 116 pass (2 baseline-failing me_featured_fields), search 63, core pass, products 74, ratings 27. Not run: other apps.
CARRY-OVER: none
RISKS: Clients sending country names get 400; deploy 0012 first.
DEVIATIONS: Test fixtures edited by hand, not via Claude chat.
