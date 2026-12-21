"""Read back Norwegian history and Swedish register history from original HTTP captures.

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

# Restrict positive untimed review to the exact independently captured ordinary
# race. Other untimed rows retain review-required evidence.
FORUS_UNTIMED_URI = "https://www.travsport.no/travbaner/forus-travbane/results/2026-11-17#race-2"
FORUS_PARTICIPATION_URI = "https://www.rikstoto.no/api/results/raceDays/FO_NR_2026-11-17/2/completeresults"
FORUS_PARTICIPATION_SHA = "b153b0ca54ad95503e1d67d01c5e9bcb4f34bced01b75bd8075fa2b22a344f45"
FORUS_PARTICIPATION_OBSERVED = datetime.fromisoformat("2026-12-12T09:40:22.9604739Z")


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


def _untimed_participation(row, method, intro, registration, name, cutoff, load):
    # DNT's result marker by itself also occurs in trial and qualification races.
    if (row["official_race_uri"] != FORUS_UNTIMED_URI or method != "AUTO"
            or re.search(r"Prøveløp|Mønstringsløp|Monté", intro, re.IGNORECASE)):
        return None
    try:
        meta, raw = checked_source(load(FORUS_PARTICIPATION_URI))
    except (FileNotFoundError, KeyError):
        return None
    if (meta["url"] != FORUS_PARTICIPATION_URI or meta.get("final_url") != FORUS_PARTICIPATION_URI
            or meta["sha256"] != FORUS_PARTICIPATION_SHA
            or datetime.fromisoformat(meta["observed_at"]) != FORUS_PARTICIPATION_OBSERVED
            or FORUS_PARTICIPATION_OBSERVED >= cutoff):
        raise ValueError("DNT_UNTIMED_PARTICIPATION_ORIGINAL_CONFLICT")
    payload = json.loads(raw)
    result = payload["result"]
    if (payload["success"] is not True or result.get("isComplete") is not True
            or result["startMethod"] != "A"
            or result["startTime"][:10] != row["date"]):
        raise ValueError("DNT_UNTIMED_PARTICIPATION_RACE_CONFLICT")
    number = int(row["historical_program_number_raw"])
    match = [r for r in result["results"] if r.get("startNumber") == number
             or r.get("horseRegistrationNumber") == registration]
    if len(match) != 1:
        raise ValueError("DNT_UNTIMED_PARTICIPATION_FIELD_CONFLICT")
    member = match[0]
    if (member["startNumber"] != number or member["horseRegistrationNumber"] != registration
            or name_key(member["horseName"]) != name_key(name)
            or type(member["place"]) is not int or member["place"] <= 0
            or str(member["place"]) != row["placing_raw"]
            or member["distance"] != int(row["distance_raw"].split("/")[-1])
            or "".join(member["kmTime"].split()) != "".join(row["km_time_raw"].split())):
        raise ValueError("DNT_UNTIMED_PARTICIPATION_RUNNER_CONFLICT")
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
              "actual_starts": [], "excluded_scratches": [], "excluded_trials": [],
              "unbound_profile_rows": profile["unbound_rows"], "blocker": None}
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
        cells, method, intro = dnt_result_row(raw.decode("utf-8"), registration, row["race_number"], name)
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
        matches_raw = (int(cells[3]) == int(row["distance_raw"].split("/")[-1])
                       and official_time == "".join(row["km_time_raw"].split()))
        if cells[0] in {"B", "N"} and re.search(r"\bMønstringsløp\b", intro, re.IGNORECASE):
            if not matches_raw:
                raise ValueError("DNT_RESULT_PROFILE_CONFLICT")
            evidence.update(result_status="EXCLUDED_EXHIBITION", performance_qualified=False)
            report["excluded_trials"].append(evidence)
            continue
        if cells[0] == "Tid ikke tatt":
            evidence.update(placing=None, km_time=None, official_status=cells[0],
                            official_km_time_raw=cells[5], race_context=intro,
                            km_time_status="NOT_REPORTED")
            participation = None
            blocker = "DNT_MISSING_TIME_PARTICIPATION_REVIEW_REQUIRED"
            if not matches_raw or official_time not in {"nc", "nca", "ncg", "ncag"}:
                blocker = "DNT_MISSING_TIME_PROFILE_CONFLICT"
            elif row["placing_raw"].isdigit() and int(row["placing_raw"]) > 0:
                participation = _untimed_participation(
                    row, method, intro, registration, name, cutoff, load,
                )
            if participation is None:
                report["missing_time_result"] = dict(evidence, participation_status="REVIEW_REQUIRED")
                report["blocker"] = blocker
                return report
            evidence.update(result_status="UNTIMED_START", participation_source=participation,
                            rikstoto_result=participation)
        else:
            known_result = cells[0].isdigit() or cells[0] in {"Disk. galopp", "Brutt løp"}
            placing_matches = (cells[0] == row["placing_raw"] or
                               (row["placing_raw"], cells[0]) in {
                                   ("-", "0"), ("-", "Disk. galopp"), ("-", "Brutt løp"),
                               })
            if not (matches_raw and official_time and known_result and placing_matches):
                raise ValueError("DNT_RESULT_PROFILE_CONFLICT")
        report["actual_starts"].append(evidence)
        if len(report["actual_starts"]) == 5:
            return report
    report["blocker"] = (
        "INDEPENDENT_UNBOUND_HISTORY_REVIEW_REQUIRED" if unbound
        else "INDEPENDENT_SHORT_HISTORY_REVIEW_REQUIRED"
    )
    return report

def review_bridge(bridge, race_id, load, *, clock, swedish_evidence=None):
    """Verify the selected original and aggregate results without granting authority."""
    from datetime import timedelta

    from .cloud_run002_import import OriginalArchive, prepare_source
    from .prewatch_collector import verify_publication

    provider, meeting, number = race_id.split(":")
    day = meeting[-10:]
    if provider != "RIKSTOTO" or not re.fullmatch(r"[A-Z0-9]+_NR_\d{4}-\d{2}-\d{2}", meeting):
        raise ValueError("RIKSTOTO_RACE_ID_REQUIRED")
    archive, checksum, scope = verify_publication(bridge, day, clock=clock)
    if race_id not in scope["scope"]:
        raise ValueError(scope["reason"])
    _, (race,) = prepare_source(archive, checksum, date_oslo=day, race_ids=[race_id])
    country = race.card.race["country"]
    if country != "NO" and (country != "SE" or swedish_evidence is None):
        raise ValueError("SE_REGISTER_EVIDENCE_REQUIRED")
    cutoff = datetime.fromisoformat(race.card.race["start_time_utc"]) - timedelta(minutes=4)
    source = OriginalArchive(archive)
    try:
        raw = source.read(f"{source.prefix}meetings/{meeting}/starts.raw.json")
        structured = (source.read(f"{source.prefix}meetings/{meeting}/structured_program.json")
                      if country == "SE" else None)
    finally:
        source.zipped.close()
    if hashlib.sha256(raw).hexdigest() != race.payload["starts_original_sha256"]:
        raise ValueError("COLLECTOR_STARTS_HASH_CONFLICT")
    roster = json.loads(raw)["result"][number]
    ids = [row["horseRegistrationNumber"] for row in roster]
    active = [row for row in roster if row["isScratched"] is False]
    if not active or len(set(ids)) != len(ids):
        raise ValueError("COLLECTOR_REGISTRATION_CONFLICT")

    if country == "SE":
        from .prewatch_swedish_register import review_swedish_field

        if hashlib.sha256(structured).hexdigest() != race.payload["structured_program_sha256"]:
            raise ValueError("COLLECTOR_STRUCTURED_HASH_CONFLICT")
        (program,) = (part["entrants"] for part in json.loads(structured)["races"]
                      if part["race"]["race_number"] == int(number))
        reports = review_swedish_field(roster, program, race.card.race, swedish_evidence, load,
                                       cutoff=cutoff, pdf_sha256=race.payload["program_pdf_original_sha256"])
        if clock() >= cutoff:
            raise ValueError("SE_REVIEW_NOT_BEFORE_CUTOFF")
    else:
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
    from datetime import UTC
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bridge", type=Path, help="Downloaded authenticated Collector fallback")
    parser.add_argument("race_id")
    parser.add_argument("sources", type=Path, help="Local profile and result bodies with receipts")
    parser.add_argument("output", type=Path)
    parser.add_argument("--swedish-evidence", type=Path, help="ATG URL and register profile slugs by program number")
    args = parser.parse_args()

    def load(uri):
        if uri.startswith(("https://www.atg.se/", "https://www.breedly.com/")):
            path = args.sources / source_key(uri)
            return json.loads(path.with_suffix(".json").read_bytes()), path.with_suffix(".body").read_bytes()
        if uri == FORUS_PARTICIPATION_URI:
            original = args.sources / "forus-2026-11-17-r2-rikstoto.body"
            receipt = args.sources / "forus-2026-11-17-r2-rikstoto.receipt.json"
            meta = json.loads(receipt.read_bytes())
            raw = original.read_bytes()
            return meta, raw
        if "/sportssok/horse/" in uri:
            path = args.sources / (uri.rsplit("/", 1)[1] + ".html")
        else:
            path = args.sources / "results" / (source_key(uri) + ".html")
        return json.loads(path.with_suffix(".json").read_bytes()), path.read_bytes()

    evidence = json.loads(args.swedish_evidence.read_bytes()) if args.swedish_evidence else None
    report = review_bridge(args.bridge, args.race_id, load, clock=lambda: datetime.now(UTC),
                           swedish_evidence=evidence)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    return 0 if report["history_review_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
