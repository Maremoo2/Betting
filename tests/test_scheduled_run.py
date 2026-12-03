import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hbi.scheduled_run import main, run_once, scheduled_collector_scope


def test_scheduled_run_without_provider_is_audited_noop(tmp_path, monkeypatch):
    monkeypatch.delenv("HBI_RACE_CARDS_JSON", raising=False)
    monkeypatch.delenv("HBI_MARKET_SNAPSHOTS_JSON", raising=False)
    monkeypatch.delenv("HBI_RESULTS_JSON", raising=False)

    audit = run_once(db_path=str(tmp_path / "hbi.sqlite"), mode="HOURLY_WATCH")

    assert audit.status == "NOOP"
    assert audit.provider_status == "NO_PROVIDER_CONFIGURED"
    assert audit.snapshots_inserted == 0
    assert (tmp_path / "hbi.sqlite").exists()


def test_required_provider_preserves_audit_but_exits_nonzero(tmp_path, monkeypatch):
    for key in ("HBI_RACE_CARDS_JSON", "HBI_MARKET_SNAPSHOTS_JSON", "HBI_RESULTS_JSON",
                "HBI_COLLECTOR_ARCHIVE_ZIP", "HBI_COLLECTOR_ARCHIVE_SHA256"):
        monkeypatch.delenv(key, raising=False)
    audit = tmp_path / "audit.json"
    monkeypatch.setenv("HBI_REQUIRE_PROVIDER", "1")
    monkeypatch.setenv("HBI_DB_PATH", str(tmp_path / "state.sqlite"))
    monkeypatch.setenv("HBI_RUN_AUDIT_PATH", str(audit))
    with pytest.raises(SystemExit, match="1"):
        main()
    assert json.loads(audit.read_text())["provider_status"] == "NO_PROVIDER_CONFIGURED"


def test_scheduled_collector_scope_excludes_started_stale_and_unready_entries():
    day, run = "2026-12-02", "20261202T182500000000Z"
    now = datetime(2026, 12, 2, 18, 30, tzinfo=UTC)
    index = {
        "date_oslo": day, "run_id": run, "snapshot_observed_utc": "2026-12-02T18:25:00Z",
        "race_queue": [
            {"meeting_id": "S1_NR_2026-12-02", "race_number": 1, "start_local": "19:34",
             "source_ready_snapshot": True},
            {"meeting_id": "S1_NR_2026-12-02", "race_number": 2, "start_local": "20:15",
             "source_ready_snapshot": True},
            {"meeting_id": "S1_NR_2026-12-02", "race_number": 3, "start_local": "20:30",
             "source_ready_snapshot": False},
        ],
    }
    assert scheduled_collector_scope(index, day=day, run_id=run, now=now) == [
        "RIKSTOTO:S1_NR_2026-12-02:2",
    ]
    with pytest.raises(ValueError, match="STALE"):
        scheduled_collector_scope(index, day=day, run_id=run, now=now + timedelta(minutes=31))


def test_scheduled_run_can_ingest_canonical_files(tmp_path, monkeypatch):
    root = Path(__file__).parents[1]
    monkeypatch.setenv("HBI_RACE_CARDS_JSON", str(root / "examples" / "races.json"))
    monkeypatch.setenv(
        "HBI_MARKET_SNAPSHOTS_JSON",
        str(root / "examples" / "snapshots.json"),
    )
    monkeypatch.setenv("HBI_RESULTS_JSON", str(root / "examples" / "results.json"))

    audit = run_once(db_path=str(tmp_path / "hbi.sqlite"), mode="MORNING_DISCOVERY")

    assert audit.status == "OK"
    assert audit.provider_status == "CANONICAL_FILES"
    assert audit.race_cards == 1
    assert audit.snapshots_inserted == 2
    assert audit.prewatch_events == 1
    assert audit.results_settled == 1
