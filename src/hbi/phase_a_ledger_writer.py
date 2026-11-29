"""006B: test-only Phase A row planning and exact readback. No live adapter."""
from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta

from .phase_a_contract import _name

HEADERS = {
    "RaceAssessments": ["assessment_id", "race_id", "assessed_at_iso", "assessment_epoch_utc", "scheduled_start_epoch_utc", "non_scratched_horses", "horses_really_assessed", "fullfield_scratches_QA", "race_shape_documented", "data_score_25", "shape_score_20", "mispricing_score_30", "liquidity_score_15", "fit_score_10", "total_score_formula", "score_bounds_QA_formula", "A_WATCH_GATE_formula", "FULL_RACE_QA_formula", "candidate_horse_no", "candidate_horse_name", "mispricing_hypothesis", "counterargument", "race_shape_summary", "source_url", "source_observed_at_iso", "assessment_status", "notes", "freeze_ref", "pilot_id", "STATUS_QA_consistent_formula", "assessment_ISO_epoch_QA", "field_snapshot_id", "strict_roster_qa_formula"],
    "RaceFieldSnapshots": ["field_snapshot_id", "race_id", "horse_no", "horse_name", "post", "distance_m", "scratch_state", "driver", "trainer", "source_uri", "observed_at_iso", "observed_epoch_utc", "scheduled_start_epoch_utc", "equipment_asof", "field_version", "source_kind", "member_key_formula", "unique_member_QA_formula", "official_prestart_QA_formula", "notes", "observed_ISO_epoch_QA"],
    "RunLog": ["run_id", "run_time_iso", "timezone", "identified_races", "assessed_full", "below_threshold", "partial", "no_data", "unavailable", "not_assessed", "started_before_run_no_ledger_freeze", "source_failures", "write_status", "notes", "new_substantive_attempts_THIS_RUN", "new_completed_pre_watch_THIS_RUN", "new_live_roster_verified_THIS_RUN", "primary_blocker", "next_race_id", "manual_handoff_status"],
    "PreWatchSelectionAudit": ["selection_id", "selection_observed_at_utc", "race_id", "scheduled_start_oslo", "track", "research_priority", "source_readiness", "sports_hypothesis_state", "win_liquidity_state", "time_left_minutes", "selection_decision", "decision_reason", "alternative_considered", "existing_phaseA_score", "linked_preflight_race_id", "public_signal_visibility", "provenance_freeze_class", "outcome_review_state", "later_result_source", "audit_notes"],
    "PreWatchWriteAudit": ["event_id", "observed_at_utc", "run_id", "operation_id", "phase", "target_sheet", "target_A1", "target_sheet_id", "request_type", "expected_row_key", "preflight_check", "write_ACK_status", "http_status", "api_error_code", "provider_error_message_redacted", "readback_status", "readback_at_utc", "retry_or_recovery", "incident_status", "operator_notes"],
}
FORMULA = {"RaceAssessments": {14,15,16,17,29,30,32}, "RaceFieldSnapshots": {16,17,18,20}}
SCORES = ("data_25", "shape_20", "mispricing_30", "liquidity_15", "today_fit_10")


def digest(value):
    return hashlib.sha256((json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False) + "\n").encode()).hexdigest()


def stamp(value):
    dt = datetime.fromisoformat(value)
    if dt.utcoffset() is None:
        raise ValueError("NAIVE_CLOCK")
    return dt.astimezone(UTC)


def iso(dt):
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def require(ok, code):
    if not ok:
        raise ValueError(code)


def row(sheet, **fields):
    headers = HEADERS[sheet]
    require(set(fields) <= set(headers), "UNKNOWN_COLUMN")
    require(not any(headers[i] in fields for i in FORMULA.get(sheet, ())), "FORMULA_WRITE")
    return fields


def positions_from_collector(packet, race_bytes, starts_bytes):
    """Resolve post and individual distance from exact Collector response bytes."""
    source = packet["selected"]["source_pack"]
    program = source["program"]["race"]
    roster = source["official_roster"]
    meeting, race = program["meeting_id"], program["race_number"]
    url = f"https://www.rikstoto.no/api/game/program/{meeting}/V/trot/{race}"
    receipts = [r for r in source["source_receipts"] if r["url"] == url]
    require(len(receipts) == 1, "RACE_POSITION_RECEIPT_MISSING")
    receipt = receipts[0]
    require(receipt["status"] == "JSON_OK"
            and receipt["sha256"] == hashlib.sha256(race_bytes).hexdigest()
            and roster["starts_source"]["sha256"] == hashlib.sha256(starts_bytes).hexdigest(),
            "RACE_POSITION_SOURCE_HASH")
    require(stamp(receipt["at_utc"]) <= stamp(packet["reference_utc"]),
            "RACE_POSITION_SOURCE_FUTURE")
    race_response, starts_response = json.loads(race_bytes), json.loads(starts_bytes)
    require(race_response["success"] is True and starts_response["success"] is True
            and len(race_response["result"]) == 1, "RACE_POSITION_RESPONSE")
    detail = race_response["result"][0]
    base = detail["distance"]
    require(detail["raceNumber"] == race and type(base) is int and base > 0
            and base == program["distance_m"], "RACE_POSITION_IDENTITY")
    starts = starts_response["result"][str(race)]
    by_number = {item["startNumber"]: item for item in starts}
    runners = {r["start_number"]: r for r in roster["runners"]}
    require(len(by_number) == len(starts) and by_number.keys() == runners.keys(), "FULL_FIELD")
    positions = {}
    for runner in detail["starts"]:
        n, post, extra = runner["startNumber"], runner["postPosition"], runner["extraDistance"]
        require(type(n) is int and n in by_number and n not in positions, "RACE_POSITION_IDENTITY")
        official = by_number[n]
        identity = runner["horseRegistrationNumber"]
        require(official["raceKey"] == f"{meeting}#{race}"
                and official["raceNumber"] == race
                and isinstance(identity, str) and bool(identity.strip())
                and identity == official["horseRegistrationNumber"]
                and _name(runner["horseName"]) == _name(official["horseName"])
                == _name(runners[n]["horse_name"]), "RACE_POSITION_IDENTITY")
        require(type(post) is int and post > 0 and type(extra) is int and extra >= 0
                and type(official["extraDistance"]) is int and extra == official["extraDistance"],
                "POSITION_OR_DRIVER_UNKNOWN")
        positions[n] = {"post": post, "distance_m": base + extra}
    require(positions.keys() == runners.keys(), "FULL_FIELD")
    return positions


def prepare_test(packet, envelope, expected_sha, rechecks, reference_time, positions):
    """Reuse 006A's actual offline validator; no upgrade to live authority."""
    from .phase_a_finalizer import evaluate_test_candidate
    result = evaluate_test_candidate(packet, envelope, expected_packet_sha256=expected_sha,
                                     rechecks=rechecks, reference_time=reference_time)
    return plan_test(packet, envelope, result, expected_sha, positions)


def plan_test(packet, envelope, result, expected_sha, positions):
    """Pure mapping of already validated test input; not an independent finalizer.

    positions must provide explicit source-backed post/distance per listed runner.
    The test harness supplies synthetic positions; never infer from start number.
    """
    require(result["schema"] == "CORE_STABILITY_006A_TEST_CANDIDATE_V1"
            and result["status"] == "TEST_CANDIDATE_VALIDATED"
            and result["execution_mode"] == "OFFLINE_REPLAY_ONLY"
            and all(result.get(k) is False for k in ("sports_quality_verified", "live_rechecks_verified",
                "phase_a_completed", "production_freeze", "persist_authorized", "bet_authority")), "AUTHORITY")
    require(bool(re.fullmatch(r"[0-9a-f]{64}", expected_sha))
            and digest(packet) == expected_sha == result["packet_sha256"] == envelope["packet_sha256"]
            and digest(envelope) == result["draft_sha256"], "SOURCE_HASH")
    meta = packet["selected"]["metadata"]
    source = packet["selected"]["source_pack"]
    roster = source["official_roster"]
    run = packet["collector_run_id"]
    race = meta["ledger_race_id"]
    require(result["physical_race_id"] == race and result["race_id"] == meta["race_id"] == source["race_id"]
            and result["source_run_id"] == run == roster["source_run_id"] == source["source_run_id"], "IDENTITY")
    require(roster["status"] == "VERIFIED_AS_OF_SOURCE_CAPTURE" and roster["first_blocker"] is None, "ROSTER")
    receipts = [roster[k] for k in ("starts_source", "driver_changes_source")]
    require(all(r["status"] == "SHA_VERIFIED_SOURCE_RECEIPT" and re.fullmatch(r"[0-9a-f]{64}", r["sha256"])
                for r in receipts), "SOURCE_HASH")
    times = [stamp(r["observed_utc"]) for r in receipts]
    now, start = stamp(result["evaluated_at_test_utc"]), stamp(meta["scheduled_start_iso"])
    deadline = min(min(times) + timedelta(minutes=30), start)
    require(stamp(result["latest_freeze_utc"]) == deadline == stamp(meta["latest_freeze_utc"])
            and max(times) <= now < deadline and stamp(packet["reference_utc"]) <= now, "SOURCE_STALE")
    runners = roster["runners"]
    nums = [r["start_number"] for r in runners]
    active = {r["start_number"] for r in runners if r["is_scratched"] is False}
    scratched = {r["start_number"] for r in runners if r["is_scratched"] is True}
    draft = envelope["draft"]
    reviewed = [int(r["selection_id"]) for r in draft["runners"]]
    require(len(nums) == len(set(nums)) == len(active | scratched) and active and
            active == set(meta["active_numbers"]) and scratched == set(meta["scratch_numbers"])
            and len(reviewed) == len(active) == result["active_count"] and set(reviewed) == active
            and set(positions) == set(nums), "FULL_FIELD")
    require(all(type(n) is int and n > 0 for n in nums), "FULL_FIELD")
    choice = envelope["mispricing_candidate"]
    require(int(choice["selection_id"]) in active and any(r["start_number"] == int(choice["selection_id"])
            and r["horse_name"] == choice["horse_name"] for r in runners), "CANDIDATE")
    scores = result["scores"]
    require(scores == draft["champion_provisional"] and set(scores) == set(SCORES)
            and sum(scores.values()) == result["total_preview"]
            and result["classification_preview"] in ("A_WATCH", "BELOW_THRESHOLD"), "SCORE_BINDING")
    ident = digest([race, run, result["evaluated_at_test_utc"]])[:24]
    aid, fid, rid = (p + ident for p in ("ASSESS_TEST_", "FIELD_TEST_", "RUN_TEST_"))
    observed = min(times)
    uri = receipts[0]["url"]
    notes = json.dumps({"mode": "TEST_ONLY", "classification_preview": result["classification_preview"],
                        "packet": expected_sha, "draft": result["draft_sha256"],
                        "receipts": receipts, "draft_body": draft}, ensure_ascii=False, sort_keys=True)
    fields = []
    for runner in sorted(runners, key=lambda r: r["start_number"]):
        n = runner["start_number"]
        pos = positions[n]
        require(isinstance(pos["post"], (str, int)) and not isinstance(pos["post"], bool)
                and str(pos["post"]).strip() and type(pos["distance_m"]) is int and pos["distance_m"] > 0
                and bool(runner["effective_driver"]), "POSITION_OR_DRIVER_UNKNOWN")
        fields.append(row("RaceFieldSnapshots", field_snapshot_id=fid, race_id=race, horse_no=n,
            horse_name=runner["horse_name"], post=pos["post"], distance_m=pos["distance_m"],
            scratch_state="SCRATCHED" if runner["is_scratched"] else "ACTIVE", driver=runner["effective_driver"],
            source_uri=uri, observed_at_iso=iso(observed), observed_epoch_utc=int(observed.timestamp()),
            scheduled_start_epoch_utc=int(start.timestamp()), equipment_asof="UNKNOWN", field_version=run,
            source_kind="OFFICIAL", notes="TEST ONLY; simulated validation"))
    assessment = row("RaceAssessments", assessment_id=aid, race_id=race, assessed_at_iso=iso(now),
        assessment_epoch_utc=int(now.timestamp()), scheduled_start_epoch_utc=int(start.timestamp()),
        non_scratched_horses=len(active), horses_really_assessed=len(reviewed), fullfield_scratches_QA="YES",
        race_shape_documented="YES", **dict(zip(HEADERS["RaceAssessments"][9:14], (scores[k] for k in SCORES))),
        candidate_horse_no=int(choice["selection_id"]), candidate_horse_name=choice["horse_name"],
        mispricing_hypothesis=choice["hypothesis"], counterargument=choice["counterargument"],
        race_shape_summary=draft["race_shape"], source_url=uri, source_observed_at_iso=iso(observed),
        assessment_status="TEST_ONLY",
        notes=notes, freeze_ref="TEST_ONLY_" + ident, pilot_id="006B_TEST_ONLY", field_snapshot_id=fid)
    return {"RaceAssessments": [assessment], "RaceFieldSnapshots": fields,
        "RunLog": [row("RunLog", run_id=rid, run_time_iso=iso(now), timezone="Europe/Oslo", identified_races=1,
            assessed_full=0, write_status="TEST_ONLY_PENDING_READBACK", notes=aid, primary_blocker="OFFLINE_ONLY")],
        "PreWatchSelectionAudit": [row("PreWatchSelectionAudit", selection_id="SEL_TEST_"+ident,
            selection_observed_at_utc=iso(now), race_id=race, scheduled_start_oslo=meta["scheduled_start_iso"],
            selection_decision="TEST_ONLY", provenance_freeze_class="OFFLINE_REPLAY_ONLY", audit_notes=aid)],
        "PreWatchWriteAudit": [row("PreWatchWriteAudit", event_id="AUDIT_TEST_"+ident, run_id=rid,
            observed_at_utc=iso(now), operation_id=aid, expected_row_key=aid, readback_status="TEST_PENDING")]}


def key(sheet, item):
    if sheet == "RaceFieldSnapshots":
        return item["field_snapshot_id"], item["race_id"], item["horse_no"]
    return item[HEADERS[sheet][0]]


class MemoryLedger:
    """Only in-memory adapter. Faults model provider behavior; no Sheets connection."""
    def __init__(self, fault=None):
        self.headers = deepcopy(HEADERS)
        self.rows = {s: [] for s in HEADERS}
        self.fault = fault
        self.attempts = 0

    def read(self):
        if self.fault == "read_fail" or (self.fault == "read_after_fail" and self.attempts):
            raise TimeoutError
        return deepcopy(self.rows)

    def write(self, plan):
        self.attempts += 1
        if self.fault == "fail":
            raise TimeoutError
        for sheet, rows in plan.items():
            if self.fault == "missing_audit" and sheet == "PreWatchSelectionAudit":
                continue
            if self.fault == "missing_runlog" and sheet == "RunLog":
                continue
            self.rows[sheet].extend(deepcopy(rows))
            if self.fault == "partial":
                raise TimeoutError
        if self.fault == "corrupt":
            self.rows["RaceAssessments"][-1]["notes"] = "changed"
        if self.fault == "timeout":
            raise TimeoutError


def result(status, reason=""):
    return {"status": status, "reason": reason, "execution_mode": "LOCAL_TEST_ONLY",
            "production_written": False, "live_write_authority": False, "bet_authority": False}


def write_live(*args, **kwargs):
    return result("VALIDATION_FAILED", "LIVE_FINALIZER_NOT_IMPLEMENTED")


def write_collector_replay(adapter, packet, envelope, *, expected_sha, rechecks,
                           reference_time, race_bytes, starts_bytes):
    """Run the real finalizer and source-bound writer with local authority only."""
    from .phase_a_finalizer import evaluate_test_candidate

    validated = evaluate_test_candidate(
        packet, envelope, expected_packet_sha256=expected_sha, rechecks=rechecks,
        reference_time=reference_time,
    )
    positions = positions_from_collector(packet, race_bytes, starts_bytes)
    return validated, write_test(adapter, packet, envelope, validated, expected_sha, positions)


def write_test(adapter, packet, envelope, validated, expected_sha, positions):
    # Exact class check prevents this test harness from accepting a real adapter.
    if type(adapter) is not MemoryLedger:
        return result("VALIDATION_FAILED", "LOCAL_ADAPTER_REQUIRED")
    try:
        plan = plan_test(packet, envelope, validated, expected_sha, positions)
        require(adapter.headers == HEADERS, "SCHEMA_CHANGED")
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        return result("SOURCE_STALE" if str(exc) == "SOURCE_STALE" else "VALIDATION_FAILED", str(exc))

    def inspect():
        actual = adapter.read()
        found = 0
        count = sum(len(rows) for rows in plan.values())
        for sheet, rows in plan.items():
            for expected in rows:
                matches = [r for r in actual[sheet] if key(sheet, r) == key(sheet, expected)]
                if len(matches) > 1 or (matches and matches[0] != expected):
                    return "CONFLICT"
                found += bool(matches)
        aid = plan["RaceAssessments"][0]
        field_keys = {key("RaceFieldSnapshots", r) for r in plan["RaceFieldSnapshots"]}
        if any(r["field_snapshot_id"] == aid["field_snapshot_id"]
               and key("RaceFieldSnapshots", r) not in field_keys
               for r in actual["RaceFieldSnapshots"]):
            return "CONFLICT"
        if any(r["race_id"] == aid["race_id"] and r["assessment_id"] != aid["assessment_id"]
               for r in actual["RaceAssessments"]):
            return "CONFLICT"
        return "FULL" if found == count else "PARTIAL" if found else "EMPTY"

    try:
        before = inspect()
    except (TimeoutError, KeyError, TypeError):
        return result("READBACK_MISMATCH", "PREFLIGHT_UNAVAILABLE")
    if before != "EMPTY":
        return result({"FULL": "ALREADY_WRITTEN_VERIFIED", "PARTIAL": "PARTIAL_WRITE",
                       "CONFLICT": "DUPLICATE_CONFLICT"}[before])
    try:
        adapter.write(plan)
    except TimeoutError:
        pass  # ACK unknown: inspect; never blindly retry.
    try:
        after = inspect()
    except (TimeoutError, KeyError, TypeError):
        return result("READBACK_MISMATCH", "WRITE_STATUS_UNKNOWN")
    return result({"FULL": "WRITE_CONFIRMED", "EMPTY": "WRITE_FAILED", "PARTIAL": "PARTIAL_WRITE",
                   "CONFLICT": "READBACK_MISMATCH"}[after])
