import copy
import hashlib
import json
import shutil
from datetime import UTC, datetime, timedelta

import pytest

from hbi.atg_original_retention import (
    prepare_atg_original_directory,
    verify_atg_original_directory,
)
from hbi.prewatch_terminal import classify_collector_scope, finalize_collector_terminals

DAY = "2026-12-02"
NOW = datetime(2026, 12, 2, 20, 5, 27, tzinfo=UTC)
INDEX = {
    "date_oslo": DAY, "run_id": "TEST_ONLY",
    "snapshot_observed_utc": (NOW - timedelta(minutes=5)).isoformat(),
    "race_count": 2, "schedule_qa": {"completeness_certified": False},
    "race_queue": [
        {"meeting_id": "S1_NR_2026-12-02", "race_number": 1, "start_local": "20:00",
         "source_ready_snapshot": True},
        {"meeting_id": "S1_NR_2026-12-02", "race_number": 2, "start_local": "21:30",
         "source_ready_snapshot": True},
    ],
}


def classify(index):
    return classify_collector_scope(index, day=DAY, run_id="TEST_ONLY", now=NOW)


@pytest.mark.parametrize("change,status", [
    ("missing", "MISSING_PROVIDER_INPUT"), ("stale", "STALE_SOURCE"),
    ("future", "BLOCKED"), ("wrong_date", "BLOCKED"),
    ("duplicate", "INCOMPLETE_OR_AMBIGUOUS_FIELD"),
    ("unready", "INCOMPLETE_OR_AMBIGUOUS_FIELD"), ("unknown_empty", "BLOCKED"),
    ("verified_empty", "NO_PLANNED_RACES"), ("expired", "NO_REMAINING_BEFORE_CUTOFF"),
    ("bad_clock", "INCOMPLETE_OR_AMBIGUOUS_FIELD"),
    ("bad_number", "INCOMPLETE_OR_AMBIGUOUS_FIELD"),
])
def test_scope_negatives(change, status):
    i = copy.deepcopy(INDEX)
    if change == "missing":
        i = None
    elif change == "stale":
        i["snapshot_observed_utc"] = (NOW - timedelta(minutes=31)).isoformat()
    elif change == "future":
        i["snapshot_observed_utc"] = (NOW + timedelta(seconds=1)).isoformat()
    elif change == "wrong_date":
        i["date_oslo"] = "2026-12-01"
    elif change == "duplicate":
        i["race_queue"].append(i["race_queue"][0])
    elif change == "unready":
        for row in i["race_queue"]:
            row["source_ready_snapshot"] = False
    elif change in ("unknown_empty", "verified_empty"):
        i.update(race_queue=[], race_count=0)
        i["schedule_qa"]["completeness_certified"] = change == "verified_empty"
    elif change == "expired":
        for row in i["race_queue"]:
            row["start_local"] = "20:00"
    elif change == "bad_clock":
        i["race_queue"][0]["start_local"] = "99:99"
    elif change == "bad_number":
        i["race_queue"][0]["race_number"] = True
    report = classify(i)
    assert report["terminal_status"] == status
    assert not report["scope"] and not report["bet_authority"]


def test_exact_cutoff():
    i = copy.deepcopy(INDEX)
    i["race_queue"][1]["start_local"] = "21:09:27"
    assert classify(i)["terminal_status"] == "NO_REMAINING_BEFORE_CUTOFF"


def test_terminal_readback():
    report = classify(INDEX)
    assert report["terminal_status"] == "SOURCE_READY"
    assert not report["coverage_complete"]
    assert len(report["records"]) == 2
    race_id, = report["scope"]
    source = {"records": [{"race_id": race_id, "status": "SOURCE_READY_SNAPSHOT",
                           "source_ready": True}]}
    model = {"records": [{"race_id": race_id, "source_ready": True, "model_ready": False,
                          "reasons": ["IDENTITY_UNATTESTED"]}]}
    final = finalize_collector_terminals(report, source=source, model=model)
    assert final["terminal_status"] == "SOURCE_READY"
    assert final["records"][1]["model_terminal_status"] == "BLOCKED"
    model["records"][0].update(model_ready=True, model_run_id="TEST_ONLY", p_win={"1": 1.0})
    assert finalize_collector_terminals(report, source=source, model=model)["terminal_status"] == "MODEL_READY"
    model["records"].clear()
    with pytest.raises(ValueError, match="SCOPE_MISMATCH"):
        finalize_collector_terminals(report, source=source, model=model)


def setup_archive(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    return prepare_atg_original_directory(
        root, approval="TEST_ONLY", run_id="123", attempt="1",
        workspace=tmp_path / "work", temporary=tmp_path / "temp",
    )


def write_fixture(target):
    raw = b'{"fixture":true}'
    digest = hashlib.sha256(raw).hexdigest()
    blob = target / (digest + ".raw.json")
    blob.write_bytes(raw)
    receipt = {
        "body_sha256": digest, "body_file": blob.name, "http_status": 200,
        "original_body_retained": True, "source_status": "HTTP_SUCCESS",
        "race_id": "RIKSTOTO:S1_NR_2026-12-03:1", "role": "ATG_GAME",
        "source_uri": "https://www.atg.se/services/racinginfo/v1/api/games/vinnare_2026-12-03_5_1",
        "response_completed_at_utc": "2026-12-03T10:00:00+00:00",
    }
    raw = (json.dumps(receipt, sort_keys=True) + "\n").encode()
    path = target / (hashlib.sha256(raw).hexdigest() + ".receipt.json")
    path.write_bytes(raw)
    return blob, path


def test_private_restore(tmp_path):
    target = setup_archive(tmp_path)
    write_fixture(target)
    expected = verify_atg_original_directory(target)
    copied = tmp_path / "restored"
    shutil.copytree(target, copied)
    assert expected == verify_atg_original_directory(copied)
    assert expected["original_blobs"] == 1 and not expected["pit_certified"]


@pytest.mark.parametrize("case", ["body", "receipt", "orphan", "missing", "link"])
def test_corruption(tmp_path, case):
    target = setup_archive(tmp_path)
    blob, receipt = write_fixture(target)
    if case == "body":
        blob.write_bytes(b"bad")
    elif case == "receipt":
        receipt.write_bytes(b"bad")
    elif case == "orphan":
        (target / "unknown.raw.json").write_bytes(b"bad")
    elif case == "missing":
        blob.unlink()
    elif case == "link":
        blob.unlink()
        blob.symlink_to(receipt)
    with pytest.raises(ValueError):
        verify_atg_original_directory(target)


def test_empty_archive(tmp_path):
    assert verify_atg_original_directory(setup_archive(tmp_path))["status"] == "NO_ORIGINALS_CAPTURED"


@pytest.mark.parametrize("case", ["approval", "run", "public", "temporary", "workspace", "symlink"])
def test_retention_gate(tmp_path, case):
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    kwargs = {"approval": "TEST_ONLY", "run_id": "123", "attempt": "1",
              "workspace": tmp_path / "work", "temporary": tmp_path / "temp"}
    if case == "approval":
        kwargs["approval"] = ""
    elif case == "run":
        kwargs["run_id"] = "../bad"
    elif case == "public":
        root.chmod(0o755)
    elif case in ("temporary", "workspace"):
        kwargs[case] = root
    elif case == "symlink":
        link = tmp_path / "link"
        link.symlink_to(root)
        root = link
    with pytest.raises(ValueError):
        prepare_atg_original_directory(root, **kwargs)
