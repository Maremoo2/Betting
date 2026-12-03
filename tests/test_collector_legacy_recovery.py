"""Optional recovery replays originals, never trusts serialized binding claims."""
from dataclasses import replace
from pathlib import Path

import pytest
from test_cloud_run002_import import original_race, reobserve, store, with_binding

from hbi import cloud_run002_import as importer


def test_original_recovery_and_exact_retry(tmp_path, monkeypatch):
    db = store(tmp_path)
    item = original_race()
    old = replace(item, payload={**item.payload, "manifest_sha256": "a" * 64})
    importer.persist_source(db, [old])
    array = [{"startNumber": 1, "horseRegistrationNumber": "TEST", "isScratched": False}]
    enhanced = with_binding(old, array)
    new = with_binding(reobserve(old, starts_original_sha256="d" * 64), array)
    assert importer.persist_source(db, [new])["source_ready"] == 0
    tables = ("races", "runners", "provider_payloads", "predictions", "shadow_decision_runs")
    before = {name: db.fetch_table(name) for name in tables}
    monkeypatch.setattr(importer, "prepare_source", lambda *args, **kwargs: ({}, [enhanced]))
    root = (tmp_path / "receipts").resolve()
    root.mkdir(mode=0o700)
    args = ((Path("fixture.zip"), Path("fixture.zip.sha256"), [old.card.race["race_id"]]),)
    for _ in range(2):
        report = importer.persist_source(db, [new], legacy_archives=args, legacy_receipt_root=root)
        assert report["source_ready"] == 1
        assert report["pit_certified"] is report["bet_authorized"] is False
        assert report["model_ready"] == report["bet_ready"] == 0
        assert before == {name: db.fetch_table(name) for name in tables}
    paths = list(root.glob("*.json"))
    assert len(paths) == 1
    paths[0].write_bytes(b"{}")
    with pytest.raises(ValueError, match="WIN_ARCHIVE_CONFLICT"):
        importer.persist_source(db, [new], legacy_archives=args, legacy_receipt_root=root)
    assert before == {name: db.fetch_table(name) for name in tables}
    bad = replace(enhanced, payload={**enhanced.payload, "archive_sha256": "e" * 64})
    monkeypatch.setattr(importer, "prepare_source", lambda *args, **kwargs: ({}, [bad]))
    with pytest.raises(ValueError, match="LEGACY_EXACT_PAYLOAD_READBACK_MISMATCH"):
        importer.persist_source(db, [new], legacy_archives=args, legacy_receipt_root=root)
    assert before == {name: db.fetch_table(name) for name in tables}


def test_missing_explicit_inputs_fail_closed(tmp_path):
    db = store(tmp_path)
    with pytest.raises(ValueError, match="LEGACY_ORIGINALS_AND_RECEIPT_ROOT_REQUIRED"):
        importer.persist_source(db, [original_race()], legacy_receipt_root=tmp_path)
    assert db.fetch_table("provider_payloads") == []
