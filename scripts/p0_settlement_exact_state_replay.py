"""Exact-state P0 settlement acceptance, isolated paper-only replay.

No database upload, production write, payout rule change, account or betting API.
GET only through the existing client. Raw result bodies are checked in memory;
only bounded derived receipts and test outcomes leave the temporary runner.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from hbi.nightly import settle_open_shadow_tickets
from hbi.providers.rikstoto import OriginalBytesFetchResult, RikstotoClient
from hbi.settlement_source_review import assess_winner_settlement
from hbi.storage import SQLiteStore
from hbi.v1_audit import run_v1_audit

ZIP_SHA = "6a15d03e285374a010899d2d3b828d63040a528dd7deb69a5e5ea457ea14f5f1"
DB_SHA = "44193f84c716e502bb97192fe02a9f5b84f58d41d055001a823525d35fe1875f"
DB_SIZE = 876396544
KEY = re.compile(r"[A-Z0-9]+_NR_2026-\d{2}-\d{2}\Z")
MUTABLE_TICKET = {
    "status", "settlement_source_uri", "settled_at_utc", "gross_return_nok",
    "net_pnl_nok", "closing_price", "clv", "result_json",
}


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def restore(archive, target):
    need(sha_file(archive) == ZIP_SHA, "ORIGINAL_ZIP_HASH_MISMATCH")
    with zipfile.ZipFile(archive) as z:
        matches = [m for m in z.infolist() if m.filename == "data/hbi.sqlite"]
        need(len(matches) == 1 and matches[0].file_size == DB_SIZE, "ORIGINAL_DB_MEMBER_INVALID")
        with z.open(matches[0]) as source, target.open("xb") as out:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                out.write(chunk)
    need(sha_file(target) == DB_SHA, "ORIGINAL_DB_HASH_MISMATCH")


def number_set(rows):
    if not isinstance(rows, list) or not rows:
        return None
    result = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        n = row.get("startNumber")
        if type(n) is not int or n <= 0 or str(n) in result:
            return None
        result.add(str(n))
    return result


def scratch_set(body, number):
    rows = body.get(str(number))
    if not isinstance(rows, list):
        return None
    values = set()
    for row in rows:
        n = row.get("startNumber") if isinstance(row, dict) else row
        if type(n) is not int or n <= 0 or str(n) in values:
            return None
        values.add(str(n))
    return values


class ExactSourceClient(RikstotoClient):
    """Fetch actual official bytes once, then use those same objects in replay."""

    def __init__(self):
        super().__init__(timeout=12.0)
        self.captures = {}
        self.frozen = False

    def _fetch(self, path, *, retain_raw_body=False):
        if path not in self.captures:
            need(not self.frozen, "UNEXPECTED_REPLAY_NETWORK_CALL")
            self.captures[path] = super()._fetch(path, retain_raw_body=True)
        return self.captures[path]

    def receipt(self, path):
        fetched = self._fetch(path, retain_raw_body=True)
        valid = (
            isinstance(fetched, OriginalBytesFetchResult)
            and fetched.success is True and fetched.status_code == 200
            and fetched.url == self.API + path
            and fetched.response_completed_at is not None
            and fetched.response_completed_at.utcoffset() is not None
            and fetched.response_completed_at <= datetime.now(UTC)
            and hashlib.sha256(fetched.raw_body).hexdigest() == fetched.response_body_sha256
            and json.loads(fetched.raw_body) == fetched.payload
            and isinstance(fetched.payload, dict)
            and fetched.payload.get("success") is True
            and isinstance(fetched.payload.get("result"), dict)
        )
        receipt = {
            "source_uri": self.API + path,
            "http_status": fetched.status_code,
            "sha256": fetched.response_body_sha256,
            "observed_at_utc": (
                fetched.response_completed_at.isoformat()
                if fetched.response_completed_at is not None else None
            ),
            "original_bytes_verified_in_runner": valid,
            "original_body_uploaded": False,
        }
        return self.result_object(fetched) if valid else None, receipt


def sources(client, key, number, *, roster):
    need(KEY.fullmatch(key) and type(number) is int and number > 0, "RACE_REFERENCE_INVALID")
    paths = {
        "complete": f"/results/raceDays/{key}/{number}/completeresults",
        "day": f"/results/racedays/{key}/raceresults",
    }
    if roster:
        paths.update({
            "starts": f"/racedays/{key}/starts",
            "scratched": f"/racedays/{key}/scratched",
        })
    bodies, receipts = {}, {}
    for role, path in paths.items():
        bodies[role], receipts[role] = client.receipt(path)
    return bodies, receipts


def physical_gate(*, ticket, race, listed, frozen, bodies, cached):
    """Require conservative field/result binding; never infer missing scratches."""
    blockers = []
    key, no = ticket["provider_raceday_key"], race["race_no"]
    if ticket["race_id"] != f"RIKSTOTO:{key}:{no}" or key[-10:] != race["race_date"]:
        blockers.append("PHYSICAL_RACE_MISMATCH")
    if any(bodies.get(k) is None for k in ("complete", "day", "starts", "scratched")):
        return blockers + ["ORIGINAL_SOURCE_UNAVAILABLE"]
    rows = bodies["starts"].get(str(no))
    all_numbers = number_set(rows)
    if all_numbers is None or all_numbers != set(listed):
        return blockers + ["ORIGINAL_FIELD_MISMATCH"]
    if any(
        row.get("horseName") != listed[str(row["startNumber"])]
        or type(row.get("isScratched")) is not bool
        for row in rows
    ):
        return blockers + ["ORIGINAL_RUNNER_NAME_OR_SCRATCH_UNVERIFIED"]
    scratched = {str(row["startNumber"]) for row in rows if row["isScratched"]}
    explicit = scratch_set(bodies["scratched"], no)
    if explicit is None or explicit != scratched:
        blockers.append("SCRATCH_SOURCE_UNKNOWN_OR_CONFLICT")
    if all_numbers - scratched != frozen:
        blockers.append("ACTIVE_FIELD_CHANGED_FROM_FREEZE")
    selection = str(json.loads(ticket["selections_json"])[0])
    if selection in scratched or selection not in frozen:
        blockers.append("SELECTED_PARTICIPATION_NOT_VERIFIED")
    complete = bodies["complete"]
    result_rows = complete.get("results")
    numbers = number_set(result_rows)
    if numbers not in (all_numbers, all_numbers - scratched):
        blockers.append("COMPLETE_RESULT_FIELD_MISMATCH")
    if complete.get("isComplete") is not True:
        blockers.append("OFFICIAL_RESULT_NOT_COMPLETE")
    winners = [
        str(row["startNumber"]) for row in (result_rows or [])
        if isinstance(row, dict) and row.get("place") == 1 and "startNumber" in row
    ]
    if len(winners) != 1 or winners[0] != cached:
        blockers.append("OFFICIAL_WINNER_MISMATCH_OR_AMBIGUOUS")
    if len(winners) == 1:
        try:
            payout = bodies["day"]["finalOdds"]["winOdds"][str(no)]
            entry = payout[winners[0]]
            value = entry.get("odds")
            if (entry.get("payoutStatus") != "Dividends" or isinstance(value, bool)
                    or not math.isfinite(float(value)) or float(value) <= 0):
                blockers.append("WINNING_DIVIDEND_UNVERIFIED")
            price = (payout.get(selection) or {}).get("odds")
            if price is not None and (
                isinstance(price, bool) or not math.isfinite(float(price)) or float(price) <= 0
            ):
                blockers.append("SELECTED_FINAL_PRICE_INVALID")
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            blockers.append("WINNING_DIVIDEND_UNVERIFIED")
    return blockers


class FilteredStore(SQLiteStore):
    """Expose only physically verified sources to the unchanged settlement engine."""

    allowed: set[str]

    def open_shadow_tickets(self):
        return [r for r in super().open_shadow_tickets() if r["ticket_id"] in self.allowed]


def fingerprints(store):
    # Compare every non-audit/non-ticket table byte-for-logical-row, not only counts.
    results = {}
    with store.connect() as conn:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        for row in tables:
            name = row[0]
            if name in {"integrity_audits", "shadow_tickets"}:
                continue
            need(re.fullmatch(r"[a-z_0-9]+", name), "TABLE_NAME_INVALID")
            digest = hashlib.sha256()
            count = 0
            for item in conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid'):
                digest.update(json.dumps(tuple(item), separators=(",", ":")).encode())
                digest.update(b"\n")
                count += 1
            results[name] = {"rows": count, "sha256": digest.hexdigest()}
    return results


def audit_summary(report):
    return {
        "engineering_status": report["engineering_status"],
        "temporal": report["temporal_integrity"]["status"],
        "provider": report["provider_integrity"]["status"],
        "runtime_replay": report["runtime_replay_parity"]["status"],
        "settlement": report["settlement_integrity"],
    }


def run(archive, root):
    db = root / "isolated.sqlite"
    restore(archive, db)
    store = FilteredStore(db)
    store.allowed = set()
    baseline = {r["ticket_id"]: r for r in store.fetch_table("shadow_tickets")}
    immutable = fingerprints(store)
    before = run_v1_audit(store)
    failures = before["settlement_integrity"]["failures"]
    warnings = before["settlement_integrity"]["warnings"]
    open_rows = [
        row for row in baseline.values()
        if row["status"] in {"SHADOW_BET", "PENDING_SETTLEMENT"}
    ]
    need(
        len(open_rows) == len(failures) == 3 and len(warnings) == 6
        and {r["ticket_id"] for r in failures} == {r["ticket_id"] for r in open_rows},
        "PINNED_BASELINE_UNEXPECTED",
    )
    races = {r["race_id"]: r for r in store.fetch_table("races")}
    outcomes = {r["race_id"]: r["winner_selection_id"] for r in store.fetch_table("outcomes")}
    decisions = {r["race_id"]: r for r in store.fetch_table("shadow_decision_runs")}
    runners = {}
    for row in store.fetch_table("runners"):
        runners.setdefault(row["race_id"], {})[row["selection_id"]] = row["horse_name"]
    client = ExactSourceClient()
    cases = []
    expected = set()
    for ticket in open_rows:
        rid = ticket["race_id"]
        race, decision = races[rid], decisions[rid]
        frozen = set(json.loads(decision["combined_probabilities_json"]))
        bodies, receipts = sources(
            client, ticket["provider_raceday_key"], race["race_no"], roster=True,
        )
        cached = outcomes[rid]
        gate = physical_gate(
            ticket=ticket, race=race, listed=runners[rid], frozen=frozen,
            bodies=bodies, cached=cached,
        )
        review = assess_winner_settlement(
            ticket={**ticket, "race_number": race["race_no"]},
            complete=bodies.get("complete"), raceday=bodies.get("day"),
            cached_winner=cached, source_attested=not gate,
        )
        # Only physical-source-verified cases are sent to unchanged nightly.
        # An unsupported official result code is then a genuine negative test.
        if not gate:
            store.allowed.add(ticket["ticket_id"])
            if review["structurally_settlement_ready"]:
                expected.add(ticket["ticket_id"])
        selection = str(json.loads(ticket["selections_json"])[0])
        complete = bodies.get("complete") or {}
        chosen = [r for r in complete.get("results", []) if str(r.get("startNumber")) == selection]
        starts = (bodies.get("starts") or {}).get(str(race["race_no"])) or []
        cases.append({
            "ticket_id": ticket["ticket_id"], "race_id": rid,
            "frozen_field": sorted(frozen), "listed_field": sorted(runners[rid]),
            "cached_winner": cached, "selection": selection,
            "selected_result": (
                {k: chosen[0].get(k) for k in ("place", "kmTime", "odds")}
                if len(chosen) == 1 else None
            ),
            "explicit_scratched": sorted(
                str(r["startNumber"]) for r in starts if r.get("isScratched") is True
            ) if starts else None,
            "scratch_list_explicit": (
                scratch_set(bodies["scratched"], race["race_no"]) is not None
                if bodies.get("scratched") is not None else False
            ),
            "physical_gate_blockers": gate, "review": review, "receipts": receipts,
        })
    warning_cases = []
    for warning in warnings:
        rid = warning["race_id"]
        _, key, _ = rid.split(":")
        race = races[rid]
        bodies, receipts = sources(client, key, race["race_no"], roster=False)
        complete = bodies.get("complete") or {}
        rows = complete.get("results") or []
        winners = [
            str(r.get("startNumber")) for r in rows
            if isinstance(r, dict) and r.get("place") == 1
        ]
        warning_cases.append({
            "race_id": rid, "decision_status": decisions[rid]["decision_status"],
            "ticket_count": decisions[rid]["ticket_count"],
            "official_complete": complete.get("isComplete") is True,
            "result_rows": len(rows), "winner_candidates": winners,
            "receipts": receipts, "outcome_written": False,
        })
    client.frozen = True
    trace = []
    first = settle_open_shadow_tickets(store, client=client, trace_hook=trace.append)
    middle = {r["ticket_id"]: r for r in store.fetch_table("shadow_tickets")}
    second = settle_open_shadow_tickets(store, client=client)
    final = {r["ticket_id"]: r for r in store.fetch_table("shadow_tickets")}
    need(middle == final, "REPLAY_NOT_IDEMPOTENT")
    need(set(baseline) == set(final), "TICKET_IDENTITY_CHANGED")
    changed = {key for key in baseline if baseline[key] != final[key]}
    need(changed == expected, "UNEXPECTED_SETTLEMENT_CHANGE")
    for key in changed:
        left, right = baseline[key], final[key]
        need(
            right["status"] == "SETTLED"
            and all(left[k] == right[k] for k in left if k not in MUTABLE_TICKET),
            "FROZEN_TICKET_CHANGED",
        )
    after = run_v1_audit(store)
    need(immutable == fingerprints(store), "NON_SETTLEMENT_TABLE_CHANGED")
    need(sha_file(archive) == ZIP_SHA, "ORIGINAL_ARCHIVE_CHANGED")
    for case in cases:
        key = case["ticket_id"]
        case["before_status"] = baseline[key]["status"]
        case["after_status"] = final[key]["status"]
        case["actual_trace"] = [t["decision_reason"] for t in trace if t["ticket_id"] == key]
        case["isolated_settlement_only"] = key in changed
    return {
        "schema": "P0_SETTLEMENT_EXACT_STATE_TEST_V1",
        "original_artifact_id": 15608447460, "zip_sha256": ZIP_SHA, "sqlite_sha256": DB_SHA,
        "audit_before": audit_summary(before), "audit_after": audit_summary(after),
        "cases": cases, "warning_cases": warning_cases,
        "actual_engine_first": vars(first), "actual_engine_second": vars(second),
        "logical_tables_verified_unchanged": len(immutable),
        "isolated_changed_tickets": len(changed), "idempotent": True,
        "production_written": False, "bet_authority": False,
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--archive", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    with tempfile.TemporaryDirectory(prefix="p0-settlement-") as folder:
        report = run(args.archive, Path(folder))
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({
        "isolated_changed_tickets": report["isolated_changed_tickets"],
        "settlement_before": report["audit_before"]["settlement"]["status"],
        "settlement_after": report["audit_after"]["settlement"]["status"],
        "production_written": False, "bet_authority": False,
    }))


if __name__ == "__main__":
    main()
