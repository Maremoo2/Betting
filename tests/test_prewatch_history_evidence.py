"""Regression tests for fail-closed full-field history review."""
import hashlib
import json
from datetime import UTC, datetime

import pytest

from hbi import prewatch_history_evidence as evidence

CUTOFF = datetime(2026, 12, 12, 16, 46, tzinfo=UTC)
HORSE = {"horseName": "Grude Ulla", "horseRegistrationNumber": "578001020180640"}


def run_review(monkeypatch, results, *, unbound=(), participation=None):
    rows = [
        {"date": f"2026-11-{20-i:02d}", "race_type_raw": "", "km_time_raw": km,
         "official_race_uri": f"https://www.travsport.no/results/{i}#race-1", "race_number": 1,
         "historical_program_number_raw": "1", "distance_raw": "1/2040", "placing_raw": placing}
        for i, (placing, km, _, _) in enumerate(results)
    ]
    results_by_url = {row["official_race_uri"].split("#")[0]: data
                      for row, data in zip(rows, results, strict=True)}

    def load(uri):
        if uri == evidence.FORUS_PARTICIPATION_URI:
            if participation is None:
                raise FileNotFoundError(uri)
            return participation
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
        return [status, "1", "Grude Ulla", "2040", "#", km], "AUTO", intro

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
    rows = [("6", "nc ag", "Tid ikke tatt", "Autostart"), *[("1", "30,0", "1", "")] * 4]
    result = run_review(monkeypatch, rows, participation=participation_fixture(monkeypatch))
    assert result["blocker"] is None
    first = result["actual_starts"][0]
    assert first["result_status"] == "UNTIMED_START"
    assert first["placing"] is None
    assert first["profile_row"]["placing_raw"] == "6"
    assert first["km_time_status"] == "NOT_REPORTED"


@pytest.mark.parametrize(("placing", "km", "expected"), [
    ("-", "nc a", "DNT_MISSING_TIME_PARTICIPATION_REVIEW_REQUIRED"),
    ("3", "32,1", "DNT_MISSING_TIME_PROFILE_CONFLICT"),
    ("3", "STR", "DNT_MISSING_TIME_PROFILE_CONFLICT"),
])
def test_untimed_label_alone_does_not_prove_start(monkeypatch, placing, km, expected):
    result = run_review(monkeypatch, [("1", "31,0", "1", ""), (placing, km, "Tid ikke tatt", ""),
                                    *[("1", "30,0", "1", "")] * 5])
    assert result["blocker"] == expected
    assert len(result["actual_starts"]) == 1
    assert result["missing_time_result"]["km_time"] is None
    assert not result["excluded_scratches"] and not result["excluded_trials"]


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

def participation_fixture(monkeypatch, *, registration=HORSE["horseRegistrationNumber"], complete=True):
    raw = json.dumps({"success": True, "result": {"isComplete": complete, "startMethod": "A", "startTime": "2026-11-20T19:00:00",
        "results": [{"startNumber": 1, "horseRegistrationNumber": registration,
                     "horseName": HORSE["horseName"], "place": 6, "distance": 2040, "kmTime": "nc ag"}]}}).encode()
    checksum = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(evidence, "FORUS_UNTIMED_URI", "https://www.travsport.no/results/0#race-1")
    monkeypatch.setattr(evidence, "FORUS_PARTICIPATION_SHA", checksum)
    return {"status": 200, "url": evidence.FORUS_PARTICIPATION_URI,
            "final_url": evidence.FORUS_PARTICIPATION_URI, "bytes": len(raw), "sha256": checksum,
            "observed_at": evidence.FORUS_PARTICIPATION_OBSERVED.isoformat()}, raw


@pytest.mark.parametrize(("intro", "available"), [("Autostart", False), ("Mønstringsløp Autostart", True)])
def test_untimed_start_requires_original_and_ordinary_race(monkeypatch, intro, available):
    source = participation_fixture(monkeypatch)
    result = run_review(monkeypatch, [("6", "nc ag", "Tid ikke tatt", intro)],
                        participation=source if available else None)
    assert not result["actual_starts"]
    assert result["blocker"] == "DNT_MISSING_TIME_PARTICIPATION_REVIEW_REQUIRED"
    assert result["missing_time_result"]["official_status"] == "Tid ikke tatt"


def test_untimed_original_must_match_ueln(monkeypatch):
    source = participation_fixture(monkeypatch, registration="578001020180641")
    with pytest.raises(ValueError, match="DNT_UNTIMED_PARTICIPATION_RUNNER_CONFLICT"):
        run_review(monkeypatch, [("6", "nc ag", "Tid ikke tatt", "Autostart")], participation=source)


def test_untimed_original_bytes_match_independent_pin(monkeypatch):
    meta, raw = participation_fixture(monkeypatch)
    meta.update(bytes=len(raw)+1, sha256=hashlib.sha256(raw+b" ").hexdigest())
    with pytest.raises(ValueError, match="DNT_UNTIMED_PARTICIPATION_ORIGINAL_CONFLICT"):
        run_review(monkeypatch, [("6", "nc ag", "Tid ikke tatt", "Autostart")],
                   participation=(meta, raw+b" "))


def test_untimed_original_requires_complete_result(monkeypatch):
    source = participation_fixture(monkeypatch, complete=False)
    with pytest.raises(ValueError, match="DNT_UNTIMED_PARTICIPATION_RACE_CONFLICT"):
        run_review(monkeypatch, [("6", "nc ag", "Tid ikke tatt", "Autostart")], participation=source)

@pytest.mark.parametrize("status", ["B", "N"])
def test_official_exhibition_is_excluded_from_five_actual_starts(monkeypatch, status):
    rows = [("-", "54,8", status, "Mønstringsløp"), *[("1", "30,0", "1", "")] * 5]
    result = run_review(monkeypatch, rows)
    assert result["blocker"] is None
    assert len(result["actual_starts"]) == 5
    excluded, = result["excluded_trials"]
    assert excluded["result_status"] == "EXCLUDED_EXHIBITION"
    assert excluded["performance_qualified"] is False


def test_exhibition_result_code_without_official_context_blocks(monkeypatch):
    with pytest.raises(ValueError, match="DNT_RESULT_PROFILE_CONFLICT"):
        run_review(monkeypatch, [("-", "54,8", "B", "")])
