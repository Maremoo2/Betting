# P0 settlement: scoped Norwegian g1 a pilot (NO BET)

The actual exact-state baseline run 46906015318 / artifact 15617708133
(SHA256 6bc7b34676661ca2c2fad988d788d9e95350a75e7210b302ad6d1cdc7e3a19c5)
fetched 12/12 official original source bodies for the three open paper
tickets. Bjerke R8 2026-11-03 #2 returned place=0, kmTime="g1 a", odds=18,
selected starter not scratched; official winner #4, complete positive dividend,
frozen field and explicit scratches #5/#8 matched. All four original bytes
verified in runner; complete SHA f58c4e08f1f124fdb1f4021e2c38f9b45de6be59048e9de0d799095970af4dd4,
day SHA a8fe9ae8ff973d65280f03a624031a6a92ea211509d09bcc837565fd7a4d738c,
starts SHA cc0eb5afcfeb67ed50b69ead0687828031211c3662c4fc969a2389e05f458e5f,
scratched SHA fcecba89fe4d5c9242978b0cffda93665425a9501d341ff8fb2167b06b010048.
Unchanged nightly rejected RESULT_CODE_UNSUPPORTED.

Independent official DNT indexed result for the exact Bjerke race explicitly
labels Cool Hand Energy #2 G1 / g1 a as disqualification for gallop at finish
as first finisher. Official page:
https://old.travsport.no/Bjerke-Travbane/Sport/Resultater-Travbanen/?date=20261103
Same exact DNT literal/category is found in official results:
https://old.travsport.no/Sport/Resultater/Sorlandets-travpark/?date=20200717
https://old.travsport.no/Sport/Resultater/Sorlandets-travpark/?date=20221202
This is indexed official textual corroboration, NOT a byte-preserved DNT page
or an independent API codebook. No broader g-family inference, no numerical
zero-place semantics, no change for Skive, Eskilstuna, unknown codes or scratches.

The proposed explicit opt-in allow_verified_no_auto_g1 (default False) requires
the exact literal, Norwegian auto trot, exact physical ID, unique selected row,
strict positive participation odds, complete original results and winner payout.
It re-fetches four exact official bodies through existing client, verifies hashes,
compares result versions, original field and explicit scratch list to the
frozen decision and cached official winner. No caller-supplied proof or race-ID
exception. Source hashes recorded in result JSON for the pilot. The ordinary
nightly job does not set the opt-in, even if the draft were merged. Positive
write is authorized only inside the pinned disposable-state replay. Activation
against canonical state requires separate owner approval and independent
review of the code mapping and actual evidence. Never infer closing odds
from the participation odds, or modify frozen inputs, strategy or audit gates.

The exact-state script executes the unchanged default first, then opt-in on the
same authentic fetched data, then a repeat for idempotence. All other logical
tables and the original artifact must remain unchanged. Outcome warnings
remain separate, no fictitious winners for canceled/virtual/incomplete races.
