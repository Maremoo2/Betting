# Pre-Watch history source review

This release adds a read-only Collector-to-DNT review for Norwegian races. It binds the active field to the original Collector ZIP and verifies the five newest actual starts visible in each DNT profile against official historical result rows. It records observed timestamps and SHA-256 digests for subsequent independent readback.

Keep the authenticated Collector fallback unmodified. On an authorized host, retain the original DNT profile and race-result bodies with JSON receipts recording the requested and final URL, HTTP status, observation time with offset, byte count and SHA-256. Use <UELN>.html and <UELN>.json for a profile. Save a result body and receipt in results/ under the SHA-256 of its exact URL without the fragment, using the same extensions. A capture denied by the provider remains unavailable.

Run the offline verifier while the Collector snapshot is still fresh and the race is before its existing T-4 cutoff.

```sh
python -m hbi.prewatch_history_evidence BRIDGE RACE_ID SOURCES report.json
```

Retain the originals with the output in approved private storage. The digest manifest is suitable for provenance readback. Full-field historical review proves only the history visible in the captured profiles. Unresolved foreign rows, ambiguous same-day history, unsupported result types and fewer than five confirmed starts require further independent evidence. The review does not emit an approved registry or scratching receipt, qualify model inputs or authorize PIT or betting.

## Untimed Forus result

The untimed label alone does not verify participation. An ordinary
autostart at Forus on 17 November 2026, race 2, has a separately captured
Rikstoto complete-result original. Put its exact body and full capture
receipt at `forus-2026-11-17-r2-rikstoto.body` and
`forus-2026-11-17-r2-rikstoto.receipt.json` under SOURCES. The receipt uses
the same fields as other official captures, including `final_url` and
`bytes`. The verifier pins the exact original and observation, checks the
race, UELN, program number, placing, distance and raw missing-time marker,
and retains both source receipts. An accepted row has no normalized
kilometre time or DNT placing. Outside that evidenced scope an untimed row
remains review-required and cannot be replaced with an older start.

## Swedish register review

Use `--swedish-evidence INDEX.json` to request register review on a Swedish race
from the verified Collector bridge. The index contains the exact `atg_url` and
a `profiles` object keyed by active program number with Breedly profile slugs.
Supply original HTTP bodies as `SHA256(url).body` and matching
`SHA256(url).json` receipts in SOURCES. Receipts record the requested and
final URLs, HTTP status, byte count, SHA-256 and UTC observation time.
Use the credential-free original responses and retain only captures permitted
by the providers.

The verifier reconciles the complete start list and scratches against Collector,
then checks each active horse's ATG ID, Svensk Travsport profile link, register
number, year, sex and parentage. A successful register review identifies the
runners in the report. Swedish history still requires separate qualified original
results in chronological order before Phase A can proceed.

Supply the original ATG extended card for the same target race and each historical original using the same URL-hashed body and receipt convention. The extended card supplies the newest-to-oldest five records. The verifier reconciles each one with the exact Collector program row and ATG result, including permanent identity, race, date, start method, distance and result. Non-wagering junior entries use an exact ATG race card and the result in the bound extended record. Monté, qualifying events, non-starts and unidentified or missing originals prevent full-field acceptance. A protected operational consumer must still enforce the existing late rechecks and finalizer.

## Collector read-only operator input

The Collector workflow consumes the environment secret PREWATCH_APPROVED_TEST_OPERATION in prewatch-isolated-test. Provision it just before the authorized dispatch and only after verifying the source and Phase A package for that run. Use UTF-8 JSON compressed as zlib and encoded as single-line standard Base64. The JSON has exactly these keys.

| Key | Required value |
| --- | --- |
| operator_run_number | Exact GitHub run number for the authorized workflow invocation, as a string |
| collector_run_id | Numeric run ID of the approved automatic Collector source, as a string |
| mode | isolated_write_check |
| race_id | Physical Ledger race ID from the selected packet metadata |
| packet_sha256, envelope_sha256 | Digests computed by the existing Phase A canonical digest function |
| packet, envelope | Exact current source packet and validated assessment envelope |

Set the environment secret through the authenticated owner path using standard input. Keep raw inputs and the encoded value out of command arguments, transcripts, artifacts and published output. Dispatch the protected workflow on main with the exact matching Collector run ID and the dedicated check mode. Confirm scope and run-number binding during dispatch. If another dispatch intervenes, abandon the prepared approval. Consume only the authorized invocation and retire the secret afterward. Keep the TEST identity as Viewer throughout a read-only check.
