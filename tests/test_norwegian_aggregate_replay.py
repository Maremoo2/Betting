"""Isolated Norwegian aggregate source and estimator contract."""
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hbi.norwegian_aggregate_replay import _project, replay, verify_program


def fixture():
    roster = [
        {"startNumber": n, "horseName": f"Horse {n}",
         "horseRegistrationNumber": f"57800102023500{n}", "isScratched": False}
        for n in (1, 2)
    ]
    packet = {"key": "BT_NR_2026-11-29", "number": 1,
              "race_id": "RIKSTOTO:BT_NR_2026-11-29:1",
              "start_at": "2026-11-29T17:15:00+00:00", "roster": roster,
              "pdf_context": {"distance_m": 2100, "start_method": "Auto"}}
    aggregates = {
        1: {"starts": 7, "wins": 1, "seconds": 1, "thirds": 1,
            "earnings": 48000, "section": "Tot: 7-1-1-1"},
        2: {"starts": 12, "wins": 4, "seconds": 1, "thirds": 2,
            "earnings": 120000, "section": "Tot: 12-4-1-2"},
    }
    starts = []
    for r in roster:
        a = aggregates[r["startNumber"]]
        starts.append({**r, "totalEarnings": a["earnings"] * 100,
            "horseAnnualStatistics": {"total": {
                "year": 0, "numberOfStarts": a["starts"], "numberOfFirstPlaces": a["wins"],
                "numberOfSecondPlaces": a["seconds"], "numberOfThirdPlaces": a["thirds"],
                "totalEarnings": a["earnings"]}}})
    raw = {"success": True, "result": [{"raceKey": packet["key"] + "#1",
            "raceNumber": 1, "raceForm": "Harness", "distance": 2100,
            "startMethod": "Auto", "isMonte": False, "starts": starts}]}
    return packet, aggregates, raw


def test_full_field_reuses_frozen_estimators():
    packet, aggregates, raw = fixture()
    verify_program(json.dumps(raw).encode(), packet, aggregates)
    result = _project(packet, aggregates, datetime(2026, 11, 29, 6, 20, tzinfo=UTC),
                      "https://www.rikstoto.no/test")
    assert result["active_runners"] == 2
    assert sum(result["champion"].values()) == pytest.approx(1)
    assert sum(result["core"].values()) == pytest.approx(1)


@pytest.mark.parametrize("mutation", [
    "identity", "missing", "counts", "earnings", "distance", "method", "monte", "scratch",
])
def test_program_conflicts_fail_closed(mutation):
    packet, aggregates, raw = fixture()
    rows = raw["result"][0]["starts"]
    if mutation == "identity":
        rows[0]["horseRegistrationNumber"] = "TMP123"
    elif mutation == "missing":
        rows.pop()
    elif mutation == "counts":
        rows[0]["horseAnnualStatistics"]["total"]["numberOfStarts"] += 1
    elif mutation == "earnings":
        rows[0]["totalEarnings"] //= 100
    elif mutation == "distance":
        raw["result"][0]["distance"] = 2300
    elif mutation == "method":
        raw["result"][0]["startMethod"] = "Volt"
    elif mutation == "monte":
        raw["result"][0]["isMonte"] = True
    else:
        rows[0]["isScratched"] = True
    with pytest.raises(ValueError):
        verify_program(json.dumps(raw).encode(), packet, aggregates)


def test_temporary_registration_and_incomplete_projection_fail_closed():
    packet, aggregates, _ = fixture()
    stamp = datetime(2026, 11, 29, 6, 20, tzinfo=UTC)
    packet["roster"][0]["horseRegistrationNumber"] = "TMP123"
    with pytest.raises(ValueError, match="NATIVE_REGISTRATION_UNRESOLVED"):
        _project(packet, aggregates, stamp, "source")
    packet["roster"][0]["horseRegistrationNumber"] = "578001020235001"
    del aggregates[1]
    with pytest.raises(ValueError, match="AGGREGATE_FIELD_INCOMPLETE"):
        _project(packet, aggregates, stamp, "source")


def test_authentic_nov21_collector_archive_through_frozen_estimators():
    """Use the already approved CI source cache; no new source dependency."""
    cache = os.environ.get("CI_ORIGINAL_CACHE")
    if not cache:
        pytest.skip("Approved original CI cache not available locally")
    path = Path(cache) / "14695542768.zip"
    assert path.is_file()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "ddb07503641d88aec4f90ef263f0fdf322c8a8ed852c8ee28d8fec19e49ceff4"
    )
    result = replay(path, "RIKSTOTO:OR_NR_2026-11-21:1")
    assert result["status"] == "ISOLATED_REPLAY_NOT_ADMITTED"
    assert result["source_quality"] == "SAME_PROVIDER_PDF_JSON_CONCORDANT"
    assert result["active_runners"] == 11
    assert "7" not in result["champion"]
    assert set(result["champion"]) == set(result["core"])
    assert sum(result["champion"].values()) == pytest.approx(1)
    assert sum(result["core"].values()) == pytest.approx(1)
    assert result["champion"]["6"] == pytest.approx(0.295542830225428)
    assert result["core"]["6"] == pytest.approx(0.3987629444416055)
    for flag in ("pit_certified", "model_input_approved", "prospective_prediction",
                 "bet_authority", "independent_registry_attested"):
        assert result[flag] is False


def test_all_pinned_norwegian_nov21_original_fields():
    cache = os.environ.get("CI_ORIGINAL_CACHE")
    if not cache:
        pytest.skip("Approved original CI cache not available locally")
    path = Path(cache) / "14695542768.zip"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "ddb07503641d88aec4f90ef263f0fdf322c8a8ed852c8ee28d8fec19e49ceff4"
    )
    accepted = []
    for meeting, count in (("OR", 9), ("HA", 8)):
        for n in range(1, count + 1):
            rid = f"RIKSTOTO:{meeting}_NR_2026-11-21:{n}"
            if meeting == "HA" and n == 3:
                with pytest.raises(ValueError, match="PDF_MONTE_NOT_HARNESS"):
                    replay(path, rid)
                continue
            result = replay(path, rid)
            assert result["source_quality"] == "SAME_PROVIDER_PDF_JSON_CONCORDANT"
            assert result["pit_certified"] is result["model_input_approved"] is False
            assert set(result["champion"]) == set(result["core"])
            assert sum(result["champion"].values()) == pytest.approx(1)
            assert sum(result["core"].values()) == pytest.approx(1)
            assert len(result["roster"]) >= result["active_runners"]
            accepted.append(result)
    assert len(accepted) == 16
    assert sum(r["active_runners"] for r in accepted) == 159


def test_original_archive_cannot_be_replayed_before_capture():
    cache = os.environ.get("CI_ORIGINAL_CACHE")
    if not cache:
        pytest.skip("Approved original CI cache not available locally")
    with pytest.raises(ValueError, match="OBSERVATION_AFTER_ASOF"):
        replay(Path(cache) / "14695542768.zip", "RIKSTOTO:OR_NR_2026-11-21:1",
               source_as_of="2026-11-21T00:00:00+00:00")
