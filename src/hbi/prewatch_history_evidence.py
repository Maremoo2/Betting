"""Read back Norwegian full-field history from original HTTP captures.

The caller supplies authenticated Collector bytes and profile/result receipts.
This review does not admit model inputs or certify PIT.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
from datetime import date, datetime
from urllib.parse import urldefrag

from .history_source_verification import checked_source, dnt_result_row, inspect_dnt_profile_history
from .provider_capability import name_key


def source_key(uri: str) -> str:
    return hashlib.sha256(uri.encode()).hexdigest()


def _unbound_date(row):
    """Read only a documented calendar date from the existing DNT column."""
    try:
        raw = row["raw_cells"][2]
        if not re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", raw):
            return None
        day, month, year = raw.split(".")
        return date.fromisoformat(f"{year}-{month}-{day}").isoformat()
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def _corroborate_untimed(row, intro, registration, name, cutoff, load):
    uri, _ = urldefrag(row["official_race_uri"])
    if (uri != f"https://www.travsport.no/travbaner/forus-travbane/results/{row['date']}"
            or re.search(r"\b(?:prøveløp|mønstringsløp)\b", intro, re.IGNORECASE)):
        raise ValueError("UNTIMED_RACE_SCOPE_UNVERIFIED")
    uri = ("https://www.rikstoto.no/api/results/raceDays/"
           f"FO_NR_{row['date']}/{row['race_number']}/completeresults")
    meta, raw = checked_source(load(uri))
    if (meta["url"] != uri or meta["final_url"] != uri
            or datetime.fromisoformat(meta["observed_at"]) >= cutoff):
        raise ValueError("UNTIMED_CORROBORATION_SOURCE_OR_CLOCK_CONFLICT")
    envelope = json.loads(raw)
    result = envelope.get("result") or {}
    if (envelope.get("success") is not True or result.get("isComplete") is not True
            or str(result.get("startTime"))[:10] != row["date"]):
        raise ValueError("UNTIMED_CORROBORATION_RESULT_INCOMPLETE")
    number = int(row["historical_program_number_raw"])
    matches = [r for r in result["results"] if r.get("startNumber") == number
               or r.get("horseRegistrationNumber") == registration]
    if len(matches) != 1:
        raise ValueError("UNTIMED_CORROBORATION_IDENTITY_CONFLICT")
    match = matches[0]
    if (match.get("startNumber") != number or match.get("horseRegistrationNumber") != registration
            or name_key(match.get("horseName")) != name_key(name)
            or match.get("distance") != int(row["distance_raw"].split("/")[-1])
            or "".join(str(match.get("kmTime") or "").split()) != "".join(row["km_time_raw"].split())
            or match.get("place") != int(row["placing_raw"]) or match["place"] <= 0):
        raise ValueError("UNTIMED_CORROBORATION_RESULT_CONFLICT")
    return meta


def review_horse(horse, day, cutoff, load):
    registration = horse["horseRegistrationNumber"]
    name = horse["horseName"]
    if not re.fullmatch(r"578[0-9]{12}", registration):
        raise ValueError("DNT_NORWEGIAN_UELN_REQUIRED")

    uri = "https://www.travsport.no/sportsbasen/sportssok/horse/" + registration
    profile_source = load(uri)
    profile = inspect_dnt_profile_history(
        profile_source, registration=registration, target_date=day, cutoff=cutoff,
    )
    headings = re.findall(r'<h1 class="m-t-0">\s*([^<]+?)\s*\([^()<]+\)\s*</h1>',
                          profile_source[1].decode("utf-8"))
    if len(headings) != 1 or name_key(html.unescape(headings[0])) != name_key(name):
        raise ValueError("DNT_PROFILE_HORSE_NAME_CONFLICT")

    report = {"registration": registration, "horse": name, "profile": profile_source[0],
              "actual_starts": [], "excluded_scratches": [], "excluded_trials": [], "blocker": None}
    unbound = [_unbound_date(row) for row in profile["unbound_rows"]]
    if None in unbound:
        report["blocker"] = "INDEPENDENT_UNBOUND_HISTORY_REVIEW_REQUIRED"
        return report
    latest_unbound = max(unbound, default=None)
    if profile["current_or_future_excluded"] and any(
        row["date"] == day and row["km_time_raw"] not in ("", "STR")
        for row in profile["current_or_future_excluded"]
    ):
        report["blocker"] = "SAME_DAY_PREVIOUS_START_REVIEW_REQUIRED"
        return report

    prior = profile["prior_race_excerpts"]
    days = [row["date"] for row in prior]
    for row in prior:
        if latest_unbound is not None and row["date"] <= latest_unbound:
            report["blocker"] = "INDEPENDENT_UNBOUND_HISTORY_REVIEW_REQUIRED"
            return report
        if days.count(row["date"]) > 1:
            report["blocker"] = "DNT_SAME_DATE_START_ORDER_UNVERIFIED"
            return report
        if row["race_type_raw"]:
            report["blocker"] = "DNT_RACE_TYPE_REVIEW_REQUIRED"
            return report
        uri, _ = urldefrag(row["official_race_uri"])
        meta, raw = checked_source(load(uri))
        observed = datetime.fromisoformat(meta["observed_at"])
        if meta["url"] != uri or meta["final_url"] != uri or observed >= cutoff:
            raise ValueError("DNT_RESULT_SOURCE_OR_CUTOFF_CONFLICT")
        cells, _, intro = dnt_result_row(raw.decode("utf-8"), registration, row["race_number"], name)
        if len(cells) < 6 or int(cells[1]) != int(row["historical_program_number_raw"]):
            raise ValueError("DNT_RESULT_PROGRAM_NUMBER_CONFLICT")
        evidence = {"profile_row": row, "result": meta, "placing": cells[0]}
        if row["km_time_raw"] == "STR" and cells[0] == "Strøket":
            report["excluded_scratches"].append(evidence)
            continue
        if cells[0] in {"P", "N"} and re.search(r"\bPrøveløp\b", intro):
            report["excluded_trials"].append(evidence)
            continue
        official_time = "".join(cells[5].split())
        untimed = (cells[0] == "Tid ikke tatt" and official_time in {"nca", "ncag"}
                   and row["placing_raw"].isdigit())
        known_result = cells[0].isdigit() or cells[0] in {"Disk. galopp", "Brutt løp"}
        placing_matches = (cells[0] == row["placing_raw"] or
                           (row["placing_raw"], cells[0]) in {
                               ("-", "0"), ("-", "Disk. galopp"), ("-", "Brutt løp"),
                           })
        if (int(cells[3]) != int(row["distance_raw"].split("/")[-1])
                or official_time != "".join(row["km_time_raw"].split())
                or not official_time or not (untimed or (known_result and placing_matches))):
            raise ValueError("DNT_RESULT_PROFILE_CONFLICT")
        if untimed:
            corroboration = _corroborate_untimed(row, intro, registration, name, cutoff, load)
            evidence.update(placing=None, km_time=None, result_status="UNTIMED_START",
                            km_time_status="NOT_REPORTED", rikstoto_result=corroboration)
        report["actual_starts"].append(evidence)
        if len(report["actual_starts"]) == 5:
            return report
    report["blocker"] = (
        "INDEPENDENT_UNBOUND_HISTORY_REVIEW_REQUIRED" if unbound
        else "INDEPENDENT_SHORT_HISTORY_REVIEW_REQUIRED"
    )
    return report

def review_bridge(bridge, race_id, load, *, clock):
    """Verify the selected original and aggregate results without granting authority."""
    from datetime import timedelta

    from .cloud_run002_import import OriginalArchive, prepare_source
    from .prewatch_collector import verify_publication

    provider, meeting, number = race_id.split(":")
    day = meeting[-10:]
    if provider != "RIKSTOTO" or not re.fullmatch(r"[A-Z0-9]+_NR_\d{4}-\d{2}-\d{2}", meeting):
        raise ValueError("NORWEGIAN_RIKSTOTO_RACE_ID_REQUIRED")
    archive, checksum, scope = verify_publication(bridge, day, clock=clock)
    if race_id not in scope["scope"]:
        raise ValueError(scope["reason"])
    _, (race,) = prepare_source(archive, checksum, date_oslo=day, race_ids=[race_id])
    if race.card.race["country"] != "NO":
        raise ValueError("NORWEGIAN_RACE_REQUIRED")
    cutoff = datetime.fromisoformat(race.card.race["start_time_utc"]) - timedelta(minutes=4)
    source = OriginalArchive(archive)
    try:
        raw = source.read(f"{source.prefix}meetings/{meeting}/starts.raw.json")
    finally:
        source.zipped.close()
    if hashlib.sha256(raw).hexdigest() != race.payload["starts_original_sha256"]:
        raise ValueError("COLLECTOR_STARTS_HASH_CONFLICT")
    roster = json.loads(raw)["result"][number]
    ids = [row["horseRegistrationNumber"] for row in roster]
    active = [row for row in roster if row["isScratched"] is False]
    if not active or len(set(ids)) != len(ids):
        raise ValueError("COLLECTOR_REGISTRATION_CONFLICT")

    reports = []
    for row in active:
        try:
            reports.append(review_horse(row, day, cutoff, load))
        except (KeyError, OSError, ValueError) as exc:
            reports.append({"registration": row["horseRegistrationNumber"], "horse": row["horseName"],
                            "actual_starts": [], "blocker": str(exc)})
    _, _, scope = verify_publication(bridge, day, clock=clock)
    if race_id not in scope["scope"]:
        raise ValueError(scope["reason"])
    return {"race_id": race_id, "as_of_utc": scope["freshness_checked_at_utc"],
            "cutoff_utc": cutoff.isoformat(), "collector": scope["archive_sha256"],
            "snapshot_age_seconds": scope["snapshot_age_seconds"],
            "listed": len(roster), "active": len(active), "runners": reports,
            "history_review_complete": all(row["blocker"] is None for row in reports),
            "pit_certified": False, "bet_authority": False}

def main():
    import argparse
    import json
    from datetime import UTC
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bridge", type=Path, help="Downloaded authenticated Collector fallback")
    parser.add_argument("race_id")
    parser.add_argument("sources", type=Path, help="Local profile and result bodies with receipts")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    def load(uri):
        if "/sportssok/horse/" in uri:
            path = args.sources / (uri.rsplit("/", 1)[1] + ".html")
        else:
            path = args.sources / "results" / (source_key(uri) + ".html")
        return json.loads(path.with_suffix(".json").read_bytes()), path.read_bytes()

    report = review_bridge(args.bridge, args.race_id, load, clock=lambda: datetime.now(UTC))
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    return 0 if report["history_review_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
