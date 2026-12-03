# WP8 owner-authorized isolated acceptance

The owner approved append-only original binding recovery and one fresh isolated Bjerke R8 paper settlement replay. No merge, production writes, live betting, strategy change, private activation or Ledger writing.

Optional import_source/persist_source legacy_archives + legacy_receipt_root require original ZIP and checksum and exact race scope. Re-run prepare_source's original verification; match exact canonical stored V1 payload bytes, ID, clock, URI and provider/race keys. Derive a separate immutable receipt, use only in-memory verified overlay, never trust stored JSON receipts as authority. No default runtime activation. No historical PIT promotion. The existing classifier remains unchanged. Real scratch changes stay blocked.

Local helper verified against exact state 15730567205 and reconstructed prepared records from authenticated bridges 15706516716 and 15731805454: 27 unique receipts, idempotent re-read, archive/receipt tampering rejected, 9 -> 18 of 19, one scratch blocked, input DB SHA unchanged. This is helper + classifier replay, not full scheduled runtime. CI tests integration, including exact readback and no canonical mutations.

The PR-only workflow is restricted to this exact same-repository branch, runs with contents/actions read, downloads pinned original state, reuses existing settlement engine and exact-source client for only Bjerke R8, no raw uploads or DB upload. Only derived receipt; unavailable originals are a failed acceptance. Remove the one-off acceptance workflow before any operational adoption. Production remains unchanged. Rollback: revert code before activation; retain evidence.
