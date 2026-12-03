# WP7.1D original reobservation (research only)

Reproduced from main run 47092382090 (failure artifact 15712750400).
Two authenticated Collector runs: 47080692407 and 47090476826, bridge artifacts
15706516716 (SHA-256 b33cfd2202ff58973d1d8456f302579743098877dcb40030e34b767087142601)
and 15710783449 (SHA-256 e2b396dded778473b792757fad39c237a298f526561acb8e0583e7631b6974e2).
Both embedded release ZIP hashes match their sidecars. No raw bytes published.

The first archive and second have 27 physical NO/SE races each. 26 per-race raw
starts arrays match; one (S2 race 8) has a changed scratch. The existing durable
payload stores only a meeting-wide starts SHA, not a per-race original hash.
17 races (FO and S1) have exact unchanged meeting-wide starts bytes. The other
10 are conservatively blocked: nine changed meeting hash and one scratch.

The importer now classifies prior immutable observations rather than treating a
different archive SHA as a different field. Only a byte-identical starts SHA,
unchanged canonical race/runner field, equal original field projection and
ordered pre-T4 clocks permit SOURCE_READY_SNAPSHOT. All new source versions
remain append-only. Retrying a blocked payload must not promote it. Prior
versions and canonical rows are not changed; actual clock and scratch revisions
require the existing independent evidence gates. No registry, model or PIT
admission or BET authority is changed. No new workflow is dispatched.

Local isolated helper replay: 17 reobservations, nine hash-review, one scratch
review. Eight synthetic negative helper tests also passed. This is not a full
production SQLite replay. Repository tests exercise the existing actual importer,
including exact blocked retries, negative cases and canonical readback. Full CI
required before owner review.

Rollback: revert the candidate commit; no database migrations or production writes.
