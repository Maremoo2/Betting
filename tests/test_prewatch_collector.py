from datetime import UTC, datetime

import pytest

from hbi.prewatch_collector import MISSING, STALE, exclude_out_of_scope_races, stage


def test_queue_scope_preserves_unknown_races_for_importer_validation():
    day = "2026-12-13"
    orkla = f"RIKSTOTO:OR_NR_{day}:1"
    gallop = [f"RIKSTOTO:S2_NR_{day}:{n}" for n in range(1, 8)]
    unknown = f"RIKSTOTO:S2_NR_{day}:8"
    ambiguous = f"RIKSTOTO:SE_NR_{day}:1"
    scope = [orkla, *gallop, unknown, ambiguous]
    report = {"scope": scope, "coverage_complete": False, "date_oslo": day,
              "records": [{"race_id": race, "terminal_status": "SOURCE_READY"} for race in scope]}
    meetings = [
        {"meeting_id": f"OR_NR_{day}", "race_numbers": [1], "is_multi_track_product": False,
         "source_date": day, "listing_source": {"meeting_id": f"OR_NR_{day}", "country": "NO", "sport_type": "T"}},
        {"meeting_id": f"S2_NR_{day}", "race_numbers": list(range(1, 8)), "is_multi_track_product": False,
         "source_date": day, "listing_source": {"meeting_id": f"S2_NR_{day}", "country": "SE", "sport_type": "G"}},
        {"meeting_id": f"SE_NR_{day}", "race_numbers": [1], "is_multi_track_product": False,
         "source_date": day, "listing_source": {"meeting_id": f"SE_NR_{day}", "country": "SE"}},
    ]

    exclude_out_of_scope_races(report, meetings)

    assert report["scope"] == [orkla, unknown, ambiguous]
    assert len(report["records"]) == len(scope)
    assert not report["coverage_complete"]
    for row in report["records"][1:8]:
        assert row["terminal_status"] == "OUTSIDE_NO_SE_PHYSICAL_SCOPE"
        assert row["source_ready"] is False


def test_waits_for_new_completed_run_without_redownloading_stale(monkeypatch, tmp_path):
    attempts = iter([1, 1, 2])
    downloads = []
    pauses = []
    monkeypatch.setattr(
        "hbi.prewatch_collector.select_collector_run", lambda runs, dates, now: {"id": runs}
    )

    def verify(root, day, *, clock):
        assert day == "2026-12-08"
        return root / "archive", root / "checksum", {"reason": STALE if root.name == "1" else None}

    monkeypatch.setattr("hbi.prewatch_collector.verify_publication", verify)
    _, _, report = stage(
        tmp_path, list_runs=lambda: next(attempts),
        download=lambda run, root: downloads.append(run),
        clock=lambda: datetime(2026, 12, 8, 15, 3, tzinfo=UTC), elapsed=lambda: sum(pauses),
        pause=pauses.append,
    )
    assert downloads == [1, 2]
    assert pauses == [30, 30]
    assert report["collector_github_run_id"] == 2


def test_missing_publication_fails_at_deadline(tmp_path):
    pauses = []

    def unexpected_download(*args):
        pytest.fail("an unqualified run was downloaded")

    with pytest.raises(ValueError, match=MISSING):
        stage(
            tmp_path, list_runs=list, download=unexpected_download,
            clock=lambda: datetime(2026, 12, 8, 15, 3, tzinfo=UTC),
            elapsed=lambda: sum(pauses), pause=pauses.append,
        )
    assert sum(pauses) == 600


def test_invalid_publication_does_not_fall_back(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "hbi.prewatch_collector.select_collector_run", lambda runs, dates, now: {"id": 42}
    )
    with pytest.raises(ValueError, match="ARCHIVE_MISSING_OR_AMBIGUOUS"):
        stage(
            tmp_path, list_runs=list, download=lambda run, root: None,
            clock=lambda: datetime(2026, 12, 8, 15, 3, tzinfo=UTC),
            elapsed=lambda: 0, pause=lambda _: pytest.fail("retried invalid publication"),
        )
