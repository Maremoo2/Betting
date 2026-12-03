# P0 PR240 completion (SHADOW ONLY)

This change is a review candidate, not production authorization.

* Pre-Watch classifies every observed queue entry and retains explicit coverage uncertainty.
  Empty/expired days are successful terminal-only runs only if calendar completeness is certified.
  The existing importer and model preflight remain the decision authorities. The additional
  report is audit-only and does not confer PIT or BET authority. Existing 30-minute freshness
  and T-4 bounds remain unchanged; the selected scope is rechecked immediately before import.
* The existing `--atg-original-dir` collector option is wired to a dormant, private-main-only
  workflow branch. Owner approval must be recorded separately in
  `HQ_ATG_ORIGINAL_RETENTION_APPROVAL`, and an existing persistent ACL-managed
  `HQ_PRIVATE_ARCHIVE_ROOT` must be provisioned on the existing private self-hosted runner.
  The root must exist, resolve without symlinks, be outside the workspace and temporary directory,
  and deny group/other access. No new service, public raw archive or credential is introduced.
  The current public repository cannot activate this path.
* The existing byte-addressed ATG writer is reused; receipt and original bytes are independently
  rehashed. The existing sensitive-source guard is applied. Empty capture is explicit, never
  a successful retention observation. Only aggregate readback metadata is logged.
* A private research repository exists, but no owner-approved retention mount, runtime execution,
  private-repository write, actual persistent backup, independent external restore, or prospective
  PIT is established by this change. Do not store unclassified sensitive data.
* Local regression uses authentic Collector bridge bytes for scope readback and synthetic
  fixtures for negative archive/readback cases. A synthetic restore is not an operational restore.
  Full Linux CI and owner review are required on the exact candidate commit.

Rollback: revert this candidate commit before merge; retention remains disabled with no approval.
Champion, model/market rules, cutoffs, scheduling and BET authority are unchanged.
