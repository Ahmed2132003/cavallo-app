## CV00B - Install the 3-tool system in cavallo-app (manual) - STATUS: VERIFIED (2026-12-02)
- note (2026-12-02): tools installed unchanged from mantegle; selftests OK
- note (2026-12-02): deviation: part-id regex in collect.py/progress.py widened from P\d{2}[A-Z]? to [A-Z]{1,3}\d{1,2}[A-Z]? so CT1/IM1/CN1/SD1 ids are read; selftests OK
