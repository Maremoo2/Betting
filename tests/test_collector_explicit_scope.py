"""Synthetic scope contract; no live evidence or model approval."""
import json
from copy import deepcopy
from pathlib import Path

import pytest

from hbi import cloud_run002_import as importer

MID = "MO_NR_2026-11-22"
R1 = f"RIKSTOTO:{MID}:1"
R2 = f"RIKSTOTO:{MID}:2"


@pytest.fixture
def archive(monkeypatch):
    def part(n, start):
        return {"race": {"meeting_id": MID, "race_number": n,
                         "scheduled_time_local": start, "distance_m": 2140,
                         "start_method": "Voltestart", "source_url": "https://www.rikstoto.no/program"},
                "entrants": [{"program_number": 1, "name": f"TEST {n}", "scratched": False}]}
    parts = [part(1, "12:00"), part(2, "18:15")]
    roster = {str(n): [{"startNumber": 1, "horseName": f"TEST {n}",
                        "isScratched": False, "driverName": "TEST DRIVER"}] for n in (1, 2)}
    meeting = {"meeting_id": MID, "source_date": "2026-11-22",
               "listing_source": {"country": "NO", "sport_type": "T", "meeting_id": MID,
                                  "track": "Momarken"},
               "is_multi_track_product": False, "captured_utc": "2026-11-22T14:00:00+00:00",
               "pdf_race_numbers": [1, 2],
               "startlist_pdf_audit": {"status": "MATCHED_AS_OF_SNAPSHOT",
                                      "race_numbers_match": True, "horses_verified": 2}}

    class Archive:
        def __init__(self, path):
            self.prefix = "original/"
            self.names = set()
            self.manifest = {"requests": [], "meetings": [deepcopy(meeting)],
                             "status": "CAPTURED_UNVERIFIED"}

        def request(self, *args):
            return {}, json.dumps({"result": roster}).encode()

        def read(self, path):
            return json.dumps({"races": parts}).encode()

    monkeypatch.setattr(importer, "OriginalArchive", Archive)
    monkeypatch.setattr(importer, "audit_release", lambda *args: {
        "date_oslo": "2026-11-22", "run_id": "TEST_ONLY",
        "archive_sha256": "a" * 64, "manifest_sha256": "b" * 64})
    return parts, roster, meeting


def prepare(scope):
    return importer.prepare_source(Path("test.zip"), Path("test.sha256"), race_ids=scope)


def test_default_whole_day_still_rejects_a_poststart_original(archive):
    with pytest.raises(ValueError, match="SNAPSHOT_AFTER_RACE_START"):
        prepare(None)


def test_explicit_upcoming_race_keeps_old_race_visible_but_unqualified(archive):
    receipt, races = prepare([R2])
    assert [r.card.race["race_id"] for r in races] == [R2]
    assert receipt["excluded_races"] == [{
        "race_id": R1, "reason": "OUTSIDE_EXPLICIT_IMPORT_SCOPE",
        "start_time_utc": "2026-11-22T11:00:00+00:00",
        "source_observed_at_utc": "2026-11-22T14:00:00+00:00",
        "source_completed_before_start": False, "model_ready": False, "pit_certified": False}]
    assert races[0].payload["model_ready"] is False


def test_selecting_late_race_does_not_bypass_time_guard(archive):
    with pytest.raises(ValueError, match="SNAPSHOT_AFTER_RACE_START"):
        prepare([R1])


def test_unknown_requested_race_is_not_silently_dropped(archive):
    with pytest.raises(ValueError, match="REQUESTED_RACE_NOT_VERIFIED"):
        prepare([R2, f"RIKSTOTO:{MID}:99"])


@pytest.mark.parametrize("scope", [[], "all", [R2, R2], [None], [False]])
def test_invalid_or_duplicate_scope_fails_closed(archive, scope):
    with pytest.raises(ValueError, match="RACE_SCOPE_INVALID"):
        prepare(scope)


def test_nonselected_field_still_must_reconcile(archive):
    parts, _, _ = archive
    parts[0]["entrants"][0]["name"] = "WRONG HORSE"
    with pytest.raises(ValueError, match="IDENTITY_OR_SCRATCH_CONFLICT"):
        prepare([R2])


def test_selected_partial_field_fails_closed(archive):
    _, roster, _ = archive
    roster["2"].append({"startNumber": 2, "horseName": "MISSING FROM PDF", "isScratched": False})
    with pytest.raises(ValueError, match="FIELD_SIZE_CONFLICT"):
        prepare([R2])

@pytest.fixture
def review_archive(archive, monkeypatch):
    parts, roster, meeting = archive
    meeting.update(program_pdf="PDF_TEXT_OK", scratching_status="EXPLICIT_FLAGS_OBSERVED",
                   race_numbers=[1, 2], calendar_source={"race_numbers": [1, 2]})
    other = deepcopy(meeting)
    other_id = "BJ_NR_2026-11-22"
    other.update(meeting_id=other_id, startlist_pdf_audit={"status": "REVIEW_REQUIRED"})
    other["listing_source"].update(meeting_id=other_id, country="DE")
    manifest = {"status": "REVIEW_REQUIRED", "completeness_verified": False,
                "warnings": [], "meetings": [meeting, other]}
    parent = importer.OriginalArchive

    class ReviewArchive(parent):
        def __init__(self, path):
            super().__init__(path)
            self.manifest.update(deepcopy(manifest))

        def request(self, key, role, *args):
            assert key == MID
            _, raw = super().request(key, role, *args)
            return {"status": "JSON_OK" if role == "starts" else "PDF_OK"}, raw

    monkeypatch.setattr(importer, "OriginalArchive", ReviewArchive)
    return parts, roster, meeting, manifest


def test_review_required_exact_scope_never_claims_day_coverage(review_archive):
    receipt, races = prepare([R2])
    assert [r.payload["race_id"] for r in races] == [R2]
    assert races[0].payload["collector_capture_status"] == "REVIEW_REQUIRED"
    assert races[0].payload["pit_certified"] is False
    assert races[0].payload["model_ready"] is False
    assert races[0].payload["bet_ready"] is False
    assert receipt["complete_race_coverage_verified"] is False
    assert receipt["excluded_meetings"] == [{
        "meeting_id": "BJ_NR_2026-11-22",
        "reason": "OUTSIDE_NO_SE_PHYSICAL_SCOPE",
        "source_ready": False, "pit_certified": False,
    }]
    assert receipt["excluded_races"][0]["race_id"] == R1


def test_review_required_whole_day_remains_blocked(review_archive):
    with pytest.raises(ValueError, match="UNREVIEWED_CAPTURE_STATUS"):
        prepare(None)


def test_unknown_capture_status_remains_blocked(review_archive):
    review_archive[3]["status"] = "UNKNOWN"
    with pytest.raises(ValueError, match="UNREVIEWED_CAPTURE_STATUS"):
        prepare([R2])


def test_review_required_fatal_capture_remains_blocked(review_archive):
    review_archive[3]["warnings"].append("FATAL:TEST")
    with pytest.raises(ValueError, match="REVIEW_CAPTURE_INVALID"):
        prepare([R2])


@pytest.mark.parametrize("change", [
    {"program_pdf": "NOT_PDF"},
    {"scratching_status": "SOURCE_UNAVAILABLE"},
    {"race_numbers": [2]},
    {"calendar_source": {"race_numbers": [1]}},
])
def test_review_required_selected_meeting_contract_not_bypassed(review_archive, change):
    review_archive[2].update(change)
    with pytest.raises(ValueError, match="REVIEW_MEETING_CONTRACT_UNVERIFIED"):
        prepare([R2])


def test_review_required_selected_meeting_qa_not_bypassed(review_archive):
    review_archive[2]["startlist_pdf_audit"]["status"] = "REVIEW_REQUIRED"
    with pytest.raises(ValueError, match="PDF_STARTLIST_NOT_RECONCILED"):
        prepare([R2])


def test_review_required_selected_original_has_explicit_scratches(review_archive):
    del review_archive[1]["2"][0]["isScratched"]
    with pytest.raises(ValueError, match="REVIEW_EXPLICIT_SCRATCH_REQUIRED"):
        prepare([R2])


def test_review_required_still_checks_entire_selected_meeting(review_archive):
    review_archive[0][0]["entrants"][0]["name"] = "WRONG"
    with pytest.raises(ValueError, match="IDENTITY_OR_SCRATCH_CONFLICT"):
        prepare([R2])


def test_review_required_does_not_admit_missing_or_late_scope(review_archive):
    with pytest.raises(ValueError, match="REQUESTED_RACE_NOT_VERIFIED"):
        prepare([R2, f"RIKSTOTO:{MID}:99"])
    with pytest.raises(ValueError, match="SNAPSHOT_AFTER_RACE_START"):
        prepare([R1])


def test_review_required_duplicate_meeting_rejected(review_archive):
    review_archive[3]["meetings"].append(deepcopy(review_archive[2]))
    with pytest.raises(ValueError, match="DUPLICATE_PHYSICAL_MEETING"):
        prepare([R2])


def test_review_required_still_rejects_unselected_no_se_meeting_qa(review_archive):
    review_archive[3]["meetings"][1]["listing_source"]["country"] = "NO"
    with pytest.raises(ValueError, match="PDF_STARTLIST_NOT_RECONCILED"):
        prepare([R2])
