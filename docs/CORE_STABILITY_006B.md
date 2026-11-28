# CORE-STABILITY-006B — minimal local writer prototype

The local writer is included alongside the 006A contract in PR #227. Google Sheets headers and formula anchors were read from the existing Prospective Ledger on 2026-11-27 without writes. The existing Sheets mirror clears target sheets and is outside this path.

Interface: prepare_test(packet, envelope, expected_sha, rechecks, reference_time, positions) invokes existing offline 006A validator and maps its output. write_test(MemoryLedger, packet, envelope, validated, expected_sha, positions) returns terminal test-only status. Explicit post/distance per listed horse required; not inferred. Input validated is a test fixture or 006A result, not a live attestation. Identifiers use TEST prefixes. write_live always refuses. No production authority, sports certification or betting authority.

Rows: RaceAssessments, RaceFieldSnapshots (including scratched), RunLog, PreWatchSelectionAudit, PreWatchWriteAudit. Never write formula columns. Local readback compares raw planned rows exactly. It does not evaluate real Sheets formula QA, plan live cell ranges, reserve atomic blank ranges, or attest durable audit/RunLog success. Test audit rows remain pending; no real freeze. Partial writes block, with no automatic repair. Full timeout may confirm only through actual local readback; a missing readback blocks. No blind retry. Not concurrency-safe for multiple writers; single local adapter only.

The original-based Solvalla 5 offline integration validated a DRAFT for eight active runners, wrote and read back 13 in-memory rows, and correctly handled a repeat without another write. The consolidated candidate runs the existing Phase A, writer and pack tests. The live entry point still refuses a write.

Before an operational write, require trusted live finalizer evidence, a bounded Sheets batch with formula QA and exact readback, and explicit owner approval for that single operation. A source-ready packet and a valid DRAFT do not establish a freeze or Ledger confirmation.
