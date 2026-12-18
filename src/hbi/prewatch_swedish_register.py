"""Verify Swedish register identities for an exact Pre-Watch full field."""
from __future__ import annotations

import json
import re
from datetime import datetime

from .history_source_verification import checked_source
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


def review_swedish_field(roster, program, race, evidence, load, *, cutoff):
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
