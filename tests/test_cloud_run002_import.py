"""CLOUD-RUN-002: existing SQLite only; source tests never grant BET/PIT."""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hbi.cloud_run002_import import SourceRace, _race_starts_binding, persist_source
from hbi.ingestion import RaceCard
from hbi.storage import SQLiteStore

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "db" / "schema.sql"
MIGRATIONS = ROOT / "db" / "migrations"
STAMP = datetime(2026, 11, 12, 6, 20, tzinfo=UTC)


def store(tmp_path):
    db = SQLiteStore(tmp_path / "hbi.sqlite")
    db.initialize(SCHEMA)
    db.apply_migrations(MIGRATIONS)
    return db


def race(number=1, name="ORIGINAL HORSE", sha="a" * 64):
    race_id = f"RIKSTOTO:S1_NR_2026-11-12:{number}"
    return SourceRace(
        card=RaceCard(
            race={
                "race_id": race_id, "race_date": "2026-11-12",
                "country": "SE", "track": "Örebro", "race_no": number,
                "start_time_utc": "2026-11-12T11:20:00+00:00",
                "discipline": "trot", "distance_m": 2100,
                "start_method": "Autostart", "race_class": None,
                "created_at_utc": STAMP.isoformat(),
            },
            runners=({
                "race_id": race_id, "selection_id": "1", "horse_name": name,
                "post_position": 1, "driver_or_jockey": "DRIVER",
                "trainer": None, "scratched": 0,
            },),
        ),
        meeting_id="S1_NR_2026-11-12", race_no=number,
        received_at=STAMP,
        source_uri="https://www.rikstoto.no/api/programdownload/ProgramPdf/Utvidet/S1_NR_2026-11-12",
        payload={
            "schema": "CLOUD_RUN002_COLLECTOR_SOURCE_V1",
            "race_id": race_id, "archive_sha256": sha,
            "source_ready_snapshot": True, "model_ready": False,
            "bet_ready": False, "pit_certified": False,
            "identity_status": "UNATTESTED", "horse_name": name,
        },
    )


def test_real_canonical_tables_and_idempotent_second_run(tmp_path):
    db = store(tmp_path)
    first = persist_source(db, [race()])
    before = {name: db.fetch_table(name) for name in
              ("races", "runners", "provider_payloads")}
    second = persist_source(db, [race()])
    assert first == second
    assert {name: db.fetch_table(name) for name in before} == before
    assert first["source_ready"] == 1
    assert first["model_ready"] == first["bet_ready"] == 0
    assert db.fetch_table("predictions") == []
    assert db.fetch_table("shadow_decision_runs") == []
    refs = db.fetch_table("provider_race_refs")
    assert len(refs) == 1
    assert refs[0]["provider"] == "rikstoto"
    assert refs[0]["provider_raceday_key"] == "S1_NR_2026-11-12"
    assert refs[0]["race_number"] == 1
    assert refs[0]["race_id"] == first["records"][0]["race_id"]


def test_existing_provider_reference_conflict_does_not_overwrite_or_partially_import(tmp_path):
    db = store(tmp_path)
    persist_source(db, [race(1), race(2)])
    with db.connect() as c:
        c.execute("UPDATE provider_race_refs SET race_id=? WHERE race_number=1",
                  (race(2).card.race["race_id"],))
    before = {t: db.fetch_table(t) for t in ("races", "runners", "provider_payloads",
                                           "provider_race_refs")}
    with pytest.raises(ValueError, match="PROVIDER_REFERENCE_CONFLICT"):
        persist_source(db, [race(3), race(1)])
    assert before == {t: db.fetch_table(t) for t in before}


def test_new_version_is_append_only_and_does_not_promote(tmp_path):
    db = store(tmp_path)
    old = race()
    persist_source(db, [old])
    newer = replace(
        race(sha="b" * 64, name="CHANGED HORSE"),
        received_at=datetime(2026, 11, 12, 6, 21, tzinfo=UTC),
    )
    report = persist_source(db, [newer])
    assert report["source_ready"] == 0
    assert report["revisions_needing_review"] == 1
    assert len(db.fetch_table("provider_payloads")) == 2
    assert db.fetch_table("runners")[0]["horse_name"] == "ORIGINAL HORSE"
    assert report["records"][0]["status"] == "REVISION_REQUIRES_REVIEW"


def test_existing_payload_id_with_different_bytes_is_conflict(tmp_path):
    db = store(tmp_path)
    persist_source(db, [race()])
    with db.connect() as conn:
        conn.execute("UPDATE provider_payloads SET payload_json='{}'")
    with pytest.raises(ValueError, match="PAYLOAD_ID_CONFLICT"):
        persist_source(db, [race()])


def test_conflicting_existing_race_fails_closed_and_rolls_back(tmp_path):
    db = store(tmp_path)
    one = race(1)
    persist_source(db, [one])
    conflict = replace(one, card=RaceCard(
        race=dict(one.card.race, start_time_utc="2026-11-12T10:20:00+00:00"),
        runners=one.card.runners,
    ))
    with pytest.raises(ValueError, match="EXISTING_CANONICAL_RACE_CONFLICT"):
        persist_source(db, [race(2), conflict])
    assert len(db.fetch_table("races")) == 1
    assert len(db.fetch_table("provider_payloads")) == 1


def test_new_source_cannot_authorize_bet_or_permanent_identity(tmp_path):
    db = store(tmp_path)
    result = persist_source(db, [race()])
    assert all(not r["model_ready"] and not r["bet_ready"] for r in result["records"])
    assert result["pit_certified"] is False
    assert result["bet_authorized"] is False
    assert db.fetch_table("shadow_tickets") == []


def original_race():
    item = race()
    return replace(item, payload={
        **item.payload, "starts_original_sha256": "c" * 64,
        "original_field": [{"selection_id": "1", "horse_name": "ORIGINAL HORSE",
                            "scratched": 0, "horse_id": None,
                            "horse_identity_status": "UNATTESTED"}],
    })


def reobserve(item, **payload_changes):
    return replace(item, received_at=item.received_at + timedelta(minutes=1),
                   payload={**item.payload, "archive_sha256": "b" * 64, **payload_changes})


def test_unchanged_original_reobservation_keeps_canonical_and_all_source_versions(tmp_path):
    db = store(tmp_path)
    old = original_race()
    persist_source(db, [old])
    before = {t: db.fetch_table(t) for t in ("races", "runners", "predictions",
                                            "shadow_decision_runs", "shadow_tickets")}
    new = reobserve(old)
    result = persist_source(db, [new])
    assert result["source_ready"] == 1
    assert result["records"][0]["revision_kind"] == "UNCHANGED_ORIGINAL_REOBSERVATION"
    assert result["pit_certified"] is result["bet_authorized"] is False
    assert result["model_ready"] == result["bet_ready"] == 0
    assert persist_source(db, [new]) == result
    assert before == {t: db.fetch_table(t) for t in before}
    assert len(db.fetch_table("provider_payloads")) == 2
    assert persist_source(db, [old])["records"][0]["revision_kind"] == "OLDER_SOURCE_OBSERVATION"


@pytest.mark.parametrize("change,reason", [
    ("scratch", "SCRATCH_REVISION_REQUIRES_ATTESTATION"),
    ("start", "START_CLOCK_REVISION"),
    ("identity", "FIELD_IDENTITY_CONFLICT"),
    ("hash", "ORIGINAL_STARTS_REVISION_REQUIRES_REVIEW"),
    ("late", "REVISION_AT_OR_AFTER_T4"),
    ("field", "PRIOR_FIELD_REVISION_UNRESOLVED"),
])
def test_revision_remains_blocked_on_identical_retry(tmp_path, change, reason):
    db = store(tmp_path)
    old = original_race()
    persist_source(db, [old])
    new = reobserve(old)
    if change == "scratch":
        new = replace(new, card=RaceCard(race=new.card.race,
                                       runners=(dict(new.card.runners[0], scratched=1),)))
    elif change == "start":
        new = replace(new, card=RaceCard(race=dict(new.card.race,
                      start_time_utc="2026-11-12T12:20:00+00:00"), runners=new.card.runners))
    elif change == "identity":
        new = replace(new, card=RaceCard(race=new.card.race,
                                       runners=(dict(new.card.runners[0], horse_name="TEST"),)))
    elif change == "hash":
        new = reobserve(old, starts_original_sha256="d" * 64)
    elif change == "late":
        new = replace(new, received_at=datetime(2026, 11, 12, 11, 16, tzinfo=UTC))
    elif change == "field":
        new = reobserve(old, original_field=[])
    before = {t: db.fetch_table(t) for t in ("races", "runners", "predictions")}
    result = persist_source(db, [new])
    assert result["source_ready"] == 0
    assert result["records"][0]["revision_kind"] == reason
    assert persist_source(db, [new]) == result
    assert len(db.fetch_table("provider_payloads")) == 2
    assert before == {t: db.fetch_table(t) for t in before}


def test_same_clock_conflict_rolls_back_entire_batch_and_rejects_retry(tmp_path):
    db = store(tmp_path)
    old = original_race()
    persist_source(db, [old])
    new = replace(reobserve(old), received_at=old.received_at)
    tables = ("races", "runners", "provider_payloads", "provider_race_refs", "predictions")
    before = {t: db.fetch_table(t) for t in tables}
    for _ in range(2):
        with pytest.raises(ValueError, match="CONFLICTING_SOURCE_CLOCK"):
            persist_source(db, [race(2), new])
        assert before == {t: db.fetch_table(t) for t in tables}


def with_binding(item, array):
    return replace(item, payload={
        **item.payload,
        "race_starts_binding": _race_starts_binding(
            array, race_no=item.race_no, response_sha256=item.payload["starts_original_sha256"]),
        "race_snapshot": {key: item.card.race[key] for key in (
            "race_date", "country", "track", "race_no", "start_time_utc",
            "discipline", "distance_m", "start_method",
        )},
    })


def test_race_array_equivalence_across_meeting_versions(tmp_path):
    db = store(tmp_path)
    array = [{"startNumber": 1, "horseRegistrationNumber": "TEST", "isScratched": False}]
    old = with_binding(original_race(), array)
    persist_source(db, [old])
    new = with_binding(reobserve(old, starts_original_sha256="d" * 64), array)
    assert persist_source(db, [new])["source_ready"] == 1
    assert len(db.fetch_table("provider_payloads")) == 2
    conflict = with_binding(
        replace(new, received_at=new.received_at + timedelta(minutes=1),
                payload={**new.payload, "archive_sha256": "e" * 64}),
        [{**array[0], "horseRegistrationNumber": "CONFLICT"}],
    )
    assert persist_source(db, [conflict])["source_ready"] == 0
    later = replace(conflict, received_at=conflict.received_at + timedelta(minutes=1),
                    payload={**conflict.payload, "archive_sha256": "f" * 64})
    assert persist_source(db, [later])["source_ready"] == 0


def test_legacy_projection_replay_does_not_rewrite_or_upgrade(tmp_path):
    db = store(tmp_path)
    old = original_race()
    persist_source(db, [old])
    before = db.fetch_table("provider_payloads")
    enhanced = with_binding(old, [{"startNumber": 1}])
    assert persist_source(db, [enhanced])["source_ready"] == 1
    assert db.fetch_table("provider_payloads") == before
    newer = with_binding(reobserve(old, starts_original_sha256="d" * 64),
                         [{"startNumber": 1}])
    assert persist_source(db, [newer])["source_ready"] == 0


def test_invalid_race_binding_blocks_reobservation(tmp_path):
    db = store(tmp_path)
    old = with_binding(original_race(), [{"startNumber": 1}])
    persist_source(db, [old])
    new = reobserve(old, race_starts_binding={
        **old.payload["race_starts_binding"], "pointer": "/result/2",
    })
    assert persist_source(db, [new])["source_ready"] == 0
