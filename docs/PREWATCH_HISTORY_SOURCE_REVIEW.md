# Pre-Watch history source review

This release adds a read-only Collector-to-DNT review for Norwegian races. It binds the active field to the original Collector ZIP and verifies the five newest actual starts visible in each DNT profile against official historical result rows. It records observed timestamps and SHA-256 digests for subsequent independent readback.

Keep the authenticated Collector fallback unmodified. On an authorized host, retain the original DNT profile and race-result bodies with JSON receipts recording the requested and final URL, HTTP status, observation time with offset, byte count and SHA-256. Use <UELN>.html and <UELN>.json for a profile. Save a result body and receipt in results/ under the SHA-256 of its exact URL without the fragment, using the same extensions. A capture denied by the provider remains unavailable.

Run the offline verifier while the Collector snapshot is still fresh and the race is before its existing T-4 cutoff.

```sh
python -m hbi.prewatch_history_evidence BRIDGE RACE_ID SOURCES report.json
```

Retain the originals with the output in approved private storage. The digest manifest is suitable for provenance readback. Full-field historical review proves only the history visible in the captured profiles. Unresolved foreign rows, ambiguous same-day history, unsupported result types and fewer than five confirmed starts require further independent evidence. The review does not emit an approved registry or scratching receipt, qualify model inputs or authorize PIT or betting.
