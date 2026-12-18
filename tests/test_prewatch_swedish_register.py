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
