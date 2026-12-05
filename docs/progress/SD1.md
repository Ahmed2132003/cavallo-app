## SD1 - seed_demo: command skeleton + 100 traders + 100 customers - STATUS: APPLIED (2026-12-03)


SUMMARY: Adds `python manage.py seed_demo [--reset] [--traders 100] [--customers 100] [--verify] [--password-file PATH]`. It refuses prod, production and staging settings before doing anything. It creates deterministic demo traders (`demo_t001..`) and customers (`demo_c001..`) inside one transaction. Traders get a BusinessProfile with an ISO2 country spread over EG, SA, AE, JO, KW, QA, MA and BH, an existing active category, and a valid E.164 phone number. Customers get a CustomerProfile. The Free plan comes from the existing BusinessProfile post_save signal. The command only calls the idempotent `create_free_subscription()` again as a safety net and never builds a Subscription. `--reset` deletes only rows whose username and email are both in the demo namespace. One password is generated once, saved to the gitignored `.demo_seed_password` and printed once. Re-runs reuse the file and print nothing.

FILES:
- NEW accounts/management/commands/seed_demo.py (354 lines)
- NEW accounts/tests/test_seed_demo.py (201 lines)
- EDIT .gitignore (+3 lines)

INTERFACES:
- Command `seed_demo` with options `--reset`, `--traders`, `--customers`, `--verify`, `--password-file`.
- Module `accounts.management.commands.seed_demo` exports:
  - `demo_username(kind, index)`, where kind is "t" or "c", e.g. `demo_username("t", 1) == "demo_t001"`.
  - `demo_email(username)`.
  - `EMAIL_DOMAIN = "demo.cavallo.test"`.
  - `DEMO_USERNAME_REGEX = r"^demo_[tc][0-9]{3,}$"`.
  - `is_valid_e164(value) -> bool`.
  - `make_phone(iso2, rng) -> str`.
  - `reset_demo() -> int`, which deletes demo Subscription, BusinessProfile, CustomerProfile and User rows and returns the number of users removed.
  - `verify_demo(traders, customers) -> list[str]`, where an empty list means OK.
  - `ACTIVE_STATUSES`, `FREE_QUOTA_RANGE`, `SEED_COUNTRIES`, `SEED_ISO`.
- Each profile is seeded from `random.Random(f"seed_demo:{t|c}:{i}")`, so a given index always gets the same values whatever the counts are.
- The password file is `<BASE_DIR>/.demo_seed_password`. Its last non-comment line is the password.

DECISIONS:
- Prod guard: the last segment of `settings.SETTINGS_MODULE` must not be prod, production or staging. DEBUG is not used, because the Django test runner forces it to False.
- `--reset` resets and then seeds with the given counts. A pure reset is `--reset --traders 0 --customers 0`.
- `--verify` runs after seeding. `verify_demo()` is also callable on its own.
- Re-running with smaller counts never deletes extra demo rows. Only `--reset` does.
- Existing demo users are updated in place only when something differs. If the password file is newly generated, existing demo users get the new password so the file stays correct.
- A username that exists with a non-demo email aborts the run with a CommandError, and nothing is touched.
- Password hashing runs once (`make_password`) and the hash is reused for every user.
- Missing free Plan or no active categories fail with a CommandError before any write.
- A free subscription counts as active when its status is trialing or active, its plan code is free and its quota is between 100,000,000 and 104,857,600 bytes.

DEVIATIONS:
- The brief said to use the user-creation service, but `register_user()` forces `username=email`, so it cannot make `demo_t001`. The command uses `User.objects.create(...)` with a pre-hashed password, which is what `create_user` does minus per-user hashing.
- The brief said "verified phone", but BusinessProfile has no phone-verification field in the context file. I added no field. The phone is a valid E.164 value only, and `User.is_business_verified` is left False.
- The brief said "active" subscription. The real service creates status `trialing`, so verification accepts trialing or active.
- Size budget exceeded: about 558 changed lines in 3 files, against about 400. I kept it as one part because the applier required a complete part. Nothing is carried over.
- The context file overrides the brief on file reuse. `accounts/services.py` and the monetization and businesses files are untouched, and the command only imports from them.

TESTS: Run on Linux with Postgres 14. accounts/tests/test_seed_demo.py 16 passed. businesses 132 passed (2 test_me_featured_fields failures also fail on baseline). monetization 105 passed before the first stop (1 baseline featured_ranking failure). makemigrations --check clean. Manual runs on a migrated Postgres DB: seed --reset 3/3 verify OK, rerun no duplicates, --reset 0/0 removes 6, 100/100 verify OK in 3s and again idempotent, 100 free subscriptions, 200 demo users, .demo_seed_password not listed by git status. Not run: Docker compose, rest of monetization after the first failure, Windows.
Applier edit: in test_countries_categories_and_phones the allowed category ids now come from the DB (migration-seeded categories exist in the test DB), instead of only the 3 fixture categories.

CARRY-OVER: None for SD1. SD2 (media) and SD3 (follows) stay out of scope.

RISKS:
- Phone ranges are unverified here. `make_phone` validates candidates with phonenumbers and falls back to the library's example mobile number, so it should always produce a valid number, but this has not been run.
- The tests assume the project has no fixtures that conflict with the `free` Plan. They use `update_or_create(code="free")` and `Product.CURRENCY_CHOICES[0][0]`.
- `is_deleted` on the soft-delete models is read through `getattr` with a default, since `core/models.py` was not in the context file.
- Deleting demo Subscriptions fires the `sync_featured_effective` post_delete signal. It should be fine because the profile still exists at that point, but it has not been run.
- `settings.BASE_DIR` inside the container may not be the host repo directory, so `.demo_seed_password` may not appear on the host. Pass `--password-file` to choose another location.
- `accounts/tests/` is assumed to exist, so I did not add an `__init__.py`. If pytest reports a module-name clash, add one.
- The `settings.SETTINGS_MODULE = ...` override in the production-refusal test depends on pytest-django's `settings` fixture, which the project is assumed to have.
