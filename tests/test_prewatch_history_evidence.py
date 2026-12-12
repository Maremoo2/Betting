"""Regression tests for fail-closed full-field history review."""
import hashlib
import json
from datetime import UTC, datetime

import pytest

from hbi import prewatch_history_evidence as evidence

CUTOFF = datetime(2026, 12, 12, 16, 46, tzinfo=UTC)
HORSE = {"horseName": "Grude Ulla", "horseRegistrationNumber": "578001020180640"}


def run_review(monkeypatch, results, *, unbound=()):
    rows = [
        {"date": f"2026-11-{20-i:02d}", "race_type_raw": "", "km_time_raw": km,
         "official_race_uri": f"https://www.travsport.no/results/{i}#race-1", "race_number": 1,
         "historical_program_number_raw": "1", "distance_raw": "1/2040", "placing_raw": placing}
        for i, (placing, km, _, _) in enumerate(results)
    ]
    results_by_url = {row["official_race_uri"].split("#")[0]: data
                      for row, data in zip(rows, results, strict=True)}

    def load(uri):
        if uri in results_by_url:
            _, km, status, intro = results_by_url[uri]
            original = f"{status}\n{km}\n{intro}".encode()
        else:
            original = b'<h1 class="m-t-0">Grude Ulla (Kaldblods traver)</h1>'
        return {"url": uri, "final_url": uri, "status": 200,
                "observed_at": "2026-12-12T09:00:00+00:00", "bytes": len(original),
                "sha256": evidence.source_key(original.decode())}, original

    def result_row(text, *_):
        status, km, intro = text.split("\n")
        return [status, "1", "Grude Ulla", "2040", "#", km], "VOLT", intro

    monkeypatch.setattr(evidence, "inspect_dnt_profile_history", lambda *a, **kw: {
        "prior_race_excerpts": rows, "unbound_rows": unbound, "current_or_future_excluded": [],
    })
    monkeypatch.setattr(evidence, "dnt_result_row", result_row)
    return evidence.review_horse(HORSE, "2026-12-12", CUTOFF, load)


def test_trial_and_scratch_are_excluded_from_five_actual_starts(monkeypatch):
    report = run_review(monkeypatch, [
        ("-", "STR", "Strøket", ""), ("-", "37,0", "N", "Prøveløp"),
        ("-", "32,1", "0", ""), *[("1", "30,0", "1", "")] * 4,
    ])
    assert report["blocker"] is None
    assert len(report["actual_starts"]) == 5
    assert len(report["excluded_scratches"]) == len(report["excluded_trials"]) == 1


def test_trial_result_code_requires_official_race_type(monkeypatch):
    with pytest.raises(ValueError, match="DNT_RESULT_PROFILE_CONFLICT"):
        run_review(monkeypatch, [("-", "37,0", "P", "")])


def test_unbound_rows_are_not_silently_dropped(monkeypatch):
    report = run_review(monkeypatch, [], unbound=[{"raw_cells": ["Årjäng"]}])
    assert report["blocker"] == "INDEPENDENT_UNBOUND_HISTORY_REVIEW_REQUIRED"
    assert not report["actual_starts"]


def test_untimed_actual_start_has_no_verified_placing_or_kilometre_time(monkeypatch):
    monkeypatch.setattr(evidence, "_corroborate_untimed", lambda *args: {"sha256": "verified"})
    rows = [("6", "nc ag", "Tid ikke tatt", ""), *[("1", "30,0", "1", "")] * 4]
    result = run_review(monkeypatch, rows)
    assert result["blocker"] is None
    first = result["actual_starts"][0]
    assert first["result_status"] == "UNTIMED_START"
    assert first["placing"] is None
    assert first["km_time"] is None
    assert first["profile_row"]["placing_raw"] == "6"
    assert first["km_time_status"] == "NOT_REPORTED"


def test_untimed_start_rejects_unbound_race(monkeypatch):
    with pytest.raises(ValueError, match="UNTIMED_RACE_SCOPE_UNVERIFIED"):
        run_review(monkeypatch, [("6", "nc ag", "Tid ikke tatt", "")])


@pytest.mark.parametrize("registration", [HORSE["horseRegistrationNumber"], "578001020180641"])
def test_untimed_rikstoto_requires_same_ueln(registration):
    row = {"official_race_uri": "https://www.travsport.no/travbaner/forus-travbane/results/2026-11-17#race-2",
           "date": "2026-11-17", "race_number": 2, "historical_program_number_raw": "5",
           "distance_raw": "5/2040", "km_time_raw": "nc ag", "placing_raw": "6"}
    raw = json.dumps({"success": True, "result": {"isComplete": True, "startTime": "2026-11-17T19:00:00",
        "results": [{"startNumber": 5, "horseRegistrationNumber": registration, "horseName": HORSE["horseName"],
                     "distance": 2040, "kmTime": "nc ag", "place": 6}]}}).encode()

    def load(uri):
        return {"url": uri, "final_url": uri, "status": 200, "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(), "observed_at": "2026-12-12T09:40:22+00:00"}, raw

    if registration == HORSE["horseRegistrationNumber"]:
        assert evidence._corroborate_untimed(row, "", registration, HORSE["horseName"], CUTOFF, load)
    else:
        with pytest.raises(ValueError, match="UNTIMED_CORROBORATION_RESULT_CONFLICT"):
            evidence._corroborate_untimed(row, "", HORSE["horseRegistrationNumber"], HORSE["horseName"], CUTOFF, load)


@pytest.mark.parametrize(("placing", "km"), [("-", "nc a"), ("3", "32,1"), ("3", "STR")])
def test_untimed_label_alone_does_not_prove_start(monkeypatch, placing, km):
    with pytest.raises(ValueError, match="DNT_RESULT_PROFILE_CONFLICT"):
        run_review(monkeypatch, [(placing, km, "Tid ikke tatt", "")])


@pytest.mark.parametrize(("day", "expected"), [
    ("01.11.2026", None),
    ("16.11.2026", "INDEPENDENT_UNBOUND_HISTORY_REVIEW_REQUIRED"),
    ("18.11.2026", "INDEPENDENT_UNBOUND_HISTORY_REVIEW_REQUIRED"),
    ("32.11.2026", "INDEPENDENT_UNBOUND_HISTORY_REVIEW_REQUIRED"),
])
def test_unbound_record_only_ignored_if_strictly_older_than_five_resolved_starts(
    monkeypatch, day, expected,
):
    reviewed = run_review(monkeypatch, [("1", "30,0", "1", "")] * 5,
                          unbound=[{"raw_cells": ["", "Leangen", day]}])
    assert reviewed["blocker"] == expected
