# CORE-STABILITY-006B — minimal local writer prototype

Parent candidate 640b0945d26d09fc948a069485510a902ebc4ee3. No production adapter or new infrastructure. Google Sheets headers and formula anchors were read from the existing Prospective Ledger on 2026-11-27; no writes. Existing sheets_mirror clears target sheets and is deliberately not reused.

Interface: prepare_test(packet, envelope, expected_sha, rechecks, reference_time, positions) invokes existing offline 006A validator and maps its output. write_test(MemoryLedger, packet, envelope, validated, expected_sha, positions) returns terminal test-only status. Explicit post/distance per listed horse required; not inferred. Input validated is a test fixture or 006A result, not a live attestation. Identifiers use TEST prefixes. write_live always refuses. No production authority, sports certification or betting authority.

Rows: RaceAssessments, RaceFieldSnapshots (including scratched), RunLog, PreWatchSelectionAudit, PreWatchWriteAudit. Never write formula columns. Local readback compares raw planned rows exactly. It does not evaluate real Sheets formula QA, plan live cell ranges, reserve atomic blank ranges, or attest durable audit/RunLog success. Test audit rows remain pending; no real freeze. Partial writes block, with no automatic repair. Full timeout may confirm only through actual local readback; a missing readback blocks. No blind retry. Not concurrency-safe for multiple writers; single local adapter only.

Actual local synthetic unit tests: 19 passed (Python 3.13.5 / pytest 9.0.2). Exact tested blobs 893108cded1842cc6d20fedc9297e5512efd3c87 / fca4348bd6009317a5d09be092c0bcfe889954de. Existing repository regression and actual 006A integration were not run: local environment cannot resolve github.com. No runner usage authorized. No claim of full CI or live readiness.

Next: run existing 006A/006B integration/regressions on the exact candidate in the existing development environment; implement trusted live finalizer/recheck and actual bounded Sheets batch/readback before any operational write. Keep CI requirements, main, PRs #227/#229, Collector and scheduled automation unchanged.
