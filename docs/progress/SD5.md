## SD5 - seed_demo: chats and orders between traders and customers - STATUS: APPLIED (2026-12-03)
SUMMARY: seed_demo --commerce (requires --media) creates deterministic customer-trader and trader-trader chats, messages and orders with all six real statuses (pending, confirmed, processing, shipped, delivered, cancelled; the spec's "completed" is delivered), valid event history, and timestamps spread over 30 days. Chat creation and sending moved into chat/services.py; the views call it. Services do not broadcast or dispatch push, the views keep that.
FILES: chat/services.py (new), chat/views.py, accounts/demo_commerce.py (new), accounts/management/commands/seed_demo.py, accounts/tests/test_seed_demo_commerce.py (new, 10 tests, written by hand)
INTERFACES: chat.services.find_conversation/start_conversation/send_message; accounts.demo_commerce.expected_counts/expected_trader_totals/seed_commerce/verify_commerce/reset_commerce(traders,customers)
DECISIONS: at 6 traders x 24 customers: 75 conversations, 222 messages, 36 orders, 102 order events; trader totals 2540, 2610, 2240, 2340, 2190, 2050 EGP. Fewer than 24 customers do not give every trader all six statuses.
DEVIATIONS: hand edit: Claude hit its free limit before chunk 3/3, so the test file was written by hand (the 10 tests of the brief). No MT-TESTS block from Claude.
TESTS: Linux, Postgres 14. New commerce tests 10 passed. chat suite 174 passed. orders suite 95 passed, 2 skipped. seed_demo, media and engagement tests 47 passed (100x100 deselected). Manual seed_demo --reset --traders 6 --customers 12 --media --commerce --verify: Verification OK.
NOT RUN: 100x100 seed, Windows/Docker, Redis channel layer and push (services deliberately do not send them).
CARRY-OVER: none known.
RISKS: none known.
