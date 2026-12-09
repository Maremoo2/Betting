"""Read-only Bjerke race 6 replay against current official DNT profiles."""
import argparse
import html
import json
import re
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from hbi.cloud_run002_import import OriginalArchive, prepare_source
from hbi.history_source_verification import inspect_dnt_profile_history
from hbi.prewatch004_pack import build_race_pack, digest
from hbi.program_history_probe import MAX_BYTES
from hbi.provider_capability import name_key

DAY = "2026-12-08"
RACE = f"RIKSTOTO:BJ_NR_{DAY}:6"
PROFILE = "https://www.travsport.no/sportsbasen/sportssok/horse/"
ARCHIVE_SHA = "6ed6e020122354315c2dace85661ab407eb720d46d2c06a9619c23c96af32dcc"
CHECKSUM_SHA = "f035e232bcf9a7897f0b487e703ba65cc04203677f1f070fe35973f43a8643fe"
TRACKS = {
    "B": "bjerke-travbane", "BI": "biri-travbane",
    "J": "jarlsberg-travbane", "K": "klosterskogen-travbane", "M": "momarken-travbane",
    "OA": "varig-orkla-arena", "ST": "sorlandets-travpark",
}
FOREIGN_TRACK_NAMES = {"BE": "Bergsåker", "FÆ": "Färjestad", "RO": "Romme", "ÅR": "Årjäng"}


def collector_field(archive, checksum):
    if digest(checksum.read_bytes()) != CHECKSUM_SHA:
        raise ValueError("COLLECTOR_CHECKSUM_PIN_MISMATCH")
    receipt, (item,) = prepare_source(archive, checksum, date_oslo=DAY, race_ids=[RACE])
    if receipt["archive_sha256"] != ARCHIVE_SHA:
        raise ValueError("COLLECTOR_ARCHIVE_PIN_MISMATCH")
    source = OriginalArchive(archive)
    root = f"{source.prefix}meetings/{item.meeting_id}"
    raw_starts = source.read(f"{root}/starts.raw.json")
    parsed = source.read(f"{root}/structured_program.json")
    if (digest(raw_starts) != item.payload["starts_original_sha256"]
            or digest(parsed) != item.payload["structured_program_sha256"]):
        raise ValueError("COLLECTOR_MEMBER_BINDING_CONFLICT")
    document, = (row for row in json.loads(parsed)["races"] if row["race"]["race_number"] == 6)
    pack = build_race_pack(receipt, item, document)
    registrations = {str(row["startNumber"]): row["horseRegistrationNumber"]
                     for row in json.loads(raw_starts)["result"]["6"]}
    entrants = {str(row["program_number"]): row for row in document["entrants"]}
    report_rows = []
    for row in pack["runners"]:
        if row["scratched"]:
            continue
        selection = row["selection_id"]
        registration = registrations[selection]
        if not re.fullmatch(r"578[0-9]{12}", registration):
            raise ValueError("COLLECTOR_INVALID_NORWEGIAN_REGISTRATION")
        starts = []
        for start in entrants[selection]["past_starts"]:
            day = date.fromisoformat(start["date"])
            race = start["race_number"]
            raw = start["raw_text"]
            track = re.search(rf"\s(\S+)\s+{day:%d\.%m\.%y}-{race}\|", raw)
            if day.isoformat() >= DAY or type(race) is not int or race < 1 or not track:
                raise ValueError("COLLECTOR_INVALID_HISTORY_REFERENCE")
            starts.append({"date": day.isoformat(), "race_number": race,
                           "track_code": track[1], "collector_row_sha256": digest(raw.encode())})
        keys = {(s["date"], s["race_number"], s["track_code"]) for s in starts}
        if len(starts) != 5 or len(keys) != 5:
            raise ValueError("COLLECTOR_EXPECTED_FIVE_DISTINCT_STARTS")
        report_rows.append({"selection": selection, "horse": row["horse_name"],
                            "registration": registration, "starts": starts})
    if len({row["registration"] for row in report_rows}) != 11 or pack["active_count"] != 11:
        raise ValueError("COLLECTOR_EXPECTED_ELEVEN_DISTINCT_ACTIVE_HORSES")
    return pack["source"], report_rows


def compare_profile(source, runner):
    meta, raw = source
    observed = datetime.fromisoformat(meta["observed_at"])
    if observed.date().isoformat() <= DAY:
        raise ValueError("RETROSPECTIVE_CAPTURE_NOT_AFTER_RACE_DAY")
    # This later boundary checks the capture clock only. DAY filters event dates.
    profile = inspect_dnt_profile_history(
        source, registration=runner["registration"], target_date=DAY,
        cutoff=observed + timedelta(seconds=1),
    )
    headings = re.findall(r'<h1 class="m-t-0">\s*([^<]+?)\s*\([^()<]+\)\s*</h1>', raw.decode())
    if len(headings) != 1 or name_key(html.unescape(headings[0])) != name_key(runner["horse"]):
        raise ValueError("DNT_PROFILE_HORSE_NAME_CONFLICT")
    runner["identity_status"] = "DNT_PROFILE_UELN_AND_NAME_MATCH"
    runner["unbound_profile_rows"] = len(profile["unbound_rows"])
    runner["same_day_or_later_excluded"] = len(profile["current_or_future_excluded"])
    rows = profile["prior_race_excerpts"]
    for start in runner["starts"]:
        track = TRACKS.get(start["track_code"])
        matches = [
            entry for entry in rows
            if (entry["date"], entry["race_number"]) == (start["date"], start["race_number"])
            and urlsplit(entry["official_race_uri"]).path.split("/")[2] == track
        ]
        start["status"] = "DNT_PROFILE_ROW_MATCH" if len(matches) == 1 else "UNRESOLVED"
        if len(matches) == 1:
            start["official_profile_excerpt"] = matches[0]
            continue
        foreign_track = FOREIGN_TRACK_NAMES.get(start["track_code"])
        if foreign_track is None:
            continue
        display_date = date.fromisoformat(start["date"]).strftime("%d.%m.%Y")
        unbound = [
            row for row in profile["unbound_rows"]
            if row["raw_cells"][1:4] == [foreign_track, display_date, f'{start["race_number"]:02d}']
        ]
        if len(unbound) == 1:
            start["status"] = "UNBOUND_FOREIGN_PROFILE_ROW"
            start["unbound_profile_row_sha256"] = unbound[0]["row_sha256"]


def run(archive, checksum, output):
    collector, runners = collector_field(archive, checksum)
    output.mkdir(parents=True, exist_ok=False)
    for runner in runners:
        url = PROFILE + runner["registration"]
        runner["identity_status"] = "UNRESOLVED"
        for start in runner["starts"]:
            start["status"] = "UNRESOLVED"
        try:
            path = output / f'{runner["registration"]}.html'
            result = subprocess.run(
                ["curl", "--silent", "--show-error", "--max-time", "12", "--max-filesize",
                 str(MAX_BYTES), "--output", str(path), "--write-out", "%{http_code}", url],
                capture_output=True, check=False, text=True,
            )
            status = int(result.stdout or "0")
            if result.returncode or status != 200:
                path.unlink(missing_ok=True)
                raise ValueError(f"DNT_PROFILE_HTTP_{status}_CURL_{result.returncode}")
            raw = path.read_bytes()
            meta = {"url": url, "final_url": url, "status": status,
                    "observed_at": datetime.now(UTC).isoformat(), "sha256": digest(raw),
                    "bytes": len(raw)}
            runner["dnt_source"] = meta
            compare_profile((meta, raw), runner)
        except (OSError, ValueError) as exc:
            runner["blocker"] = str(exc)
    identities = sum(row["identity_status"] == "DNT_PROFILE_UELN_AND_NAME_MATCH" for row in runners)
    starts = sum(start["status"] == "DNT_PROFILE_ROW_MATCH"
                 for row in runners for start in row["starts"])
    unbound = sum(start["status"] == "UNBOUND_FOREIGN_PROFILE_ROW"
                  for row in runners for start in row["starts"])
    summary = {"race_id": RACE, "collector": collector, "active_horses": 11,
               "candidate_starts": 55, "identity_matches": identities, "profile_row_matches": starts,
               "unbound_foreign_profile_rows": unbound,
               "terminal_status": "PROFILE_CORROBORATED" if (identities, starts) == (11, 55)
               else "BLOCKED_INCOMPLETE_PROFILE_CORROBORATION",
               "official_result_pages_verified": 0, "last_five_actual_starts_certified": False,
               "pit_certified": False, "bet_authorized": False, "model_ready": False}
    (output / "report.json").write_text(
        json.dumps({**summary, "runners": runners}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, sort_keys=True))
    return summary["terminal_status"] == "PROFILE_CORROBORATED"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("checksum", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    raise SystemExit(0 if run(args.archive, args.checksum, args.output) else 1)
