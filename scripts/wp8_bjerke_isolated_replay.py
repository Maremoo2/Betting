"""One-ticket WP8 isolated replay of a pinned state, official GETs only."""
from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import zipfile
from pathlib import Path

from p0_settlement_exact_state_replay import (
    MUTABLE_TICKET,
    ExactSourceClient,
    FilteredStore,
    fingerprints,
    need,
    sha_file,
    sources,
)

from hbi.nightly import settle_open_shadow_tickets
from hbi.settlement_source_review import (
    assess_winner_settlement,
    no_auto_g1_candidate,
    no_auto_g1_context,
    physical_gate,
)

ZIP_SHA = "d45caa034d919b9c3e34a2b0e1b50fe15533fd55c8b812dbf25ec511d1149959"
DB_SHA = "e1259c358e35246e321e8df97996f4e2bf406daa2ed94e7032a13cc879dc71ca"
TICKET = "0a3d1cdf-b1bc-43c3-aee1-b520a231067a"
RACE = "RIKSTOTO:BJ_NR_2026-11-03:8"


def replay(archive, root):
    need(sha_file(archive) == ZIP_SHA, "WP8_ORIGINAL_ZIP_HASH_MISMATCH")
    db = root / "isolated.sqlite"
    with zipfile.ZipFile(archive) as z:
        matches = [m for m in z.infolist() if m.filename == "data/hbi.sqlite"]
        need(len(matches) == 1 and matches[0].file_size == 876736512, "WP8_DB_MEMBER_INVALID")
        with z.open(matches[0]) as src, db.open("xb") as dest:
            shutil.copyfileobj(src, dest)
    need(sha_file(db) == DB_SHA, "WP8_ORIGINAL_DB_HASH_MISMATCH")
    store = FilteredStore(db)
    store.allowed = {TICKET}
    before = {r["ticket_id"]: r for r in store.fetch_table("shadow_tickets")}
    ticket = before[TICKET]
    need(ticket["race_id"] == RACE and ticket["status"] == "SHADOW_BET"
         and ticket["selections_json"] == '["2"]' and ticket["stake_nok"] == 25,
         "WP8_TICKET_MISMATCH")
    race, = [r for r in store.fetch_table("races") if r["race_id"] == RACE]
    decision, = [r for r in store.fetch_table("shadow_decision_runs") if r["race_id"] == RACE]
    outcome, = [r for r in store.fetch_table("outcomes") if r["race_id"] == RACE]
    listed = {r["selection_id"]: r["horse_name"] for r in store.fetch_table("runners")
              if r["race_id"] == RACE}
    frozen = set(json.loads(decision["combined_probabilities_json"]))
    need(outcome["winner_selection_id"] == "4", "WP8_CACHED_WINNER_MISMATCH")
    client = ExactSourceClient()
    bodies, receipts = sources(client, ticket["provider_raceday_key"], race["race_no"], roster=True)
    gate = physical_gate(ticket=ticket, race=race, listed=listed, frozen=frozen,
                         bodies=bodies, cached=outcome["winner_selection_id"])
    chosen = [r for r in (bodies.get("complete") or {}).get("results", [])
              if str(r.get("startNumber")) == "2"]
    scoped = (not gate and no_auto_g1_context(ticket, race) and len(chosen) == 1
              and no_auto_g1_candidate(chosen[0]))
    review = assess_winner_settlement(
        ticket={**ticket, "race_number": race["race_no"]}, complete=bodies.get("complete"),
        raceday=bodies.get("day"), cached_winner=outcome["winner_selection_id"],
        source_attested=not gate, reviewed_no_auto_g1=scoped,
    )
    result = {"schema": "WP8_BJERKE_ISOLATED_REPLAY_V1", "ticket_id": TICKET,
              "state_artifact_id": 15730567205, "original_zip_sha256": ZIP_SHA,
              "original_database_sha256": DB_SHA, "receipts": receipts,
              "physical_gate": gate, "review": review, "production_written": False,
              "bet_authority": False, "isolated_changed_tickets": 0,
              "status": "BLOCKED_ORIGINAL_SOURCE"}
    if not scoped or not review["structurally_settlement_ready"]:
        need(sha_file(db) == DB_SHA, "BLOCKED_DB_CHANGED")
        return result
    immutable = fingerprints(store)
    client.frozen = True
    settle_open_shadow_tickets(store, client=client)
    need(before == {r["ticket_id"]: r for r in store.fetch_table("shadow_tickets")},
         "DEFAULT_CONTRACT_CHANGED")
    settle_open_shadow_tickets(store, client=client, allow_verified_no_auto_g1=True)
    after = {r["ticket_id"]: r for r in store.fetch_table("shadow_tickets")}
    need(set(after) == set(before) and {k for k in before if before[k] != after[k]} == {TICKET},
         "UNEXPECTED_TICKET_CHANGE")
    settled = after[TICKET]
    need(settled["status"] == "SETTLED" and settled["gross_return_nok"] == 0
         and settled["net_pnl_nok"] == -25 and settled["closing_price"] is None
         and settled["clv"] is None
         and all(ticket[k] == settled[k] for k in ticket if k not in MUTABLE_TICKET),
         "WP8_SETTLEMENT_OR_FROZEN_FIELDS_CHANGED")
    settle_open_shadow_tickets(store, client=client, allow_verified_no_auto_g1=True)
    need(after == {r["ticket_id"]: r for r in store.fetch_table("shadow_tickets")},
         "WP8_NOT_IDEMPOTENT")
    need(fingerprints(store) == immutable and sha_file(archive) == ZIP_SHA,
         "WP8_NON_SETTLEMENT_OR_ORIGINAL_CHANGED")
    return dict(result, status="ISOLATED_REPLAY_PASS", isolated_changed_tickets=1,
                idempotent=True, unchanged_logical_tables=len(immutable),
                gross_return_nok=0, net_pnl_nok=-25, closing_price=None, clv=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="wp8-bjerke-") as temp:
        result = replay(args.archive, Path(temp))
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({k: result[k] for k in ("status", "isolated_changed_tickets", "bet_authority")}))
    if result["status"] != "ISOLATED_REPLAY_PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
