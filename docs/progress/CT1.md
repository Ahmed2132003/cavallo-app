## CT1 - Countries list API + country validation (Arab world) - STATUS: PARTIAL (2026-12-02)
SUMMARY: Code for all 8 planned files is written (registry, public cached endpoint, strict ISO2 serializer validation, data migration 0012, search filter, tests). Nothing was run: no check, pytest or migrate, so every test result is NOT RUN. Strict validation will break existing tests that still send "Egypt" (see CARRY-OVER), so the suite is not expected to be green until those are fixed.
FILES: NEW core/countries.py; NEW businesses/migrations/0012_ct1_country_iso2.py; EDIT core/views.py, config/urls.py, businesses/serializers.py, search/services.py, businesses/tests/test_api.py, search/tests/tests/test_services.py
INTERFACES:
- core.countries: Country(iso2, name_en, name_ar, dial_code); ARAB_COUNTRIES (22, English A-Z); COUNTRIES_BY_ISO2; normalize_iso2(value) -> Optional[str] (strict, trims, case-insensitive); resolve_country_value(value) -> Optional[str] (migration only, also matches EN/AR names); countries_as_dicts() -> list[dict].
- core.views.countries_list: plain Django view, @require_GET, route name "countries-list" at /api/v1/countries/. Returns a top-level JSON list. Cache key "countries:list:v1", TTL 3600.
- businesses.serializers: _validate_country_code(value); BusinessProfileSerializer.validate_country and CustomerProfileSerializer.validate_country. Error text: "Invalid country code. Please provide a valid ISO2 country code."
- search.services._country_code_or_none(raw). An invalid country filter now yields qs.none() in build_business_queryset, build_product_queryset and build_content_queryset.
- businesses.migrations.0012_ct1_country_iso2.map_legacy_countries(apps, schema_editor); depends on 0011_be10_is_featured_effective; reverse is a no-op.
DECISIONS:
- The endpoint is a plain Django view (JsonResponse + require_GET), like health_check. This gives a bare list (the spec's "22 items"), 405 on other methods and no DRF auth. TTL 3600 is borrowed from the Categories row because Section 16 has no row for static data. If the cache backend raises, the endpoint serves uncached.
- The migration updates per distinct column value (one UPDATE each) instead of iterating rows. It includes soft-deleted rows. Blank or empty values are skipped and not reported. Rows already holding an ISO2 code are upper-cased.
- Arabic matching ignores diacritics and tatweel ("عمان" matches "عُمان") and collapses inner whitespace. No other aliases (such as "UAE") are accepted.
- Product and content search filters were also made ISO2-strict, so country filtering behaves the same across search types.
- In test_services.py, the make_business default country changed from "Egypt" to "EG".
- In test_api.py, the existing create-profile test now posts "EG".
DEVIATIONS:
- The context file gives no import block for search/services.py, so the import in the helper is local. It also lacks the end of test_api.py, so the new test classes are inserted near the top of the file.
- Migration tests call map_legacy_countries directly. They do not replay the migration graph.
- The brief did not specify the response type, so the endpoint is not DRF.
- The context file lines for search/services.py carry trailing spaces (4 on the exclude_locked_businesses line, 8 on the country filter line). The BEFORE block for the country filter reproduces the 8 spaces. Context files are shown LF-normalised but are CRLF on disk for most files, so the applier must normalise line endings when matching.
- The migration number 0012 was confirmed only against the businesses/migrations tree shown. The migration graph of other apps was not visible.
TESTS: NOT RUN (QUICK and FULL both). Expected to fail until the carry-over is done: businesses/tests/test_serializers.py, which uses country "Egypt" in _base_payload.
CARRY-OVER:
- businesses/tests/test_serializers.py: change "country": "Egypt" to "EG" in _base_payload. This would have been a 9th file, over the 8-file budget.
- Legacy "Egypt" or "مصر" fixtures in unseen code: the rest of businesses/tests/test_api.py (lines 90-579), search tests from line 70 on (any SearchFilters(country="Egypt")), and other apps' API tests. The grep in QUICK lists them; change those posting through the API or filtering search to "EG". Direct ORM creates need no change.
- Confirm that no existing test enumerates public routes (core/tests sweep tests) and flags the new /api/v1/countries/ route.
- Confirm the test cache backend is not a dummy cache; test_countries_endpoint_is_cached needs a real one.
RISKS:
- Mobile or web clients that still send country names on POST/PATCH will get 400 once this is deployed. Deploy 0012 first, then the strict validation.
- Unmatched legacy rows are kept as-is and will fail validation on their next PATCH of country. Fix them from the migration output.
- Product and content search with a legacy free-text country now returns nothing; only ISO2 values match.
- The shell check Client().get('/api/v1/countries/') may return 400 if ALLOWED_HOSTS rejects 'testserver'. If so, use curl against port 8090.
