"""Regression tests for fail-closed full-field history review."""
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

def test_missing_time_is_preserved_and_not_replaced_by_older_start(monkeypatch):
    report = run_review(monkeypatch, [
        ("1", "30,0", "1", ""),
        ("-", "nc a", "Tid ikke tatt", "DNTS UNGHESTSERIE"),
        *[("1", "30,0", "1", "")] * 5,
    ])
    assert report["blocker"] == "DNT_MISSING_TIME_PARTICIPATION_REVIEW_REQUIRED"
    assert len(report["actual_starts"]) == 1
    missing = report["missing_time_result"]
    assert missing["official_status"] == "Tid ikke tatt"
    assert missing["official_km_time_raw"] == "nc a"
    assert missing["km_time"] is None and missing["placing"] is None
    assert missing["participation_status"] == "REVIEW_REQUIRED"
    assert not report["excluded_scratches"] and not report["excluded_trials"]


def test_missing_time_with_non_nc_code_remains_conflicting(monkeypatch):
    report = run_review(monkeypatch, [("-", "19,1", "Tid ikke tatt", "")])
    assert report["blocker"] == "DNT_MISSING_TIME_PROFILE_CONFLICT"
    assert not report["actual_starts"]


def test_missing_time_in_qualification_is_not_automatically_an_actual_start(monkeypatch):
    report = run_review(monkeypatch, [("-", "nc", "Tid ikke tatt", "Mønstringsløp")])
    assert report["blocker"] == "DNT_MISSING_TIME_PARTICIPATION_REVIEW_REQUIRED"
    assert not report["actual_starts"]
