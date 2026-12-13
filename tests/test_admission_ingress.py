import base64
import hashlib
import json
from datetime import UTC, datetime

import pytest

from hbi import admission_originals
from hbi.admission_ingress import load_reviewed_evidence

RACE = "RIKSTOTO:S3_NR_2026-12-13:5"
URI = "https://example.org/scratch"
OBSERVED = datetime(2026, 12, 13, 13, tzinfo=UTC)
NOW = datetime(2026, 12, 13, 13, 30, tzinfo=UTC)


class Store:
    def get_race(self, race_id):
        assert race_id == RACE
        return {"start_time_utc": "2026-12-13T14:00:00+00:00"}


def bundle(tmp_path, *, change=None):
    raw = json.dumps({"schema": "VERIFIED_INDEPENDENT_SCRATCH_V1", "race_id": RACE,
                      "roster": [["1", False], ["2", True]]}).encode()
    digest = hashlib.sha256(raw).hexdigest()
    scratch = {"uri": URI, "sha256": digest, "observed_at_utc": OBSERVED.isoformat(),
               "body_b64": base64.b64encode(raw).decode()}
    if change:
        change(scratch)
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps({"schema": "REVIEWED_MODEL_EVIDENCE_BUNDLE_V1", "races": [
        {"race_id": RACE, "identities": [], "scratch": scratch},
    ]}))
    return path, ("INDEPENDENT_SCRATCH", URI, digest, OBSERVED)


@pytest.mark.parametrize("kind,reason", [
    ("unreviewed", "ORIGINAL_UNVERIFIED"),
    ("changed", "ORIGINAL_UNVERIFIED"),
    ("missing", "BUNDLE_INVALID"),
    ("late", "ORIGINAL_TIME_INVALID"),
    ("wrong_scope", "RACE_SCOPE_CONFLICT"),
])
def test_ingress_fails_closed(tmp_path, monkeypatch, kind, reason):
    def change(entry):
        if kind == "changed":
            entry["body_b64"] = base64.b64encode(b"{}").decode()
        if kind == "missing":
            del entry["body_b64"]
        if kind == "late":
            entry["observed_at_utc"] = "2026-12-13T13:56:00+00:00"

    path, pin = bundle(tmp_path, change=change)
    if kind != "unreviewed":
        monkeypatch.setattr(admission_originals, "_REVIEWED_RECEIPTS", frozenset({pin}))
    with pytest.raises(ValueError, match=reason):
        load_reviewed_evidence(path, Store(), [{"race_id": RACE, "source_ready": kind != "wrong_scope"}], now=NOW)


def test_ingress_preserves_reviewed_scratch_bytes(tmp_path, monkeypatch):
    path, pin = bundle(tmp_path)
    monkeypatch.setattr(admission_originals, "_REVIEWED_RECEIPTS", frozenset({pin}))
    result = load_reviewed_evidence(path, Store(), [{"race_id": RACE, "source_ready": True}], now=NOW)
    scratch, = result["scratch_evidence"]
    assert scratch.is_usable(RACE, NOW)
    assert scratch.observed_at == OBSERVED
    assert result["identity_evidence"] == ()


@pytest.mark.parametrize("wall_time,agrees", [("15:00:00", True), ("14:00:00", False)])
def test_reviewed_atg_clock_must_match_canonical_start(tmp_path, monkeypatch, wall_time, agrees):
    def source(role, uri, document):
        raw = json.dumps(document).encode()
        digest = hashlib.sha256(raw).hexdigest()
        return ({"uri": uri, "sha256": digest, "observed_at_utc": OBSERVED.isoformat(),
                 "body_b64": base64.b64encode(raw).decode()}, (role, uri, digest, OBSERVED))

    history, history_pin = source("ATG_HISTORY", "https://www.atg.se/game", {
        "races": [{"startTime": "2026-12-13T" + wall_time}],
    })
    registry, registry_pin = source("REGISTRY_BINDING", "https://example.org/registry", {
        "race_id": RACE, "selection_id": "1", "horse_id": "reviewed-horse", "source": "fixture",
        "source_version": "1", "atg_horse_id": 101, "snapshot_id": "exact-snapshot",
        "history_original_sha256": history["sha256"],
    })
    monkeypatch.setattr(admission_originals, "_REVIEWED_RECEIPTS", frozenset({history_pin, registry_pin}))
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps({"schema": "REVIEWED_MODEL_EVIDENCE_BUNDLE_V1", "races": [
        {"race_id": RACE, "identities": [{"registry": registry, "history": history}]},
    ]}))
    imported = [{"race_id": RACE, "source_ready": True}]
    if not agrees:
        with pytest.raises(ValueError, match="ADMISSION_INGRESS_ATG_START_CONFLICT"):
            load_reviewed_evidence(path, Store(), imported, now=NOW)
    else:
        evidence, = load_reviewed_evidence(path, Store(), imported, now=NOW)["identity_evidence"]
        assert evidence.snapshot_id == "exact-snapshot"
