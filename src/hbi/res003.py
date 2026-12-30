"""HQ-frozen RES-003 research sidecar. Never a decision or PIT authority."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .evaluation import log_loss, multiclass_brier
from .probability import normalize_market_odds
from .prospective_outcome_scorecard import _field, _market, _probs, clock, read_archived_models

MODEL_ID = "RES003_FAVORITE_RANK_GATE_V1"
CORE_ID = "CORE_004_EXPLORATORY_MULTIFACTOR_V0_NOT_FITTED"
SPEC_SHA256 = "6c95e1fc1103f6761d39db6dc99751178f4a91fc1041e75ddf8a8ef2144f5bfd"
SPEC_TIME = datetime(2026, 12, 30, 9, 51, 51, tzinfo=UTC)
WIN_CATEGORY = "RES003_PRIVATE_WIN_ORIGINAL_V1"
PHYSICAL = re.compile(r"RIKSTOTO:([A-Z0-9_-]+):([1-9][0-9]*)")
SHA = re.compile(r"[0-9a-f]{64}")


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _vector(values: dict) -> bool:
    return (
        isinstance(values, dict) and len(values) >= 2
        and all(isinstance(k, str) and k for k in values)
        and all(type(v) in (int, float) and math.isfinite(v) and 0 < v < 1
                for v in values.values())
        and abs(math.fsum(values.values()) - 1) <= 1e-9
    )


def rank_gate(core: dict, odds: dict) -> dict:
    """The entire frozen rule. Exact ties; no normalization of CORE."""
    if not _vector(core):
        raise ValueError("DATA_BLOCKED:CORE004_VECTOR_INVALID")
    if (not isinstance(odds, dict) or set(odds) != set(core)
            or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 1
                   for v in odds.values())):
        raise ValueError("MARKET_BLOCKED:WIN_FULL_FIELD_INVALID")
    market = normalize_market_odds(odds)
    if not _vector(market):
        raise ValueError("MARKET_BLOCKED:WIN_VECTOR_INVALID")
    favorites = [key for key, value in odds.items() if value == min(odds.values())]
    favorite = favorites[0] if len(favorites) == 1 else None
    rank = None
    if favorite is not None:
        p = core[favorite]
        rank = 1 + sum(v > p for v in core.values()) + (sum(v == p for v in core.values()) - 1) / 2
    trigger = rank is not None and rank > 2
    return {
        "favorite_selection_id": favorite, "favorite_midrank": rank,
        "trigger": trigger, "K": dict(core), "M": market,
        "H": dict(market if trigger else core),
    }


def _read(path: Path) -> tuple[dict, str]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("DATA_BLOCKED:ORIGINAL_MISSING")
    raw = path.read_bytes()
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("DATA_BLOCKED:ORIGINAL_INVALID")
    return value, digest(raw)


def _write(path: Path, value: dict) -> str:
    raw = (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode()
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    if path.read_bytes() != raw:
        raise ValueError("DATA_BLOCKED:FREEZE_READBACK_MISMATCH")
    return digest(raw)


def retain_win_receipt(store, root: Path, approval: str, *, race_id: str, fetch, observed_at):
    """Reuse the private original adapter on the SAME GET already used by CORE-003."""
    from .private_win_archive import archive_win
    from .providers.rikstoto import OriginalBytesFetchResult

    if not isinstance(fetch, OriginalBytesFetchResult):
        raise ValueError("MARKET_BLOCKED:WIN_ORIGINAL_NOT_RETAINED")
    if root.is_symlink() or not root.is_dir() or root.stat().st_mode & 0o077:
        raise ValueError("MARKET_BLOCKED:PRIVATE_WIN_ROOT_REQUIRED")
    receipt_sha = archive_win(root, fetch, race_id=race_id, approval_id=approval)
    match = PHYSICAL.fullmatch(race_id)
    if match is None:
        raise ValueError("DATA_BLOCKED:PHYSICAL_RACE_ID_INVALID")
    # Store only a link, never original HTTP bytes in a public artifact.
    payload = {
        "race_id": race_id, "receipt_sha256": receipt_sha,
        "body_sha256": fetch.response_body_sha256,
        "response_completed_at_utc": fetch.response_completed_at.astimezone(UTC).isoformat(),
    }
    store.insert_provider_payload(
        payload_id=digest(json.dumps([race_id, observed_at.isoformat(), receipt_sha]).encode()),
        provider="rikstoto", category=WIN_CATEGORY, provider_raceday_key=match[1],
        race_number=int(match[2]), product="V", observed_at=observed_at,
        source_uri=fetch.url, payload=payload,
    )


def _win_original(db: Path, root: Path | None, model: dict, active: list[dict]) -> dict:
    from .private_win_archive import _blob, verify_win
    from .providers.rikstoto import RikstotoClient

    if root is None:
        raise ValueError("MARKET_BLOCKED:PRIVATE_WIN_ORIGINAL_ARCHIVE_UNAVAILABLE")
    rid = model["race"]["race_id"]
    match = PHYSICAL.fullmatch(rid)
    observed = clock(active[0]["win_odds_observed_at_utc"])
    asof = clock(model["as_of_utc"])
    with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        rows = conn.execute(
            """SELECT observed_at_utc, source_uri, payload_json FROM provider_payloads
            WHERE provider='rikstoto' AND category=? AND provider_raceday_key=?
            AND race_number=? AND product='V'""",
            (WIN_CATEGORY, match[1], int(match[2])),
        ).fetchall()
    exact = [r for r in rows if clock(r[0]) == observed]
    if len(exact) != 1:
        raise ValueError("MARKET_BLOCKED:EXACT_WIN_ORIGINAL_RECEIPT_MISSING_OR_AMBIGUOUS")
    _, uri, payload = exact[0]
    link = json.loads(payload)
    try:
        rec = verify_win(root, link["receipt_sha256"])
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("MARKET_BLOCKED:WIN_ORIGINAL_RECEIPT_VERIFICATION_FAILED") from exc
    source_time = clock(rec.get("response_completed_at_utc"))
    expected = f"{RikstotoClient.API}/game/{match[1]}/betdistribution/winodds/{match[2]}"
    if (link.get("race_id") != rid or rec.get("race_id") != rid
            or uri != expected or rec.get("source_uri") != expected
            or rec["body_sha256"] != link["body_sha256"]
            or source_time != clock(link["response_completed_at_utc"])
            or source_time is None or not source_time <= observed <= asof
            or any(r.get("win_odds_source_uri") != expected for r in active)):
        raise ValueError("MARKET_BLOCKED:WIN_ORIGINAL_SOURCE_OR_CLOCK_CONFLICT")
    try:
        raw = _blob(root, rec["body_sha256"])
        envelope = json.loads(raw)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ValueError("MARKET_BLOCKED:WIN_ORIGINAL_BODY_VERIFICATION_FAILED") from exc
    raw_rows = (envelope.get("result") if isinstance(envelope, dict)
                and envelope.get("success") is True else None)
    if not isinstance(raw_rows, list):
        raise ValueError("MARKET_BLOCKED:WIN_ORIGINAL_RESPONSE_INVALID")
    by_number = {}
    for row in raw_rows:
        sid = str(row["startNumber"])
        if sid in by_number:
            raise ValueError("MARKET_BLOCKED:WIN_ORIGINAL_DUPLICATE_SELECTION")
        by_number[sid] = row
    if set(by_number) != {r["selection_id"] for r in model["runners"]}:
        raise ValueError("MARKET_BLOCKED:WIN_ORIGINAL_ROSTER_CONFLICT")
    updates = {}
    for runner in active:
        sid = runner["selection_id"]
        row = by_number[sid]
        value = row.get("odds")
        if (type(value) not in (int, float) or value != runner["win_odds"]
                or not isinstance(row.get("lastUpdated"), str)):
            raise ValueError("MARKET_BLOCKED:WIN_ORIGINAL_PRICE_CONFLICT")
        updated = RikstotoClient.parse_timestamp(row["lastUpdated"])
        if updated > source_time:
            raise ValueError("MARKET_BLOCKED:WIN_ORIGINAL_UPDATE_AFTER_CAPTURE")
        updates[sid] = updated.isoformat()
    return {
        "receipt_sha256": link["receipt_sha256"], "original_body_sha256": rec["body_sha256"],
        "source_uri": uri, "product": "V", "response_completed_at_utc": source_time.isoformat(),
        "ingested_at_utc": observed.isoformat(), "provider_updates_utc": updates,
        "pool_identity_and_turnover": "NOT_INDEPENDENTLY_ATTESTED_BY_WIN_RESPONSE",
    }


def freeze(*, parent: Path, link_path: Path, db: Path, win_root: Path | None,
           cutoff: datetime) -> dict:
    """Called immediately after existing parent/Collector gates, never from readback."""
    model, parent_sha = _read(parent)
    link, link_sha = _read(link_path)
    active, blockers = _field(model)
    started = clock(model.get("analysis_started_at_utc"))
    calculated = clock(model.get("model_calculated_at_utc"))
    created = clock(model.get("report_created_at_utc"))
    asof = clock(model.get("as_of_utc"))
    now = datetime.now(UTC)
    race = model.get("race", {})
    match = PHYSICAL.fullmatch(str(race.get("race_id")))
    start = clock(race.get("start_time_utc"))
    if start is None or cutoff.utcoffset() is None:
        raise ValueError("DATA_BLOCKED:INVALID_CUTOFF")
    cutoff = min(cutoff, start - timedelta(minutes=4))
    if (blockers or not active or match is None or int(match[2]) != race.get("race_no")
            or race.get("country") not in {"NO", "SE"} or race.get("discipline") != "trot"
            or model.get("schema") != "BET_MVP_001_FROZEN_SHADOW_V1"
            or model.get("model_versions", {}).get("core004") != CORE_ID
            or not re.fullmatch(r"[0-9a-f]{40}", str(model.get("git_sha_of_current_workspace")))
            or not all((started, calculated, created, asof))
            or not asof <= started <= calculated <= created <= now < cutoff
            or not SPEC_TIME < started
            or link.get("schema") != "COLLECTOR_RESEARCH_ONLY_MODEL_REPORT_V1"
            or link.get("race_id") != race["race_id"]
            or link.get("research_model_eligible") is not True
            or link.get("bet_authority") is not False
            or link.get("model_input_approved") is not False
            or link.get("independent_identity_attested") is not False
            or link.get("pit_certified") is not False
            or link.get("model", {}).get("original_shadow_json_sha256") != parent_sha
            or link.get("model", {}).get("model_versions") != model["model_versions"]
            or link.get("sqlite_import_receipt", {}).get("source_database_sha256")
            != model.get("source_database_sha256")
            or not SHA.fullmatch(str(model.get("source_database_sha256")))):
        raise ValueError("DATA_BLOCKED:PARENT_MODEL_OR_SOURCE_GATE_INVALID")
    source = link.get("collector_original_sources", {})
    roster = link.get("original_field")
    identities = link.get("research_identity_evidence")
    if (not isinstance(roster, list) or len(roster) != len(model["runners"])
            or not isinstance(identities, list) or len(identities) != len(roster)
            or any(not SHA.fullmatch(str(source.get(key))) for key in (
                "collector_starts_sha256", "collector_program_pdf_sha256", "collector_manifest_sha256"))
            or any(clock(source.get(key)) is None or clock(source[key]) > asof for key in (
                "collector_starts_observed_at_utc", "collector_pdf_observed_at_utc"))
            or len({r.get("start_number") for r in roster}) != len(roster)
            or {(r["start_number"], r["scratched"]) for r in roster}
            != {(r["start_number"], r["scratched"]) for r in model["runners"]}
            or any(not isinstance(r.get("registration_number"), str) or not r["registration_number"]
                   for r in roster)
            or {r.get("start_number") for r in identities} != {r["start_number"] for r in roster}
            or any((r.get("rikstoto") or {}).get("raw_sha256") != source["collector_starts_sha256"]
                   for r in identities)):
        raise ValueError("DATA_BLOCKED:COLLECTOR_ROSTER_OR_PROVENANCE_INVALID")
    if (model.get("market_status") != "MARKET_READY"
            or model.get("analysis_status") != "RESEARCH_READY"
            or model.get("source_blocks") != []
            or _market(active, asof) is None):
        raise ValueError("MARKET_BLOCKED:PARENT_MARKET_GATE_INVALID")
    market = _win_original(db, win_root, model, active)
    core = _probs(active, "core004_p_win")
    odds = {r["selection_id"]: r["win_odds"] for r in active}
    result = rank_gate(core, odds)
    if _market(active, asof) != result["M"]:
        raise ValueError("MARKET_BLOCKED:MARKET_NORMALIZATION_CONFLICT")
    if any(type(r.get("normalized_market_p")) not in (int, float)
           or not math.isclose(r["normalized_market_p"], result["M"][r["selection_id"]],
                               rel_tol=0, abs_tol=1e-9) for r in active):
        raise ValueError("MARKET_BLOCKED:PARENT_MARKET_VECTOR_CONFLICT")
    calc = datetime.now(UTC)
    if calc >= cutoff:
        raise ValueError("DATA_BLOCKED:RES003_CALCULATION_MISSED_T4")
    value = {
        "schema": "RES003_PROSPECTIVE_SHADOW_V1", "model_identity": MODEL_ID,
        "specification_sha256": SPEC_SHA256, "race": race,
        "parent_model_sha256": parent_sha, "parent_model_identity": CORE_ID,
        "parent_code_sha": model["git_sha_of_current_workspace"],
        "code_commit": model["git_sha_of_current_workspace"],
        "collector_research_link_sha256": link_sha,
        "source_database_sha256": model["source_database_sha256"],
        "parent_source_audit": model["source_audit"],
        "collector_original_sources": link["collector_original_sources"],
        "identity_evidence": link["research_identity_evidence"],
        "original_roster": link["original_field"],
        "active_field": [{"selection_id": r["selection_id"], "start_number": r["start_number"]}
                         for r in active],
        "win": market, "raw_win_odds": odds, **result,
        "parent_created_at_utc": created.isoformat(), "as_of_utc": asof.isoformat(),
        "parent_readback_at_utc": now.isoformat(), "calculated_at_utc": calc.isoformat(),
        "freeze_started_at_utc": datetime.now(UTC).isoformat(), "cutoff_utc": cutoff.isoformat(),
        "pit_status": "PIT_NOT_CERTIFIED", "shadow_only": True, "bet_authority": False,
    }
    out = parent.parent / "res003-shadow.json"
    if out.exists() or (parent.parent / "res003-freeze-receipt.json").exists():
        raise ValueError("DATA_BLOCKED:RES003_ORIGINAL_ALREADY_EXISTS")
    sha = _write(out, value)
    readback = datetime.now(UTC)
    if readback >= cutoff:
        raise ValueError("DATA_BLOCKED:RES003_FREEZE_READBACK_MISSED_T4")
    receipt = {
        "schema": "RES003_FREEZE_RECEIPT_V1", "model_identity": MODEL_ID,
        "parent_model_sha256": parent_sha, "original_sha256": sha,
        "readback_at_utc": readback.isoformat(), "cutoff_utc": cutoff.isoformat(),
        "bet_authority": False,
    }
    _write(parent.parent / "res003-freeze-receipt.json", receipt)
    return receipt


def attempt(**kwargs) -> dict:
    """An H rejection never changes parent acceptance or its original index."""
    try:
        return {"status": "FROZEN_RESEARCH_ONLY", **freeze(**kwargs)}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as exc:
        code = str(exc).split(":")[0]
        if code not in {"DATA_BLOCKED", "MARKET_BLOCKED"}:
            code = "DATA_BLOCKED"
        return {"status": code, "reason": str(exc) if str(exc).startswith(code + ":")
                else type(exc).__name__, "bet_authority": False}


def score_existing(models_root: Path, scorecard: Path, output: Path) -> dict:
    """Join the already-selected DEV-009 parent/official outcome, never re-predict H."""
    baseline, baseline_sha = _read(scorecard)
    if (baseline.get("schema") != "DEV009_PROSPECTIVE_OUTCOME_SCORECARD_V1"
            or baseline.get("bet_authority") is not False):
        raise ValueError("DATA_BLOCKED:INVALID_DEV009_SCORECARD")
    models, errors, _ = read_archived_models(models_root)
    selected = {item["race_id"]: item for item in models}
    records = []
    for record in baseline["records"]:
        rid = record["race_id"]
        item = selected.get(rid)
        # Earlier dates are outside this separate cohort. On freeze day the
        # original model and actual cutoff clocks still govern inclusion.
        match = re.search(r"\d{4}-\d{2}-\d{2}", rid)
        if match is None or match[0] < "2026-12-30":
            continue
        if item:
            start = clock(item["model"]["race"].get("start_time_utc"))
            if start is not None and start - timedelta(minutes=4) <= SPEC_TIME:
                continue
        row = {"race_id": rid, "status": "DATA_BLOCKED", "score": None,
               "reason": "NO_VERIFIED_RES003_ORIGINAL", "bet_authority": False}
        records.append(row)
        if not item or item["model_sha256"] != record.get("source_model_original_sha256"):
            continue
        folder = Path(item["original_model_path"]).parent
        try:
            status, _ = _read(folder / "res003-status.json")
            if status.get("status") in {"DATA_BLOCKED", "MARKET_BLOCKED"}:
                row.update(status=status["status"], reason=status.get("reason"))
                continue
        except (OSError, ValueError, TypeError):
            pass
        try:
            value, sha = _read(folder / "res003-shadow.json")
            receipt, receipt_sha = _read(folder / "res003-freeze-receipt.json")
            parent = item["model"]
            active, blockers = _field(parent)
            parent_created = clock(parent.get("report_created_at_utc"))
            cutoff = clock(value["cutoff_utc"])
            calc = clock(value["calculated_at_utc"])
            freeze_at = clock(value["freeze_started_at_utc"])
            readback = clock(receipt["readback_at_utc"])
            if (blockers or not active or value.get("schema") != "RES003_PROSPECTIVE_SHADOW_V1"
                    or receipt.get("schema") != "RES003_FREEZE_RECEIPT_V1"
                    or value.get("model_identity") != MODEL_ID
                    or receipt.get("model_identity") != MODEL_ID
                    or value.get("specification_sha256") != SPEC_SHA256
                    or value.get("bet_authority") is not False or receipt.get("bet_authority") is not False
                    or value["race"] != parent["race"]
                    or value["parent_model_sha256"] != item["model_sha256"]
                    or receipt["parent_model_sha256"] != item["model_sha256"]
                    or receipt["original_sha256"] != sha or receipt["cutoff_utc"] != value["cutoff_utc"]
                    or not all((parent_created, cutoff, calc, freeze_at, readback))
                    or not SPEC_TIME < parent_created <= calc <= freeze_at <= readback < cutoff
                    or cutoff > clock(parent["race"]["start_time_utc"]) - timedelta(minutes=4)
                    or value.get("active_field") != [
                        {"selection_id": r["selection_id"], "start_number": r["start_number"]}
                        for r in active]
                    or value["K"] != _probs(active, "core004_p_win")
                    or value["M"] != _market(active, clock(parent["as_of_utc"]))
                    or not _vector(value["H"]) or type(value["trigger"]) is not bool
                    or value["H"] != (value["M"] if value["trigger"] else value["K"])):
                raise ValueError("DATA_BLOCKED:RES003_ORIGINAL_CONTRACT_INVALID")
            row.update({
                "parent_model_sha256": item["model_sha256"], "res003_original_sha256": sha,
                "res003_readback_receipt_sha256": receipt_sha,
                "trigger": value["trigger"], "active_runners": len(active),
                "settlement_status": record.get("status"), "status": "PENDING",
                "reason": "OFFICIAL_OUTCOME_NOT_EVALUABLE",
            })
            winner = record.get("winner_selection_id")
            if (record.get("status") != "EVALUABLE_RESEARCH_ONLY"
                    or not record.get("score") or winner not in value["H"]):
                continue
            # The existing DEV-009 join enforces official roster and result
            # identity. Independent PIT and actual start/pool-lock remain
            # separate gates; no diagnostic is promoted by this sidecar.
            scores = {}
            for key in ("H", "K", "M"):
                scores[key] = {
                    "log_loss": log_loss(value[key], winner),
                    "brier": multiclass_brier(value[key], winner),
                }
            row.update({
                "status": "EVALUABLE_RESEARCH_DIAGNOSTIC_ONLY",
                "reason": "PIT_AND_ACTUAL_OFF_POOL_LOCK_NOT_ATTESTED_BY_RES003",
                "score": scores, "paired_delta_log_loss": scores["H"]["log_loss"] - scores["K"]["log_loss"],
                "official_result_receipts": record.get("original_result_receipts", []),
                "winner_selection_id": winner, "pit_certified": False,
            })
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    report = {
        "schema": "RES003_SEPARATE_OUTCOME_READBACK_V1", "model_identity": MODEL_ID,
        "specification_sha256": SPEC_SHA256, "source_dev009_scorecard_sha256": baseline_sha,
        "records": records, "archive_errors": errors, "pit_certified": False,
        "qualified_prospective_races": 0,
        "bet_authority": False, "shadow_only": True,
    }
    _write(output, report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models-root", type=Path, required=True)
    parser.add_argument("--scorecard", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = score_existing(args.models_root, args.scorecard, args.out)
    print(json.dumps({"res003_records": len(report["records"]),
                      "diagnostic_scored": sum(r["score"] is not None for r in report["records"]),
                      "bet_authority": False}))


if __name__ == "__main__":
    main()
