import json
from datetime import UTC, datetime
from hashlib import sha256

import pytest

from hbi.prewatch_swedish_register import review_swedish_field


def run_case(*, st_id="123", observed="2026-12-18T16:00:00Z", scratched=False, uri=None):
    day = "2026-12-18"
    race = {"race_date": day, "race_no": 6, "track": "Kalmar"}
    roster = [{"startNumber": 1, "horseName": "Test Horse", "isScratched": False}]
    program = [{"program_number": 1, "name": "Test Horse",
                    "identity_text": "5-års brun v e Sire - Dam e Grandsire"}]
    atg_url = f"https://www.atg.se/services/racinginfo/v1/api/games/vinnare_{day}_19_6"
    profile_url = "https://www.breedly.com/horse/test-horse"
    horse = {"id": 123, "name": "Test Horse", "age": 5, "sex": "gelding",
                 "pedigree": {"father": {"name": "Sire"}, "mother": {"name": "Dam"}}}
    profile = {
        "__typename": "Horse", "uid": "H:456", "horseId": 456, "slug": "test-horse",
        "stId": st_id, "registration": "21-1234", "bornCountry": "SE",
        "bornYear": 2021, "gender": "g", "horseDisplayName": "Test Horse",
        "fatherName": "Sire", "motherName": "Dam",
    }
    atg = {"races": [{"id": f"{day}_19_6", "date": day, "number": 6, "sport": "trot",
                           "track": {"countryCode": "SE", "name": "Kalmar", "id": 19},
                           "starts": [{"number": 1, "horse": horse, "scratched": scratched}]}]}
    source = {
        atg_url: json.dumps(atg).encode(),
        profile_url: (json.dumps(profile, separators=(",", ":"))
                      + "https://sportapp.travsport.se/sportinfo/horse/ts123/pedigree").encode(),
    }

    def load(url):
        raw = source[url]
        return {"status": 200, "url": url, "final_url": url, "bytes": len(raw),
                    "sha256": sha256(raw).hexdigest(), "observed_at": observed}, raw

    return review_swedish_field(
        roster, program, race, {"atg_url": uri or atg_url, "profiles": {"1": "test-horse"}},
        load, cutoff=datetime(2026, 12, 18, 16, 30, tzinfo=UTC),
    )


def test_register_binding_preserves_history_gate():
    (runner,) = run_case()
    assert runner["registration"] == "21-1234"
    assert runner["atg_horse_id"] == 123
    assert runner["blocker"] == "SE_QUALIFIED_HISTORY_REQUIRED"
    assert runner["actual_starts"] == []


@pytest.mark.parametrize(("changes", "error"), [
    ({"st_id": "987"}, "SE_REGISTER_BINDING_CONFLICT"),
    ({"observed": "2026-12-18T16:30:00Z"}, "SE_ORIGINAL_NOT_BEFORE_CUTOFF"),
    ({"scratched": True}, "SE_ROSTER_CONFLICT"),
    ({"uri": "https://example.org/race"}, "SE_ATG_URL_CONFLICT"),
])
def test_register_ignores_unsafe_or_conflicting_evidence(changes, error):
    with pytest.raises(ValueError, match=error):
        run_case(**changes)


def _history_case(mutator, missing=False):
    from hbi.prewatch_swedish_register import _review_history

    horse = {
        "id": 123, "name": "Test Horse",
        "pedigree": {"father": {"name": "Sire"}, "mother": {"name": "Dam"}},
        "results": {"records": []},
    }
    printed = []
    originals = {}
    for n in range(5, 0, -1):
        day = f"2026-12-0{n}"
        rid = f"{day}_19_2"
        track = {"countryCode": "SE", "name": "Kalmar", "id": 19, "sportSystemCode": "KR"}
        time = {"minutes": 1, "seconds": 14, "tenths": 1}
        record = {
            "race": {"id": rid, "number": 2, "sport": "trot", "type": "regular", "startMethod": "auto"},
            "track": track, "date": day, "place": "3", "kmTime": time, "link": True,
            "start": {"distance": 2140},
        }
        horse["results"]["records"].append(record)
        printed.append({"date": day, "race_number": 2, "raw_text": f"Tes Kr 0{n}.12.26-2|1 3"})
        runner = {"number": 1, "horse": {k: horse[k] for k in ("id", "name", "pedigree")},
                  "distance": 2140, "result": {"place": 3, "kmTime": time}}
        originals[rid] = {"races": [{
            "id": rid, "date": day, "number": 2, "sport": "trot", "track": track,
            "startMethod": "auto", "status": "results", "starts": [runner],
        }]}
    mutator(horse["results"]["records"], originals)

    def load(uri):
        rid = uri.rsplit("_", 3)[-3:]
        if missing:
            raise FileNotFoundError("source")
        raw = json.dumps(originals["_".join(rid)]).encode()
        return {"status": 200, "url": uri, "final_url": uri, "bytes": len(raw),
                "sha256": sha256(raw).hexdigest(), "observed_at": "2026-12-18T16:00:00Z"}, raw

    return _review_history(
        horse, printed, {"race_id": "RIKSTOTO:S1_NR_2026-12-18:6", "race_date": "2026-12-18"},
        1, {"registry_source": {"sha256": "a" * 64}}, {"sha256": "b" * 64}, load,
        datetime(2026, 12, 18, 16, 30, tzinfo=UTC), "c" * 64,
    )


def test_swedish_history_requires_five_original_results():
    dates = [r["date"] for r in _history_case(lambda *_: None)]
    assert dates == [f"2026-12-0{n}" for n in range(5, 0, -1)]


def test_swedish_history_missing_original_is_rejected():
    with pytest.raises(FileNotFoundError):
        _history_case(lambda *_: None, missing=True)


@pytest.mark.parametrize(("mutation", "error"), [
    (lambda records, _: records.reverse(), "SE_HISTORY_ORDER_OR_COVERAGE_UNVERIFIED"),
    (lambda records, _: records[0]["race"].update(sport="monté"), "SE_HISTORY_RACE_TYPE_OR_ID_UNQUALIFIED"),
    (lambda records, _: records[0]["race"].update(type="qualifier"), "SE_HISTORY_RACE_TYPE_OR_ID_UNQUALIFIED"),
    (lambda records, _: records[0].update(scratched=True), "SE_HISTORY_START_NOT_CONFIRMED"),
    (lambda _, sources: next(iter(sources.values()))["races"][0]["starts"][0]["horse"].update(id=456),
     "ATG_STABLE_IDENTITY_NOT_VERIFIED"),
    (lambda _, sources: next(iter(sources.values()))["races"][0]["starts"][0].update(scratched=True),
     "SE_HISTORY_START_NOT_CONFIRMED"),
])
def test_swedish_history_rejects_ineligible_or_conflicting_results(mutation, error):
    with pytest.raises(ValueError, match=error):
        _history_case(mutation)
