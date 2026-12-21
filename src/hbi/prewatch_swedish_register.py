"""Verify Swedish register identities for an exact Pre-Watch full field."""
from __future__ import annotations

import json
import re
from datetime import date, datetime

from .history_source_verification import atg_review, checked_source
from .provider_capability import name_key
from .swedish_identity import biography


def _original(load, uri, cutoff):
    meta, raw = checked_source(load(uri))
    if meta["url"] != uri or meta.get("final_url") != uri:
        raise ValueError("SE_ORIGINAL_URL_CONFLICT")
    if datetime.fromisoformat(meta["observed_at"]) >= cutoff:
        raise ValueError("SE_ORIGINAL_NOT_BEFORE_CUTOFF")
    return meta, raw


def _field(rows, number):
    indexed = {row[number]: row for row in rows}
    if (not indexed or len(indexed) != len(rows)
            or any(type(key) is not int or key < 1 for key in indexed)):
        raise ValueError("SE_FIELD_NUMBER_CONFLICT")
    return indexed


def review_swedish_field(roster, program, race, evidence, load, *, cutoff, pdf_sha256=None):
    """Bind the ATG roster to Swedish Travsport register profiles via Breedly."""
    day = race["race_date"]
    number = race["race_no"]
    uri = evidence["atg_url"]
    prefix = "https://www.atg.se/services/racinginfo/v1/api/games/vinnare_"
    if not re.fullmatch(re.escape(prefix + day) + r"_\d+_" + str(number), uri):
        raise ValueError("SE_ATG_URL_CONFLICT")
    market, body = _original(load, uri, cutoff)
    (atg,) = json.loads(body)["races"]
    track = atg["track"]
    rid = f"{day}_{track['id']}_{number}"
    if (uri != prefix + rid
            or atg["id"] != rid or atg["date"] != day or atg["number"] != number
            or atg["sport"] != "trot" or track["countryCode"] != "SE"
            or name_key(track["name"]) != name_key(race["track"])):
        raise ValueError("SE_ATG_RACE_CONFLICT")
    official = _field(roster, "startNumber")
    starts = _field(atg["starts"], "number")
    entries = _field(program, "program_number")
    if set(official) != set(starts) or set(official) != set(entries):
        raise ValueError("SE_FULL_FIELD_MISMATCH")

    reports = []
    for num, row in sorted(official.items()):
        start, entry = starts[num], entries[num]
        horse = start["horse"]
        name = name_key(row["horseName"])
        if (name != name_key(horse["name"]) or name != name_key(entry["name"])
                or type(row["isScratched"]) is not bool
                or type(start.get("scratched", False)) is not bool
                or row["isScratched"] != start.get("scratched", False)):
            raise ValueError("SE_ROSTER_CONFLICT")
        if row["isScratched"]:
            continue
        horse_id = horse["id"]
        if type(horse_id) is not int or horse_id < 1:
            raise ValueError("SE_ATG_HORSE_ID_INVALID")
        pedigree = tuple(name_key(horse["pedigree"][key]["name"]) for key in ("father", "mother"))
        if biography(entry["identity_text"]) != (horse["age"], horse["sex"], *pedigree):
            raise ValueError("SE_COLLECTOR_PEDIGREE_CONFLICT")
        slug = evidence["profiles"][str(num)]
        if not re.fullmatch(r"[a-z0-9-]+", slug):
            raise ValueError("SE_PROFILE_SLUG_INVALID")
        profile_uri = f"https://www.breedly.com/horse/{slug}"
        meta, raw = _original(load, profile_uri, cutoff)
        profile = _profile(raw, slug)
        link = f"https://sportapp.travsport.se/sportinfo/horse/ts{horse_id}/pedigree"
        registration, country = profile["registration"], profile["bornCountry"]
        profile_sex = {"m": "mare", "g": "gelding", "s": "stallion"}.get(profile["gender"])
        if (str(horse_id) != profile["stId"] or link.encode() not in raw
                or name != name_key(profile["horseDisplayName"])
                or int(day[:4]) - horse["age"] != profile["bornYear"] or profile_sex != horse["sex"]
                or pedigree != tuple(name_key(profile[key]) for key in ("fatherName", "motherName"))
                or not isinstance(registration, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .-]*", registration)
                or not isinstance(country, str) or not re.fullmatch(r"[A-Z]{2}", country)):
            raise ValueError("SE_REGISTER_BINDING_CONFLICT")
        reports.append({
            "start_number": num, "horse": row["horseName"], "atg_horse_id": horse_id,
            "st_horse_id": profile["stId"], "register_country": country,
            "registration": registration, "official_profile": link,
            "registry_source": meta, "atg_source": market,
            "actual_starts": [], "blocker": "SE_QUALIFIED_HISTORY_REQUIRED",
        })
    if (not reports or len({r["atg_horse_id"] for r in reports}) != len(reports)
            or len({(r["register_country"], r["registration"]) for r in reports}) != len(reports)):
        raise ValueError("SE_REGISTER_COLLISION")
    if pdf_sha256 is not None:
        _attach_history(reports, entries, race, rid, starts, load, cutoff, pdf_sha256)
    return reports


def _profile(raw, slug):
    text = raw.decode("utf-8")
    pattern = r'\{"__typename":"Horse","uid":"[^"]+","horseId":\d+,"slug":' + re.escape(
        json.dumps(slug)
    ) + r',"stId":'
    matches = list(re.finditer(pattern, text))
    if len(matches) != 1:
        raise ValueError("SE_PROFILE_MISSING_OR_AMBIGUOUS")
    return json.JSONDecoder().raw_decode(text, matches[0].start())[0]

_RACE_API = "https://www.atg.se/services/racinginfo/v1/api/races/"
_WIN_API = "https://www.atg.se/services/racinginfo/v1/api/games/vinnare_"


def _attach_history(reports, entries, race, rid, starts, load, cutoff, pdf_sha256):
    meta, raw = _original(load, _RACE_API + rid + "/extended", cutoff)
    extended = json.loads(raw)
    if (extended["id"] != rid or extended["date"] != race["race_date"]
            or extended["number"] != race["race_no"] or extended["sport"] != "trot"
            or extended["track"]["countryCode"] != "SE"
            or name_key(extended["track"]["name"]) != name_key(race["track"])):
        raise ValueError("SE_EXTENDED_RACE_CONFLICT")
    field = _field(extended["starts"], "number")
    if set(field) != set(starts):
        raise ValueError("SE_EXTENDED_FIELD_CONFLICT")
    for runner in reports:
        num = runner["start_number"]
        try:
            horse = field[num]["horse"]
            expected = starts[num]["horse"]
            if (_identity(horse) != _identity(expected) or field[num].get("scratched", False) is not False):
                raise ValueError("SE_EXTENDED_IDENTITY_CONFLICT")
            runner["actual_starts"] = _review_history(
                horse, entries[num]["past_starts"], race, num, runner, meta, load, cutoff, pdf_sha256,
            )
            runner["blocker"] = None
        except (KeyError, TypeError, OSError, ValueError) as exc:
            runner["blocker"] = str(exc) if isinstance(exc, ValueError) else "SE_HISTORY_ORIGINAL_MISSING"


def _identity(horse):
    return (horse["id"], name_key(horse["name"]),
            tuple(name_key(horse["pedigree"][key]["name"]) for key in ("father", "mother")))


def _review_history(horse, printed, target, num, runner, profile, load, cutoff, pdf_sha256):
    records = horse["results"]["records"]
    dates = [date.fromisoformat(x["date"]) for x in records]
    if (len(records) != 5 or dates != sorted(set(dates), reverse=True)
            or any(d >= date.fromisoformat(target["race_date"]) for d in dates)):
        raise ValueError("SE_HISTORY_ORDER_OR_COVERAGE_UNVERIFIED")
    keys = [(r["date"], r["race"]["number"]) for r in records]
    printed_by_key = {(r["date"], r["race_number"]): r["raw_text"] for r in printed}
    if len(printed) != len(printed_by_key) or set(printed_by_key) != set(keys):
        raise ValueError("SE_HISTORY_PROGRAM_CONFLICT")

    actual = []
    for i, record in enumerate(records):
        day, number = keys[i]
        detail, track, start = record["race"], record["track"], record["start"]
        rid = detail["id"]
        if (track["countryCode"] != "SE" or detail["sport"] != "trot"
                or detail["type"] not in {"regular", "junior"}
                or rid != f"{day}_{track['id']}_{number}"):
            raise ValueError("SE_HISTORY_RACE_TYPE_OR_ID_UNQUALIFIED")
        if (record.get("scratched", False) is not False or record.get("oddsCode") == "str"
                or (record.get("place") is None and record.get("disqualified") is not True
                    and record.get("galloped") is not True)):
            raise ValueError("SE_HISTORY_START_NOT_CONFIRMED")
        raw_line = printed_by_key[(day, number)]
        printed_track = re.search(r"(\S+)\s+\d{2}\.\d{2}\.\d{2}-\d+\b", raw_line)
        if not printed_track:
            raise ValueError("SE_HISTORY_PROGRAM_CONFLICT")
        row = {
            "observation_id": f"{target['race_id']}:{num}:{i + 1}",
            "target_race_id": target["race_id"], "target_horse_name": horse["name"],
            "target_program_number": num, "pdf_sha256": pdf_sha256, "pdf_page": None,
            "raw_history_line": raw_line, "historical_track": printed_track[1],
            "historical_date": day, "historical_race_number": number,
        }
        if record.get("link") is True:
            source = _original(load, _WIN_API + rid, cutoff)
            proof = {"horse_id": horse["id"], "pedigree": _identity(horse)[2],
                     "registry_source": runner["registry_source"]}
            review = atg_review(row, {"country": "SE", "horse_id": horse["id"]}, source, proof)
            (official_race,) = json.loads(source[1])["races"]
            (official_start,) = (r for r in official_race["starts"] if r["horse"].get("id") == horse["id"])
            if (official_start.get("scratched", False) is not False
                    or official_start["number"] in official_race.get("result", {}).get("scratchings", [])):
                raise ValueError("SE_HISTORY_START_NOT_CONFIRMED")
            result = review["raw_official_result"]
            if (str(result.get("place")) != str(record.get("place"))
                    or any(result.get(k) != record.get(k) for k in ("kmTime", "galloped", "disqualified"))
                    or review["values"]["distance_m"] != start["distance"]
                    or review["values"]["start_method"] != _method(detail["startMethod"])):
                raise ValueError("SE_HISTORY_RESULT_CONFLICT")
        else:
            review = _non_wagering_result(record, row, horse, load, cutoff)
        review["extended_source"] = profile
        review["extended_result"] = record
        actual.append(review)
    return actual


def _method(value):
    try:
        return {"auto": "AUTO", "volte": "VOLT"}[value]
    except KeyError as exc:
        raise ValueError("SE_HISTORY_START_METHOD_UNQUALIFIED") from exc


def _non_wagering_result(record, row, horse, load, cutoff):
    """Corroborate the unlinked official result against its exact race card."""
    rid, track = record["race"]["id"], record["track"]
    placing, km = record.get("place"), record.get("kmTime")
    if (record.get("oddsCode") != "ejsp" or record["race"]["type"] != "junior"
            or not re.fullmatch(r"\d+", str(placing)) or not isinstance(km, dict)
            or set(km) != {"minutes", "seconds", "tenths"}
            or any(type(n) is not int or n < 0 for n in km.values())
            or km["seconds"] >= 60 or km["tenths"] >= 10):
        raise ValueError("SE_HISTORY_UNLINKED_RESULT_UNQUALIFIED")
    source, body = _original(load, _RACE_API + rid, cutoff)
    race = json.loads(body)
    matches = [s for s in race["starts"] if s["horse"].get("id") == horse["id"]]
    if (race["id"] != rid or race["date"] != record["date"] or race["status"] != "results"
            or race["number"] != record["race"]["number"] or race["sport"] != "trot"
            or race["track"]["id"] != track["id"] or race["track"]["countryCode"] != "SE"
            or name_key(race["track"]["name"]) != name_key(track["name"])
            or race["track"]["sportSystemCode"].casefold() != row["historical_track"].casefold()
            or race["startMethod"] != record["race"]["startMethod"] or len(matches) != 1):
        raise ValueError("SE_HISTORY_UNLINKED_RACE_CONFLICT")
    (start,) = matches
    if (_identity(start["horse"]) != _identity(horse) or start.get("scratched", False) is not False
            or start["distance"] != record["start"]["distance"]
            or start["postPosition"] != record["start"]["postPosition"]
            or start["driver"]["id"] != record["start"]["driver"]["id"]
            or start.get("result") is not None
            or start["number"] in race["result"].get("scratchings", [])):
        raise ValueError("SE_HISTORY_UNLINKED_RUNNER_CONFLICT")
    return {
        "source_binding": row, "source": source, "date": record["date"], "race_number": race["number"],
        "horse_identity": f"ATG_HORSE:{horse['id']}", "result_status": "NON_WAGERING_OFFICIAL_RESULT",
        "values": {"placing": int(placing) or "UNPLACED", "distance_m": start["distance"],
                   "start_method": _method(race["startMethod"]),
                   "km_time": km["minutes"] * 60 + km["seconds"] + km["tenths"] / 10},
    }
