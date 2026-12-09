# Bjerke race 6 retrospective source review

The Collector field for 8 December 2026 contains 11 active UELNs. The [evidence ledger](prewatch-bjerke-2026-12-08-r6.json) records five prior actual starts per horse, newest first. Each entry binds the Collector row digest, the DNT profile row digest and the public result source observed on 9 December.

- **48 DNT results.** Each race panel contains one result row with the expected DNT horse name and UELN. Historical program number, distance, placing or result status, and kilometre time agree with the profile. Disqualifications and Rikelig's unfinished race count as starts.
- **Seven Swedish results.** ATG's public result feed confirms four Årjäng rows and one each from Färjestad, Romme and Bergsåker. Date, track, race, Norwegian horse name, program number, placing and kilometre time agree with the DNT profile. The ATG horse ID identifies the horse within ATG. The UELN comes from DNT.
- **Chronology.** The 11 complete profile tables were checked against each horse's oldest candidate through 7 December. All 55 actual starts match the five newest in their respective profiles. Voje Ina's Momarken entry on 30 April was marked STR in the profile and Strøket on the result page, so it is excluded. The review applies to the observed DNT history, including its seven Swedish rows.

The ledger retains observation times and SHA-256 digests. Source responses were retained locally. The isolated GitHub job checks the committed ledger against the pinned Collector archive. The earlier live DNT run received HTTP 403. The ledger replay makes no DNT requests from the runner and grants no PIT, betting or model authority.

## Collector freshness

The ordinary runs [8 December](https://github.com/Maremoo2/Betting/actions/runs/48088755854) and [9 December](https://github.com/Maremoo2/Betting/actions/runs/48257627097) downloaded the Collector fallback and stopped in scope selection with 'COLLECTOR_ARCHIVE_STALE_OR_WRONG_DAY'. At that point in the classifier the requested Oslo date and run ID have matched and the snapshot observation is older than 30 minutes. The [successful run](https://github.com/Maremoo2/Betting/actions/runs/48101196904) used a snapshot observed at 16:55:11 Oslo time and ran on it about nine minutes later. The scope check and scheduled import still enforce the 30-minute limit independently.
