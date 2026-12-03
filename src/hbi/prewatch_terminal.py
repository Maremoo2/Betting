from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo


def classify_collector_scope(index: dict, *, day: str, run_id: str, now: datetime) -> dict:
    """Classify every observed queue entry; never equate scope with full-day coverage."""
    report = {"terminal_status": "BLOCKED", "reason": None, "scope": [], "records": [],
              "coverage_complete": False, "pit_certified": False, "bet_authority": False,
              "date_oslo": day, "run_id": run_id, "observed_at_utc": None}

    def stop(status, reason):
        report.update(terminal_status=status, reason=reason)
        return report

    oslo = ZoneInfo("Europe/Oslo")
    if not isinstance(index, dict):
        return stop("MISSING_PROVIDER_INPUT", "COLLECTOR_INDEX_UNAVAILABLE")
    if (now.utcoffset() is None or now.astimezone(oslo).date().isoformat() != day
            or index.get("date_oslo") != day or index.get("run_id") != run_id):
        return stop("BLOCKED", "COLLECTOR_FEED_DATE_OR_RUN_MISMATCH")
    try:
        observed = datetime.fromisoformat(index["snapshot_observed_utc"])
    except (KeyError, TypeError, ValueError):
        return stop("BLOCKED", "COLLECTOR_CLOCK_INVALID")
    if observed.utcoffset() is None or observed > now:
        return stop("BLOCKED", "COLLECTOR_CLOCK_INVALID")
    if now - observed > timedelta(minutes=30):
        return stop("STALE_SOURCE", "COLLECTOR_ARCHIVE_STALE_OR_WRONG_DAY")
    report["observed_at_utc"] = observed.astimezone(UTC).isoformat()
    queue = index.get("race_queue")
    if not isinstance(queue, list):
        return stop("MISSING_PROVIDER_INPUT", "COLLECTOR_QUEUE_UNAVAILABLE")
    qa = index.get("schedule_qa")
    report["coverage_complete"] = (
        isinstance(qa, dict) and qa.get("completeness_certified") is True
        and type(index.get("race_count")) is int and index["race_count"] == len(queue)
    )
    if not queue:
        if report["coverage_complete"]:
            return stop("NO_PLANNED_RACES", "COLLECTOR_VERIFIED_EMPTY_DAY")
        return stop("BLOCKED", "COLLECTOR_EMPTY_QUEUE_NOT_CERTIFIED")
    seen = set()
    for row in queue:
        try:
            meeting, number = row["meeting_id"], row["race_number"]
            local_start = datetime.fromisoformat(f"{day}T{row['start_local']}")
            if (not isinstance(meeting, str) or not meeting.endswith("_" + day)
                    or ":" in meeting or type(number) is not int or number < 1
                    or local_start.tzinfo is not None
                    or type(row.get("source_ready_snapshot")) is not bool):
                raise ValueError("invalid entry")
            race_id = f"RIKSTOTO:{meeting}:{number}"
            if race_id in seen:
                raise ValueError("duplicate entry")
            seen.add(race_id)
        except (KeyError, TypeError, ValueError):
            report.update(scope=[], records=[], coverage_complete=False)
            return stop("INCOMPLETE_OR_AMBIGUOUS_FIELD", "COLLECTOR_QUEUE_IDENTITY_INVALID")
        cutoff = local_start.replace(tzinfo=oslo).astimezone(UTC) - timedelta(minutes=4)
        if now >= cutoff:
            status = "NO_REMAINING_BEFORE_CUTOFF"
        elif row["source_ready_snapshot"] is True:
            status = "SOURCE_READY"
            report["scope"].append(race_id)
        else:
            status = "INCOMPLETE_OR_AMBIGUOUS_FIELD"
        report["records"].append({"race_id": race_id, "terminal_status": status,
                                  "cutoff_utc": cutoff.isoformat(), "bet_authority": False})
    if report["scope"]:
        return stop("SOURCE_READY", "COLLECTOR_SNAPSHOT_SCOPE_ONLY")
    if all(r["terminal_status"] == "NO_REMAINING_BEFORE_CUTOFF" for r in report["records"]):
        return stop("NO_REMAINING_BEFORE_CUTOFF", "COLLECTOR_OBSERVED_QUEUE_EXPIRED")
    return stop("INCOMPLETE_OR_AMBIGUOUS_FIELD", "COLLECTOR_NO_UNAMBIGUOUS_UPCOMING_SOURCE_READY_RACES")


def scheduled_collector_scope(index: dict, *, day: str, run_id: str, now: datetime) -> list[str]:
    """Compatibility wrapper: only nonempty source-ready scopes are importable."""
    report = classify_collector_scope(index, day=day, run_id=run_id, now=now)
    if not report["scope"]:
        raise ValueError(report["reason"])
    return report["scope"]


def finalize_collector_terminals(report: dict, *, source: dict, model: dict | None) -> dict:
    """Join exact selected IDs to existing importer and model gate results for audit only."""
    selected = set(report["scope"])
    records = report["records"]
    source_rows = source["records"]
    by_source = {r["race_id"]: r for r in source_rows}
    model_rows = model["records"] if model is not None else []
    by_model = {r["race_id"]: r for r in model_rows}
    if (not selected or len(selected) != len(report["scope"])
            or len({r["race_id"] for r in records}) != len(records)
            or {r["race_id"] for r in records if r["terminal_status"] == "SOURCE_READY"}
            != selected or set(by_source) != selected or len(by_source) != len(source_rows)
            or (model is not None and (set(by_model) != selected
                                        or len(by_model) != len(model_rows)))):
        raise ValueError("COLLECTOR_TERMINAL_READBACK_SCOPE_MISMATCH")
    final = []
    for row in records:
        item = dict(row)
        race_id = item["race_id"]
        if race_id in selected:
            src = by_source[race_id]
            mod = by_model.get(race_id)
            item["source_status"] = src["status"]
            item["source_ready"] = src.get("source_ready") is True
            item["model_ready"] = False
            item["blockers"] = list(src.get("blockers", []))
            if src.get("source_ready") is not True:
                item["terminal_status"] = "BLOCKED"
            elif mod is not None:
                item["blockers"] = list(mod.get("reasons", []))
                if (mod.get("model_ready") is True and mod.get("source_ready") is True
                        and mod.get("model_run_id") and mod.get("p_win")):
                    item.update(terminal_status="MODEL_READY", model_ready=True)
                else:
                    item["model_terminal_status"] = "BLOCKED"
            item["bet_authority"] = False
        final.append(item)
    statuses = {r["terminal_status"] for r in final if r["race_id"] in selected}
    status = ("MODEL_READY" if statuses == {"MODEL_READY"} else
              "SOURCE_READY" if statuses & {"SOURCE_READY", "MODEL_READY"} else "BLOCKED")
    return dict(report, records=final, terminal_status=status, reason="COLLECTOR_GATE_READBACK")
