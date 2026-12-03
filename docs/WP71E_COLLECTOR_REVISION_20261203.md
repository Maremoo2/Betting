# WP7.1E revision completion

Existing PR #241 same-clock conflict failed on the provider_payloads UNIQUE
constraint in CI 47099555994. Classify conflicting same-clock observations before
INSERT; abort the whole transaction with explicit race and candidate payload hash.
The external immutable archive is retained by its existing source owner. No fake
clock, replacement row or database schema change. Exact legacy projection replay
does not rewrite the old row.

A versioned deterministic digest of the full parsed race array is derived only
from verified original starts bytes in prepare_source. The parent response hash
and JSON pointer remain bound. The digest is not an independent HTTP original.
Compare all prior observations, not just the latest. Unchanged current canonical
field plus matching race array across parent hashes is sufficient only for source
classification. Legacy records without per-race proof remain conservative when
the whole-response hash differs; no automatic backfill or authority upgrade.
Real scratch and clock revisions remain blocked under existing gates.

Original archives 15706516716 and 15710783449 are the replay inputs; the production
state is not changed. A clean two-archive replay and legacy-state replay are
distinct acceptance cases. Full CI and owner review required. No merge, model
change, private activation, PIT certification or BET authority.
