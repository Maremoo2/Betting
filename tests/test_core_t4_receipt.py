"""PIT-003A offline regression: no network and no live PIT claims."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import zipfile
from datetime import UTC, datetime, timedelta

import fitz
import pytest

from hbi.core_pit_roster_verification import VerifiedCollectorEvidence, attest_t4_receipt
from hbi.core_shadow_pilot import plan_t4_source_receipts
from hbi.core_t4_receipt import capture_one, digest, verify_collector_original
from hbi.providers.rikstoto import OriginalBytesFetchResult

START = datetime(2026, 11, 3, 11, 20, tzinfo=UTC)
T4 = START - timedelta(minutes=4)
EARLY = T4 - timedelta(seconds=35)
KEY = "S1_NR_2026-11-03"
RACE = "RIKSTOTO:S1_NR_2026-11-03:1"


def _target():
    return {
        "race_id": RACE, "raceday_key": KEY, "race_number": 1,
        "canonical_start_utc": START.isoformat(),
        "effective_t4_utc": T4.isoformat(),
        "earliest_source_start_utc": None,
    }


def _payloads(*, scratch=False, duplicate=False, clock=None, registration=None):
    names = [
        {"startNumber": 1, "horseName": "Aurora",
         "raceNumber": 1, "raceKey": KEY + "#1",
         "horseRegistrationNumber": registration or "12345", "isScratched": False},
        {"startNumber": 2 if not duplicate else 1, "horseName": "Brage",
         "raceNumber": 1, "raceKey": KEY + "#1",
         "horseRegistrationNumber": "67890", "isScratched": scratch},
    ]
    return {
        "racedays": {
            "result": [{
                "raceDayKey": KEY, "raceDayName": "Eskilstuna",
                "countryIsoCode": "SE", "trackCode": "S1", "sportType": "T",
                "races": [{"raceNumber": 1,
                           "startTime": (clock or START).isoformat()}],
            }],
        },
        "starts": {"success": True, "result": {"1": names}},
        "scratched": {"success": True, "result": {"1": [2] if scratch else []}},
    }


class FakeClient:
    def __init__(self, payloads, observed=EARLY, raw_override=None):
        self.payloads = payloads
        self.observed = observed
        self.raw_override = raw_override
        self.calls = []

    def _get(self, role):
        self.calls.append(role)
        body = json.dumps(self.payloads[role], sort_keys=True).encode()
        supplied = body if self.raw_override is None else self.raw_override
        return OriginalBytesFetchResult(
            url="https://www.rikstoto.no/api/" + role,
            payload=self.payloads[role], success=True, status_code=200,
            latency_ms=1, response_completed_at=self.observed,
            response_body_sha256=digest(body),
            raw_body=supplied,
        )

    def racedays(self, *, retain_raw_body=False):
        assert retain_raw_body is True
        return self._get("racedays")

    def starts(self, key, *, retain_raw_body=False):
        assert key == KEY and retain_raw_body is True
        return self._get("starts")

    def scratched(self, key, *, retain_raw_body=False):
        assert key == KEY and retain_raw_body is True
        return self._get("scratched")


def _capture(tmp_path, **kwargs):
    payloads = _payloads(
        scratch=kwargs.pop("scratch", False),
        duplicate=kwargs.pop("duplicate", False),
        clock=kwargs.pop("start_clock", None),
        registration=kwargs.pop("registration", None),
    )
    client = FakeClient(payloads, observed=kwargs.pop("observed", EARLY),
                        raw_override=kwargs.pop("raw_override", None))
    now = kwargs.pop("now", EARLY)
    assert not kwargs
    root = tmp_path / "capture"
    root.mkdir()
    report = capture_one(_target(), client=client, out=root,
                         clock=lambda: now, sleeper=lambda _: None)
    return report, client, root


def _model():
    return {
        "race": {"race_id": RACE}, "as_of_utc": (T4 - timedelta(minutes=8)).isoformat(),
        "report_created_at_utc": (T4 - timedelta(minutes=7)).isoformat(),
        "model_status": "MODEL_READY", "bet_authority": False,
        "run_kind": "PROSPECTIVE_ATTEMPT",
        "model_calculated_at_utc": (T4 - timedelta(minutes=7, seconds=1)).isoformat(),
        "source_audit": {
            "fundamental_observed_at_utc": (T4 - timedelta(minutes=9)).isoformat(),
        },
        "collector_source_evidence": {
            "finished_at_utc": (T4 - timedelta(minutes=9)).isoformat(),
        },
        "source_database_sha256": "0" * 64,
        "champion_p_sum": 1.0, "core004_p_sum": 1.0,
        "runners": [
            {"start_number": 1, "horse_name": "Aurora", "scratched": False,
             "history_source_uri": "https://www.atg.se/stats/12345"},
            {"start_number": 2, "horse_name": "Brage", "scratched": False,
             "history_source_uri": "https://www.atg.se/stats/67890"},
        ],
    }


def _archive():
    return {
        "race_id": RACE,
        "original_bytes_sha256_verified": True,
        "full_field_pdf_startlist_reconciled": True,
        "observed_at_utc": (T4 - timedelta(hours=3)).isoformat(),
        "origin_authenticated_independently": True,
        "version_identical_to_t4": True,
    }


def test_source_receipt_preserves_original_bytes_and_distinguishes_certification(tmp_path):
    report, client, path = _capture(tmp_path)
    assert report["status"] == "SOURCE_OBSERVED_BEFORE_T4"
    assert client.calls == ["racedays", "starts", "scratched"]
    assert report["pit_status"] == "PIT_NOT_CERTIFIED"
    for role, row in report["sources"].items():
        assert row["raw_sha256"] == digest((path / (role + ".raw.json")).read_bytes())
        assert row["source_published_at_utc"] is None
    assert "SOURCE_PUBLICATION_UNATTESTED" in report["blockers"]


def test_positive_offline_contract_and_negative_live_authority(tmp_path):
    receipt, _, directory = _capture(tmp_path)
    model = _model()
    raw = json.dumps(model, sort_keys=True).encode()
    positive = attest_t4_receipt(
        receipt, receipt_dir=directory, model_report=model, model_raw=raw,
        collector_archive=_archive(), provenance_mode="TEST_ONLY"
    )
    assert positive["status"] == "TEST_ONLY_CONTRACT_PASS"
    assert positive["model_report_sha256"] == hashlib.sha256(raw).hexdigest()
    assert positive["independent_pit_certified"] is False
    assert positive["bet_authority"] is False
    blocked = attest_t4_receipt(
        receipt, receipt_dir=directory, model_report=model, model_raw=raw,
        collector_archive=_archive(), provenance_mode="LIVE"
    )
    assert blocked["pit_status"] == "PIT_NOT_CERTIFIED"
    assert "INDEPENDENT_COLLECTOR_ORIGIN_GATE_NOT_WIRED" in blocked["blockers"]


@pytest.mark.parametrize(("mutate", "expected"), [
    ({"now": T4}, "MISSED_T4"),
    ({"observed": T4}, "RESPONSE_AFTER_T4"),
    ({"raw_override": b"wrong"}, "RAW_BODY_HASH_MISMATCH_OR_MISSING"),
    ({"duplicate": True}, "DUPLICATE_START_NUMBER"),
    ({"registration": "TMP999"}, "STABLE_CROSS_PROVIDER_ID_NOT_ATTESTED"),
    ({"start_clock": START - timedelta(minutes=2)}, "START_CLOCK_CONFLICT"),
])
def test_negative_source_captures(tmp_path, mutate, expected):
    report, client, _ = _capture(tmp_path, **mutate)
    assert expected in report["blockers"]
    assert report["status"] != "SOURCE_OBSERVED_BEFORE_T4"
    if expected == "MISSED_T4":
        assert not client.calls


def test_over_capacity_and_missing_known_future_roster():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE races
        (race_id TEXT,track TEXT,country TEXT,race_no INTEGER,
         start_time_utc TEXT,discipline TEXT)""")
    conn.execute("""CREATE TABLE provider_race_refs
        (race_id TEXT,provider TEXT,provider_raceday_key TEXT,discovered_at_utc TEXT)""")
    for race_no in (1, 2, 3):
        rid = "RIKSTOTO:S1_NR_2026-11-03:" + str(race_no)
        conn.execute("INSERT INTO races VALUES(?,?,?,?,?,?)",
                     (rid, "Eskilstuna", "SE", race_no,
                      START.isoformat(), "trot"))
        conn.execute("INSERT INTO provider_race_refs VALUES(?,?,?,?)",
                     (rid, "rikstoto", KEY, (T4 - timedelta(hours=4)).isoformat()))
    plan = plan_t4_source_receipts(
        conn, now=T4 - timedelta(minutes=2), max_races=1
    )
    assert len(plan["eligible"]) == 1
    assert sum(x["reason"] == "NOT_PROCESSED_CAPACITY" for x in plan["excluded"]) == 2


def test_missing_independent_archive_leaves_provenance_blocked(tmp_path):
    report, _, directory = _capture(tmp_path)
    model = _model()
    output = attest_t4_receipt(
        report, receipt_dir=directory, model_report=model,
        model_raw=json.dumps(model).encode(),
    )
    assert "COLLECTOR_ARCHIVE_UNAVAILABLE" in output["blockers"]
    assert not output["independent_pit_certified"]


def test_future_model_freeze_and_field_revision_fail_closed(tmp_path):
    report, _, directory = _capture(tmp_path)
    model = _model()
    model["report_created_at_utc"] = (T4 + timedelta(seconds=5)).isoformat()
    model["runners"][0]["scratched"] = True
    output = attest_t4_receipt(
        report, receipt_dir=directory,
        model_report=model, model_raw=json.dumps(model).encode(),
        collector_archive=_archive(), provenance_mode="TEST_ONLY",
    )
    assert "MODEL_ASOF_OR_FREEZE_AFTER_T4" in output["blockers"]
    assert "MODEL_ROSTER_NOT_T4_MATCHED" in output["blockers"]
    assert output["pit_status"] == "PIT_NOT_CERTIFIED"


def test_hash_tamper_cannot_replay(tmp_path):
    report, _, directory = _capture(tmp_path)
    (directory / "starts.raw.json").write_bytes(b"changed after capture")
    model = _model()
    result = attest_t4_receipt(
        report, receipt_dir=directory,
        model_report=model, model_raw=json.dumps(model).encode(),
        collector_archive=_archive(), provenance_mode="TEST_ONLY"
    )
    assert "ORIGINAL_RAW_HASH_MISMATCH" in result["blockers"]


def test_pending_near_t4_is_not_a_failed_run(tmp_path):
    client = FakeClient(_payloads())
    root = tmp_path / "capture"
    root.mkdir()
    report = capture_one(
        _target(), client=client, out=root,
        clock=lambda: T4 - timedelta(minutes=8),
        sleeper=lambda _: None,
    )
    assert report["status"] == "PENDING"
    assert "T4_NOT_YET_IN_CAPTURE_WINDOW" in report["blockers"]
    assert not client.calls


@pytest.mark.parametrize("oversleep", [False, True])
def test_observed_327_second_handoff_gap_is_bounded_and_never_backdated(tmp_path, oversleep):
    # Original 13356060955: 19:20:32.413975 -> T4 19:26:00.
    # This only replays scheduling delay on a TEST clock, never original PIT.
    now = T4 - timedelta(seconds=327.586025)
    sleeps = []
    client = FakeClient(_payloads(), observed=T4 - timedelta(seconds=60))

    def sleeper(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += timedelta(seconds=seconds + (61 if oversleep else 0))

    report = capture_one(_target(), client=client, out=tmp_path,
                         clock=lambda: now, sleeper=sleeper)
    assert sleeps == [267.586025]
    if oversleep:
        assert report["status"] == "BLOCKED"
        assert report["blockers"] == ["MISSED_T4"]
        assert client.calls == []
    else:
        assert report["status"] == "SOURCE_OBSERVED_BEFORE_T4"
        assert len(client.calls) == 3
    assert report["pit_status"] == "PIT_NOT_CERTIFIED"
    assert report["bet_authority"] is False


def _original_collector_fixture(tmp_path, receipt_dir, *, mismatch=False):
    root = tmp_path / "collector"
    folder = root / "output/daily/2026-11-03/20261103T060000000000Z"
    meeting = folder / "meetings" / KEY
    meeting.mkdir(parents=True)
    raw = (receipt_dir / "starts.raw.json").read_bytes()
    pdf_doc = fitz.open()
    page = pdf_doc.new_page()
    page.insert_text((72, 72), "Lop 1\nSTART KL. 12:20\n1 AURORA, Test\n2 BRAGE, Test")
    pdf = pdf_doc.tobytes()
    pdf_doc.close()
    source = meeting / "starts.raw.json"
    source.write_bytes(raw if not mismatch else b"altered original starts")
    (meeting / "full_program.pdf").write_bytes(pdf)
    prefix = "output/daily/2026-11-03/20261103T060000000000Z/meetings/" + KEY
    observed = (T4 - timedelta(hours=3)).isoformat()
    manifest = {
        "date_oslo": "2026-11-03", "status": "CAPTURED_UNVERIFIED",
        "meetings": [{
            "meeting_id": KEY, "is_multi_track_product": False,
            "listing_source": {"start_time": START.isoformat()},
            "startlist_pdf_audit": {
                "status": "MATCHED_AS_OF_SNAPSHOT",
                "verified_race_numbers": [1],
            },
        }],
        "requests": [
            {"url": "https://www.rikstoto.no/api/racedays/" + KEY + "/starts",
             "raw_path": prefix + "/starts.raw.json",
             "sha256": digest(raw), "at_utc": observed},
            {"url": "https://www.rikstoto.no/api/programdownload/ProgramPdf/Utvidet/" + KEY,
             "path": prefix + "/full_program.pdf",
             "sha256": digest(pdf), "at_utc": observed},
        ],
    }
    (folder / "manifest.json").write_text(json.dumps(manifest))
    origin = root / "provenance.json"
    origin.write_text(json.dumps({
        "source_repository": "Maremoo2/rikstoto-program-collector",
        "event": "schedule", "conclusion": "success",
        "workflow_name": "Daily Rikstoto full programs – 07 Oslo",
        "created_at_utc": (T4 - timedelta(hours=4)).isoformat(),
        "github_run_id": 123,
        "obtained_via_authenticated_gh_cli": True,
    }))
    return root, origin


def test_replay_original_collector_archive_supports_only_offline_contract(tmp_path):
    report, _, directory = _capture(tmp_path)
    root, origin = _original_collector_fixture(tmp_path, directory)
    evidence = verify_collector_original(root, origin, report)
    assert isinstance(evidence, VerifiedCollectorEvidence)
    assert evidence.version_identical_to_t4
    assert evidence.original_bytes_sha256_verified
    model = _model()
    output = attest_t4_receipt(
        report, receipt_dir=directory, model_report=model,
        model_raw=json.dumps(model).encode(),
        collector_archive=evidence, provenance_mode="TEST_ONLY"
    )
    assert output["status"] == "TEST_ONLY_CONTRACT_PASS"
    assert output["independent_pit_certified"] is False
    assert output["bet_authority"] is False


def test_original_collector_archive_hash_conflict_fails_closed(tmp_path):
    report, _, directory = _capture(tmp_path)
    root, origin = _original_collector_fixture(tmp_path, directory, mismatch=True)
    assert verify_collector_original(root, origin, report) is None


def test_missing_source_clock_and_conflicting_scratch_fail_closed(tmp_path):
    payloads = _payloads()
    payloads["scratched"]["result"]["1"] = [2]
    client = FakeClient(payloads)
    root = tmp_path / "scratch"
    root.mkdir()
    report = capture_one(
        _target(), client=client, out=root, clock=lambda: EARLY,
        sleeper=lambda _: None,
    )
    assert "SCRATCH_REVISION_CONFLICT" in report["blockers"]
    assert report["pit_status"] == "PIT_NOT_CERTIFIED"

    missing = FakeClient(_payloads(), observed=None)
    root_missing = tmp_path / "missing"
    root_missing.mkdir()
    second = capture_one(
        _target(), client=missing, out=root_missing, clock=lambda: EARLY,
        sleeper=lambda _: None,
    )
    assert "SOURCE_OBSERVATION_CLOCK_MISSING" in second["blockers"]
    assert second["status"] == "BLOCKED"


def test_future_fundamental_observation_never_pit_certified(tmp_path):
    receipt, _, directory = _capture(tmp_path)
    model = _model()
    model["source_audit"]["fundamental_observed_at_utc"] = (
        T4 + timedelta(seconds=1)
    ).isoformat()
    original, provenance = _original_collector_fixture(tmp_path, directory)
    evidence = verify_collector_original(original, provenance, receipt)
    assert isinstance(evidence, VerifiedCollectorEvidence)
    output = attest_t4_receipt(
        receipt, receipt_dir=directory,
        model_report=model, model_raw=json.dumps(model).encode(),
        collector_archive=evidence, provenance_mode="TEST_ONLY",
    )
    assert "FUTURE_OR_MISSING_FUNDAMENTAL_OBSERVATION" in output["blockers"]
    assert not output["independent_pit_certified"]


@pytest.mark.parametrize(
    ("action", "statuses", "certified"),
    [
        ("capture", ["BLOCKED"], 0),
        ("capture", [], 0),
        ("attest", ["PIT_NOT_CERTIFIED"], 0),
        ("attest", [], 0),
        ("attest", ["INDEPENDENT_PIT_CERTIFIED", "PIT_NOT_CERTIFIED",
                    "TEST_ONLY_CONTRACT_PASS"], 1),
        ("attest", ["TEST_ONLY_CONTRACT_PASS", "PIT_NOT_CERTIFIED"], 0),
    ],
)
def test_cli_counts_capture_records_or_assessed_attestations(
    monkeypatch, capsys, tmp_path, action, statuses, certified,
):
    """CLI counts assessments without promoting a contract pass to PIT/BET."""
    from hbi import core_t4_receipt as cli

    if action == "capture":
        result = {
            "schema": "PIT_T4_CAPTURE_INDEX_V1",
            "records": [{"status": status} for status in statuses],
            "bet_authority": False,
        }
        monkeypatch.setattr(cli, "run_source_capture", lambda db, out: result)
        argv = ["pit-t4", "capture", "--db", str(tmp_path / "db.sqlite"),
                "--out", str(tmp_path / "capture")]
    else:
        result = {
            "schema": "PIT_T4_ATTESTATION_INDEX_V1",
            "results": [{"pit_status": status} for status in statuses],
            "pit_certified_count": certified,
            "bet_authority": False,
        }
        monkeypatch.setattr(cli, "run_attestation", lambda *args, **kwargs: result)
        argv = [
            "pit-t4", "attest", "--receipts", str(tmp_path / "receipts"),
            "--model-reports", str(tmp_path / "models"),
            "--out", str(tmp_path / "attestation"),
        ]
    monkeypatch.setattr("sys.argv", argv)

    cli.main()

    assert json.loads(capsys.readouterr().out) == {
        "schema": result["schema"],
        "bet_authority": False,
        "captures": len(statuses),
        "certified": certified,
    }


@pytest.mark.parametrize("source_kind", [
    "absolute_outside", "parent_traversal", "other_meeting", "symlink_parent",
])
def test_collector_cross_meeting_or_traversing_original_is_never_authenticated(
    tmp_path, source_kind,
):
    """Negative original-byte replay: valid SHA cannot legalize wrong origin.

    Before this fix verify_collector_original returned VERIFIED for ALL FOUR
    of these fixtures: it trusted any existing source path with matching SHA.
    """
    receipt, _, capture_dir = _capture(tmp_path)
    root, provenance = _original_collector_fixture(tmp_path, capture_dir)
    manifest_path = next(root.glob("**/manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    original_starts = (capture_dir / "starts.raw.json").read_bytes()
    outside = tmp_path / "outside_starts.raw.json"
    outside.write_bytes(original_starts)
    meeting_dir = manifest_path.parent / "meetings" / KEY

    if source_kind == "absolute_outside":
        malicious = str(outside)
    elif source_kind == "parent_traversal":
        malicious = "../outside_starts.raw.json"
    elif source_kind == "other_meeting":
        other = manifest_path.parent / "meetings" / "UNRELATED_NR_2026-11-03"
        other.mkdir(parents=True)
        target = other / "starts.raw.json"
        target.write_bytes(original_starts)
        malicious = target.relative_to(root).as_posix()
    else:
        link = meeting_dir / "linked"
        link.symlink_to(tmp_path, target_is_directory=True)
        malicious = (link / "outside_starts.raw.json").relative_to(root).as_posix()

    # Same original bytes, same SHA, legitimate listed manifest receipt;
    # only path provenance is forged or cross-bound to the wrong meeting.
    manifest["requests"][0]["raw_path"] = malicious
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert verify_collector_original(root, provenance, receipt) is None


def test_collector_verified_meeting_path_still_passes_original_qa(tmp_path):
    """Existing canonical physical meeting path remains source-attestable."""
    receipt, _, capture_dir = _capture(tmp_path)
    root, provenance = _original_collector_fixture(tmp_path, capture_dir)
    result = verify_collector_original(root, provenance, receipt)
    assert isinstance(result, VerifiedCollectorEvidence)
    assert result.origin_authenticated_independently is True
    assert result.full_field_pdf_startlist_reconciled is True
    assert result.version_identical_to_t4 is True
    assert result.race_id == RACE

def test_t4_capacity_prefers_nordic_race_over_earlier_french_race():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE races (race_id, track, country, race_no, start_time_utc, discipline)")
    conn.execute("CREATE TABLE provider_race_refs (race_id, provider, provider_raceday_key, discovered_at_utc)")
    for rid, country, start in (
        ("FR", "FR", START - timedelta(seconds=30)),
        ("SE", "SE", START),
        ("NO", "NO", START + timedelta(seconds=30)),
    ):
        conn.execute("INSERT INTO races VALUES(?,?,?,?,?,?)", (rid, rid, country, 1, start.isoformat(), "trot"))
        conn.execute("INSERT INTO provider_race_refs VALUES(?,?,?,?)",
                     (rid, "rikstoto", rid, (T4 - timedelta(hours=1)).isoformat()))
    plan = plan_t4_source_receipts(conn, now=T4 - timedelta(minutes=2), max_races=1)
    assert [r["race_id"] for r in plan["eligible"]] == ["SE"]
    assert {r["race_id"] for r in plan["excluded"] if r["reason"] == "NOT_PROCESSED_CAPACITY"} == {"NO", "FR"}


def _authenticated_zip_fixture(tmp_path, receipt_dir):
    from hbi.collector_handoff import COLLECTOR_WORKFLOW_ID, SOURCE_REPO

    root, origin = _original_collector_fixture(tmp_path, receipt_dir)
    manifest = next(root.glob("**/manifest.json"))
    data = json.loads(manifest.read_bytes())
    for row in data["requests"]:
        row["raw_readback_verified"] = True
        row["status"] = "JSON_OK" if row["url"].endswith("/starts") else "PDF_OK"
    manifest.write_text(json.dumps(data))
    origin.write_text(json.dumps({"github_run_id": 123}))
    archive = tmp_path / "collector.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for path in sorted(root.rglob("*")):
            if path.is_file() and path != origin:
                zf.write(path, path.relative_to(root).as_posix())
    raw = archive.read_bytes()
    created = (T4 - timedelta(hours=4)).isoformat()
    uploaded = (T4 - timedelta(hours=2)).isoformat()
    completed = (T4 - timedelta(hours=1)).isoformat()
    run = {
        "id": 123, "name": "Daily Rikstoto full programs – 07 Oslo",
        "event": "workflow_dispatch", "workflow_id": COLLECTOR_WORKFLOW_ID,
        "path": ".github/workflows/rikstoto-morning.yml", "head_branch": "main",
        "head_sha": "a" * 40, "status": "completed", "conclusion": "success",
        "created_at": created, "updated_at": completed,
        "actor": {"id": 41898282, "login": "github-actions[bot]"},
        "repository": {"id": 12, "full_name": SOURCE_REPO},
        "head_repository": {"id": 12, "full_name": SOURCE_REPO},
    }
    artifact = {
        "id": 456, "name": "rikstoto-morning-programs", "expired": False,
        "created_at": uploaded, "updated_at": uploaded,
        "digest": "sha256:" + digest(raw), "size_in_bytes": len(raw),
        "workflow_run": {"id": 123, "repository_id": 12, "head_repository_id": 12,
                         "head_branch": "main", "head_sha": "a" * 40},
    }
    return origin, run, artifact, raw


def _mock_authenticated_api(monkeypatch, run, artifact, raw):
    import hbi.core_t4_receipt as module

    def fetch(endpoint):
        if endpoint.endswith("/runs/123"):
            return json.dumps(run).encode()
        if endpoint.endswith("/runs/123/artifacts?per_page=100"):
            return json.dumps({"total_count": 1, "artifacts": [artifact]}).encode()
        if endpoint.endswith("/artifacts/456/zip"):
            return raw
        raise AssertionError(endpoint)

    monkeypatch.setattr(module, "_github_bytes", fetch)


def test_authenticated_bot_dispatch_replays_origin_but_never_waives_identity(tmp_path, monkeypatch):
    from hbi.core_t4_receipt import recover_authenticated_collector, verify_live_collector_original

    receipt, _, directory = _capture(tmp_path)
    locator, run, artifact, raw = _authenticated_zip_fixture(tmp_path, directory)
    _mock_authenticated_api(monkeypatch, run, artifact, raw)
    recovered, status = recover_authenticated_collector(locator)
    assert status == "AUTHENTICATED_ZIP_RECOVERED"
    evidence, status = verify_live_collector_original(recovered, receipt, directory)
    assert status == "AUTHENTICATED_COLLECTOR_ORIGIN_VERIFIED"
    assert evidence.archive_sha256 == digest(raw)
    assert evidence.starts_sha256 == receipt["sources"]["starts"]["raw_sha256"]
    result = attest_t4_receipt(
        receipt, receipt_dir=directory, model_report=None, model_raw=None,
        collector_archive=evidence, provenance_mode="LIVE",
    )
    assert result["collector_origin_verified"] is True
    assert result["pit_status"] == "PIT_NOT_CERTIFIED"
    assert "INDEPENDENT_COLLECTOR_ORIGIN_GATE_NOT_WIRED" not in result["blockers"]
    assert "IDENTITY_CROSS_PROVIDER_NOT_ATTESTED" in result["blockers"]
    assert "FROZEN_MODEL_REPORT_NOT_AVAILABLE" in result["blockers"]


@pytest.mark.parametrize("mutation", ["hash", "actor", "late", "race", "version", "scratch"])
def test_authenticated_origin_negative_cases(tmp_path, monkeypatch, mutation):
    from hbi.core_t4_receipt import recover_authenticated_collector, verify_live_collector_original

    receipt, _, directory = _capture(tmp_path)
    locator, run, artifact, raw = _authenticated_zip_fixture(tmp_path, directory)
    if mutation == "hash":
        artifact["digest"] = "sha256:" + "0" * 64
    elif mutation == "actor":
        run["actor"] = {"id": 1, "login": "unapproved"}
    elif mutation == "late":
        artifact["updated_at"] = T4.isoformat()
    elif mutation == "race":
        receipt["race_id"] = RACE + "-other"
    elif mutation == "version":
        path = directory / "starts.raw.json"
        path.write_bytes(path.read_bytes() + b" ")
        receipt["sources"]["starts"]["raw_sha256"] = digest(path.read_bytes())
    elif mutation == "scratch":
        path = directory / "scratched.raw.json"
        path.write_bytes(json.dumps({"success": True, "result": {"1": [2]}}).encode())
        receipt["sources"]["scratched"]["raw_sha256"] = digest(path.read_bytes())
    _mock_authenticated_api(monkeypatch, run, artifact, raw)
    recovered, _ = recover_authenticated_collector(locator)
    evidence, _ = verify_live_collector_original(recovered, receipt, directory)
    assert evidence is None


def test_offline_typed_evidence_cannot_grant_live_origin(tmp_path):
    receipt, _, directory = _capture(tmp_path)
    root, provenance = _original_collector_fixture(tmp_path, directory)
    evidence = verify_collector_original(root, provenance, receipt)
    assert isinstance(evidence, VerifiedCollectorEvidence)
    result = attest_t4_receipt(
        receipt, receipt_dir=directory, model_report=None, model_raw=None,
        collector_archive=evidence, provenance_mode="LIVE",
    )
    assert not result["collector_origin_verified"]
    assert "INDEPENDENT_COLLECTOR_ORIGIN_GATE_NOT_WIRED" in result["blockers"]
