# CORE-STABILITY-006C / HQ-07: manual TEST runtime preflight

Draft, NO BET. Builds on #235. No automatic workflow or production mirror, no
positive write mode, no production freeze. #237's current LIVE PIT verifier
unconditionally retains IDENTITY_CROSS_PROVIDER_NOT_ATTESTED. The PIT source
contracts must be resolved before a positive before-T4 writer can be reviewed.
Phase A source-ready is not PIT-certified. The new preflight deliberately uses
a read-only token and an adapter that rejects every batch mutation.

## Owner setup (not provisioned by this PR)

Repository Maremoo2/Betting, Actions Environment **prewatch-isolated-test**.
Restrict deployments to protected main; require an authorized reviewer and
disable self-approval where supported. Do not release environment credentials
to PR runs, forks or unreviewed workflow files. Review the complete diff before
merge. Public repository: no raw source/ledger artifacts, no provider response
bodies or credentials in logs.

New environment variables: PREWATCH_TEST_WIF_PROVIDER (full resource name),
PREWATCH_TEST_WRITER_SA (dedicated service account email; do not grant it access
to production). New environment secret PREWATCH_TEST_SPREADSHEET_ID must be
the already pinned isolated TEST Ledger ID (hash checked before any Sheets
call). Enable Sheets API, IAM Credentials API and STS in the approved Google
Cloud project. Configure GitHub OIDC provider mapping for repository_id,
ref, workflow_ref and environment; restrict to repo ID 1391118654, main,
the exact workflow ref Maremoo2/Betting/.github/workflows/prewatch-test-runtime.yml@refs/heads/main
and subject repo:Maremoo2/Betting:environment:prewatch-isolated-test. Grant
roles/iam.workloadIdentityUser on the dedicated service account only to that
restricted principal. No project-wide Editor role or permanent key.
Share only the existing TEST workbook with the dedicated account; Viewer
is enough for this preflight. Editor is a separate future approval for a
positive TEST writer. Existing production reader remains Viewer.

Source modes additionally need PREWATCH_TEST_COLLECTOR_TOKEN (environment
secret; authenticated access to exact Collector Actions artifacts, reviewed
source modules and private draft release metadata). Use minimum supported
permissions; if draft visibility requires broader privileges, stop and review
the existing Collector-side read route instead of broadening access silently.
The reader mode also needs PREWATCH_TEST_READER_WIF_PROVIDER and
PREWATCH_TEST_READER_SA (separate existing/approved Viewer identity), and
PREWATCH_LEDGER_SPREADSHEET_ID (read-only Ledger reference, not the TEST ID).
Grant a narrow separate federation binding only if authorized; never change
the Viewer to Editor. Do not configure HBI_SPREADSHEET_ID or
HBI_GOOGLE_CREDENTIALS_JSON as a shortcut; those belong to a different mirror.

## Owner acceptance sequence after merge and environment setup

Manually dispatch PRE-WATCH isolated TEST runtime preflight on main with
approval TEST_PREFLIGHT_ONLY. First auth_only: fixed-ID check, real Sheets
schema/empty-window/formula read in FORMULA and UNFORMATTED_VALUE views,
second read with identical hashes, zero writes. This is real transport read
with a short-lived token, not proof of Editor ACL. Next negative_replay:
provide today's approved automatic Collector run ID, authenticated exact bridge
ZIP and release verification, replay-only packet, existing writer rejects
REPLAY_PACKET; compare before/after hashes, zero writes. Next source_preflight
with fresh source: use existing Collector release/roster/Viewer reader to
obtain actual rechecks within 30 seconds, enforce original deadline and T4.
No eligible race and missing/changed/expired sources fail closed. Even a valid
source preflight is not positive PIT or a Phase A freeze. No sports DRAFT is
manufactured. No positive writer until the existing LIVE identity/scratch and
PIT chronology contracts can be met, trusted DRAFT return path and fresh
pre-T4 attestation are demonstrable, and separately approved TEST-only writer
scope/Editor ACL are present.

Revoke by removing the environment access, WIF binding on the dedicated
account, and TEST workbook sharing; revoke dedicated Collector token. Do not
alter production reader. Closing draft PR is sufficient before merge. No
migration, no scheduler, no secret values in code. This PR does not close HQ-07.

## Separate positive isolated TEST entry

The manual library entry is `submit_approved_isolated_test` in
`phase_a_ledger_writer.py`. The operator supplies the exact physical race ID,
packet SHA-256 and frozen Phase A envelope SHA-256 from the one-batch approval,
plus the `ONE_ATOMIC_PHASE_A_TEST_ONLY` acknowledgement, pre-opened TEST workbook,
official source bytes and existing independent live recheck reader. The
acknowledgement records operator intent. The execution owner must supply the
actual authorization in a protected, exclusive invocation with a dedicated
TEST identity that can edit only the existing hash-locked TEST workbook.
The accepted Collector preflight keeps its read-only credential and workflow.

The existing writer enforces real-clock freshness, T−4, full roster, Champion
evidence, finalizer, a maximum of 13 rows, exact schema and formula QA. Stable
row keys bind the packet and frozen envelope. Re-entry after a confirmed write
uses the stored evaluation time to reconstruct exact readback. A new evaluation
does not change those keys. A different payload or occupied grid fails closed.
An ambiguous write response triggers one exact readback, with no second batch.
Protect the approval data and source bytes from public logs.

The callable is ready for local review. Positive external invocation still
requires verification of the protected operator context, authorized TEST Editor
access, exact live inputs and all existing source and authority contracts. A TEST
result carries no operational freeze or PIT authority.
