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
