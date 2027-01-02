"""Separate Rikstoto career-aggregate research admission (never PIT or Ledger).

Reuses #236 without changing canonical handoff or model weights. Only the
observed ATG-ID blockage is eligible for this additional research lane.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .bet_mvp_shadow import aware, select_fixed_cohort_races, sha256
from .collector_handoff import OriginalArchive, authenticated_collector_origin, sha
from .norwegian_aggregate_replay import replay

SCHEMA = "RIKSTOTO_FIRST_RESEARCH_ADMISSION_V1"
ATG_ONLY = {
    "COLLECTOR_ATG_ATG_IDENTITY_UNVERIFIED",
    "IDENTITY_CROSS_PROVIDER_NOT_ATTESTED",
}
MAX_ROSTER_AGE = timedelta(minutes=30)


def _now():
    return datetime.now(UTC)


def _roster(rows, *, handoff=False):
    result = {}
    for row in rows:
        sid = str(row["start_number"] if handoff else row["selection_id"])
        reg = row["registration_number"] if handoff else row["registration_observed"]
        if sid in result or type(row["scratched"]) is not bool:
            raise ValueError("RESEARCH_ROSTER_INVALID")
        result[sid] = (row["horse_name"], reg, row["scratched"])
    return result


def _bound_input(conn, record, result, entry, *, archive, as_of):
    rid = entry["race_id"]
    if (record["race_id"] != rid or record.get("source_imported_to_sqlite") is not True
            or record.get("import_record_verified") is not True
            or record.get("model_input_approved") is not False
            or record.get("research_model_eligible") is not False
            or set(record["blockers"]) != ATG_ONLY):
        raise ValueError("RESEARCH_FALLBACK_NOT_APPLICABLE")
    if (result.get("status") != "ISOLATED_REPLAY_NOT_ADMITTED"
            or result.get("race_id") != rid
            or result.get("champion_version") != "FUNDAMENTAL_CHAMPION_V1_1"
            or result.get("core_model_id") != "CORE_004_EXPLORATORY_MULTIFACTOR_V0_NOT_FITTED"):
        raise ValueError("RESEARCH_MODEL_IDENTITY_CONFLICT")
    if result["source_quality"] != "SAME_PROVIDER_PDF_JSON_CONCORDANT":
        raise ValueError("RESEARCH_PDF_JSON_CONCORDANCE_REQUIRED")
    source = record["model_input_sources"]
    if (source["collector_starts_sha256"] != result["source_hashes"]["starts"]
            or source["collector_program_pdf_sha256"] != result["source_hashes"]["program"]
            or source["collector_manifest_sha256"] != sha(archive.manifest_raw)):
        raise ValueError("RESEARCH_ORIGINAL_HASH_CONFLICT")
    roster = _roster(result["roster"])
    if roster != _roster(record["runners"], handoff=True):
        raise ValueError("RESEARCH_HANDOFF_ROSTER_CONFLICT")
    # The already authenticated handoff matched the live and retained starts
    # versions. Bind that exact immutable import, not just the report flag.
    rows = conn.execute(
        "SELECT payload_json,observed_at_utc,source_uri FROM provider_payloads "
        "WHERE payload_id=? AND provider='collector' AND category='ORIGINAL_PROGRAM_ROSTER_V1'",
        (record["import_payload_id"],),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError("RESEARCH_IMPORT_READBACK_MISSING")
    stored = json.loads(rows[0]["payload_json"])
    if (stored["race_id"] != rid
            or _roster(stored["original_field"], handoff=True) != roster
            or stored["source_checksums"] != {k: v for k, v in source.items()
                                              if k.startswith("collector_")}
            or rows[0]["observed_at_utc"] != source["collector_starts_observed_at_utc"]
            or rows[0]["source_uri"] != source["collector_starts_uri"]):
        raise ValueError("RESEARCH_IMPORT_READBACK_CONFLICT")
    live = conn.execute(
        "SELECT selection_id,horse_name,scratched FROM runners WHERE race_id=?", (rid,),
    ).fetchall()
    if (len(live) != len(roster)
            or any(type(r["scratched"]) is not int or r["scratched"] not in (0, 1) for r in live)
            or {str(r["selection_id"]): (r["horse_name"], bool(r["scratched"])) for r in live}
            != {k: (v[0], v[2]) for k, v in roster.items()}):
        raise ValueError("RESEARCH_LIVE_ROSTER_CONFLICT")
    start = aware(result["scheduled_start_utc"])
    if start != aware(entry["start_time_utc"]):
        raise ValueError("RESEARCH_START_CLOCK_CONFLICT")
    cutoff = min(aware(result["cutoff_utc"]),
                 aware(entry["earliest_source_start_utc"]) - timedelta(minutes=4))
    observed = aware(result["replay_as_of_utc"])
    roster_at = aware(source["collector_starts_observed_at_utc"])
    if not roster_at <= observed <= as_of < cutoff or as_of - roster_at > MAX_ROSTER_AGE:
        raise ValueError("RESEARCH_CLOCK_OR_ROSTER_STALE")
    active = {k for k, v in roster.items() if not v[2]}
    for model in ("champion", "core"):
        vector = result[model]
        if (len(active) < 2 or set(vector) != active
                or not all(type(p) in (int, float) and math.isfinite(p) and 0 < p <= 1
                           for p in vector.values())
                or not math.isclose(sum(vector.values()), 1, abs_tol=1e-12, rel_tol=0)):
            raise ValueError("RESEARCH_VECTOR_INVALID")
    return cutoff, roster_at


def admission(db, collector, origin, source_report, handoff, *, source_sha, replay_as_of=None):
    """Return a separate fixed-cohort report, with no database mutation.

    Explicit historical as-of always produces retrospective evidence. A live
    candidate also needs its externally recorded artifact creation before
    cutoff before an evaluator can treat it as a genuine prospective freeze.
    """
    if not re.fullmatch(r"[0-9a-f]{40}", source_sha):
        raise ValueError("RESEARCH_CODE_SHA_REQUIRED")
    entered = _now()
    as_of = aware(replay_as_of) if replay_as_of is not None else entered
    if as_of > entered:
        raise ValueError("RESEARCH_ASOF_IN_FUTURE")
    if (not authenticated_collector_origin(origin)
            or not re.fullmatch(r"[0-9a-f]{40}", origin.get("head_sha", ""))
            or origin.get("workflow_id") != 388333234
            or origin.get("head_branch") != "main"
            or origin.get("head_repository") != "Maremoo2/rikstoto-program-collector"
            or origin.get("workflow_path") != ".github/workflows/rikstoto-morning.yml"):
        raise ValueError("RESEARCH_COLLECTOR_ORIGIN_UNVERIFIED")
    if not (aware(origin["created_at_utc"]) <= aware(source_report["finished_at_utc"])
            <= aware(handoff["as_of_utc"]) <= as_of):
        raise ValueError("RESEARCH_REPORT_CLOCK_CONFLICT")
    records = handoff["records"]
    by_id = {row["race_id"]: row for row in records}
    if len(by_id) != len(records):
        raise ValueError("RESEARCH_DUPLICATE_HANDOFF")
    archive = OriginalArchive(Path(collector))
    report = {"schema": SCHEMA, "source_code_sha": source_sha,
              "as_of_utc": as_of.isoformat(), "retrospective": replay_as_of is not None,
              "collector_origin": origin, "bet_authority": False, "pit_certified": False,
              "model_input_approved": False, "ledger_eligible": False, "records": []}
    conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        selection = select_fixed_cohort_races(conn, source_report, as_of)
        report["original_cohort"] = selection["original_cohort"]
        report["records"].extend({**e, "status": "BLOCKED"} for e in selection["not_processed"])
        readiness = {r["race_id"]: r for r in source_report["race_readiness_after"]}
        for entry in selection["eligible"]:
            rid = entry["race_id"]
            try:
                record = by_id[rid]
                if (set(record["blockers"]) != ATG_ONLY
                        or record.get("source_imported_to_sqlite") is not True
                        or record.get("import_record_verified") is not True):
                    raise ValueError("RESEARCH_FALLBACK_NOT_APPLICABLE")
                result = replay(collector, rid, source_as_of=as_of.isoformat())
                cutoff, roster_at = _bound_input(
                    conn, record, result, entry, archive=archive, as_of=as_of,
                )
                finished = _now()
                if replay_as_of is None and (
                    not as_of <= aware(result["generated_at_utc"]) <= finished < cutoff
                    or finished - roster_at > MAX_ROSTER_AGE
                ):
                    raise ValueError("RESEARCH_FREEZE_MISSED_CUTOFF_OR_FRESHNESS")
                row = {**result,
                       "status": ("RETROSPECTIVE_RESEARCH_ADMITTED" if replay_as_of is not None
                                  else "PROSPECTIVE_RESEARCH_FREEZE_CANDIDATE"),
                       "prospective_prediction": False,
                       "freeze_candidate_at_utc": (finished.isoformat()
                                                   if replay_as_of is None else None),
                       "external_pre_cutoff_artifact_required": True,
                       "conservative_cutoff_utc": cutoff.isoformat(),
                       "collector_manifest_raw_sha256": sha(archive.manifest_raw),
                       "import_payload_id": record["import_payload_id"],
                       "market_source_ready": readiness[rid]["win_market_complete_as_of_t4"] is True,
                       "market_original_certified": False,
                       "canonical_model_input_approved": False,
                       "ledger_eligible": False, "res003_eligible": False}
                report["records"].append(row)
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
                report["records"].append({"race_id": rid, "status": "BLOCKED", "reason": str(exc)})
    finally:
        conn.close()
        if archive.zipped:
            archive.zipped.close()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("db", "collector", "origin", "source-report", "handoff", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--replay-as-of", help="Historical input clock; never a prospective freeze")
    args = parser.parse_args()

    def read(path):
        return json.loads(path.read_bytes())

    report = admission(args.db, args.collector, read(args.origin), read(args.source_report),
                       read(args.handoff), source_sha=args.source_sha,
                       replay_as_of=args.replay_as_of)
    report["source_report_sha256"] = sha256(args.source_report)
    report["collector_handoff_sha256"] = sha256(args.handoff)
    report["collector_origin_sha256"] = sha256(args.origin)
    if args.collector.is_file():
        report["collector_archive_sha256"] = sha256(args.collector)
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2, allow_nan=False)


if __name__ == "__main__":
    main()
