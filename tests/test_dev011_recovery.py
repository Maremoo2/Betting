"""Local deterministic transport tests. Only the pinned outage ZIP is authentic."""
from __future__ import annotations

import io
import json
import os
import sqlite3
from pathlib import Path
from zipfile import ZipFile

import pytest

from hbi.dev011_coverage import pinned_official, sha
from hbi.dev011_recovery import APIError, Budget, Deferred, Recovery
from hbi.mvp016_inventory_guard import inventory_status
from hbi.state_artifact import private_pilot_recovery

REPO = "Maremoo2/Betting"
EVIDENCE = Path(os.environ.get("DEV011_RECOVERY_EVIDENCE", str(Path(__file__).resolve().parents[1] / "evidence")))


def evidence_bytes(name):
    path = EVIDENCE / name
    if not path.is_file():
        pytest.skip("Pinned authentic evidence not supplied; see DEV011_RECOVERY_EVIDENCE")
    return path.read_bytes()


def archive(members):
    stream = io.BytesIO()
    with ZipFile(stream, "w") as bundle:
        for name, body in members.items():
            bundle.writestr(name, body)
    return stream.getvalue()


def model_archive():
    frozen = b'{"run_kind":"PROSPECTIVE_ATTEMPT","bet_authority":false}'
    index = {"schema": "BET_MVP_002_FIXED_COHORT_INDEX_V1", "bet_authority": False,
             "processed": [{"directory": "bet-mvp-shadow/race-001", "report_sha256": sha(frozen)}]}
    return archive({"cohort-index.json": json.dumps(index), "race-001/shadow.json": frozen}), frozen


def result_archive():
    race = "RIKSTOTO:TEST_NR_2026-12-01:1"
    originals = {"complete": b'{"success":true,"result":{"isComplete":true}}',
                 "raceday": b'{"success":true,"result":{"finalOdds":{}}}'}
    receipts = [{"role": role, "http_status": 200, "error_kind": None, "raw_sha256": sha(body),
                 "source_uri": "https://www.rikstoto.no/api/test-fixture",
                 "observed_at_utc": "2026-12-01T20:00:00Z"} for role, body in originals.items()]
    index = {"schema": "DEV009_PROSPECTIVE_OUTCOME_SCORECARD_V1", "bet_authority": False,
             "v33_evaluator_called": False, "records": [{"status": "EVALUABLE_RESEARCH_ONLY",
             "race_id": race, "source_model_original_sha256": "b" * 64, "bet_authority": False,
             "original_result_receipts": receipts}]}
    folder = "official-" + sha(race.encode())[:16]
    return archive({"index.json": json.dumps(index), **{f"{folder}/{k}.raw.json": v for k, v in originals.items()}}), race


def artifact(aid, run, body, *, kind="model", expired=False, branch="main", created="2026-12-01T01:00:00Z"):
    name = "bet-mvp-shadow" if kind == "model" else "dev009-outcome-scorecards"
    return {"id": aid, "name": f"{name}-{run}", "workflow_run": {"id": run, "head_branch": branch},
            "digest": "sha256:" + sha(body), "created_at": created, "expired": expired}


def unrelated(aid):
    return {"id": aid, "name": "unrelated"}


class FakeGitHub:
    def __init__(self, rows, bodies, *, remaining=1000):
        self.rows, self.bodies = rows, bodies
        self.remaining = remaining
        self.calls = []
        self.overrides = {}

    def get(self, endpoint):
        self.calls.append(endpoint)
        if endpoint == "rate_limit":
            return json.dumps({"resources": {"core": {"remaining": self.remaining}}}).encode()
        self.remaining -= 1
        if endpoint.endswith("/zip"):
            aid = int(endpoint.split("/")[-2])
            value = self.bodies.get(aid, APIError("HTTP_404"))
            if isinstance(value, Exception):
                raise value
            return value
        number = int(endpoint.rsplit("page=", 1)[1])
        page = self.overrides.get(number, {"total_count": len(self.rows),
                                         "artifacts": self.rows[(number - 1) * 100:number * 100]})
        return json.dumps(page).encode()

    @property
    def downloads(self):
        return [int(x.split("/")[-2]) for x in self.calls if x.endswith("/zip")]


def test_interrupted_restart_and_existing_finalizer(tmp_path):
    model, frozen = model_archive()
    result, race = result_archive()
    rows = [artifact(10, 20, model), *[unrelated(i) for i in range(1000, 1199)], artifact(11, 21, result, kind="result")]
    api = FakeGitHub(rows, {10: model, 11: result})
    root = tmp_path / "state"
    prior_scorecard = tmp_path / "prior-scorecard/index.json"
    prior_scorecard.parent.mkdir()
    prior_scorecard.write_bytes(b'{"status":"previously-valid"}\n')
    prior_scorecard_sha = sha(prior_scorecard.read_bytes())
    with Recovery(root, REPO) as recovery:
        first = recovery.sync(api, max_calls=4, scan_pages=1)
        assert first["next_scan_page"] == 2 and first["states"] == {"VERIFIED": 1}
        assert first["last_window"]["api_calls"] == 4
        assert first["persistent_recovery_ready"] is False
        assert recovery.export(tmp_path / "partial")["coverage_complete"] is False
        assert not (tmp_path / "partial/scorecard/index.json").exists()
        diag = json.loads((tmp_path / "partial/scorecard/source-unavailable.json").read_bytes())
        assert diag["cumulative_physical_races"] is None
        assert sha(prior_scorecard.read_bytes()) == prior_scorecard_sha
    api.remaining = 100
    with Recovery(root, REPO) as recovery:
        report = recovery.sync(api, max_calls=10, scan_pages=1)
        assert report["last_window"]["api_calls"] == 1
        assert report["last_window"]["terminal"] == "DEV011_API_BUDGET_RESERVED_FOR_LIVE_STATE"
        assert report["next_scan_page"] == 2
    api.remaining = 1000
    with Recovery(root, REPO) as recovery:
        second = recovery.sync(api, max_calls=12, scan_pages=2)
        assert second["states"] == {"VERIFIED": 2}
        assert second["last_window"]["api_calls"] == 8
        assert second["persistent_recovery_ready"] is False
        assert second["next_scan_page"] == 1
    with Recovery(root, REPO) as recovery:
        last = recovery.sync(api, max_calls=12, scan_pages=3)
        assert last["last_window"]["api_calls"] == 6
        assert last["persistent_recovery_ready"] is True
        assert last["coverage_complete"] is False  # Recovery progress is not finalization.
        output = recovery.export(tmp_path / "complete")
        assert output["coverage_complete"] is True
        assert output["recovered_artifacts"] == 2
        assert output["persistent_recovery_ready"] is True
        assert inventory_status(output)[0] is True
        assert not (tmp_path / "complete/scorecard/index.json").exists()  # Never generates scores itself.
        assert (tmp_path / "complete/models/20/race-001/shadow.json").read_bytes() == frozen
        assert race in pinned_official(tmp_path / "complete/results")[0]
    assert api.downloads == [10, 11]
    assert len(api.calls) == 19
    print("MEASURED_RESUME", json.dumps({"windows": [4, 1, 8, 6], "total_calls": len(api.calls),
                                         "data_gets": sum(x != "rate_limit" for x in api.calls),
                                         "downloads": api.downloads, "redownloads": 0}))


def test_private_state_lifecycle_roundtrips_and_preserves_checkpoint(tmp_path):
    root = tmp_path / "recovery"
    with Recovery(root, REPO) as recovery:
        recovery.seed(b'[]')
        before = recovery.report()
    private = tmp_path / "private"
    private.mkdir()
    archive_sha = private_pilot_recovery(private, root, publish=True)
    archive = private / "core003-dev011-recovery.zip"
    original_archive = archive.read_bytes()
    assert sha(original_archive) == archive_sha

    restored_root = tmp_path / "next-run/dev011-recovery"
    assert private_pilot_recovery(private, restored_root) == archive_sha
    with Recovery(restored_root, REPO) as restored:
        assert restored.report() == before

    altered = io.BytesIO()
    with ZipFile(io.BytesIO(original_archive)) as source:
        member = next(name for name in source.namelist()
                      if name != "recovery-manifest.json")
        with ZipFile(altered, "w") as target:
            for name in source.namelist():
                body = source.read(name)
                target.writestr(name, body + b"tamper" if name == member else body)
    corrupted = altered.getvalue()
    archive.write_bytes(corrupted)
    target_root = tmp_path / "corrupt-restore"
    with pytest.raises(ValueError, match="CORE003_RECOVERY_ARCHIVE_SHA_MISMATCH"):
        private_pilot_recovery(private, target_root)
    assert not target_root.exists()
    assert restored_root.joinpath("recovery.sqlite").is_file()

    archive.write_bytes(original_archive)
    (root / "recovery.sqlite").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="CORE003_RECOVERY_DATABASE_INTEGRITY_FAILED"):
        private_pilot_recovery(private, root, publish=True)
    assert archive.read_bytes() == original_archive


def test_private_state_lifecycle_missing_checkpoint_is_first_run(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    assert private_pilot_recovery(private, tmp_path / "new-checkpoint") is None
    assert not (private / "core003-dev011-recovery.zip").exists()


def test_core003_workflow_restores_and_persists_bounded_recovery_sidecar():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/core-003-shadow-pilot.yml"
    text = workflow.read_text()
    assert "private_pilot_recovery" in text
    step = text.split("- name: Resume bounded DEV-011 original recovery", 1)[1]
    step = step.split("  outcome-research:", 1)[0]
    assert "steps.restore.outcome == 'success'" in step
    assert "github.event.repository.private" in step
    assert "sync-scheduled --max-calls 48" in step
    assert "sync --max-calls 12 --scan-pages 0" in step
    assert "export-subset --target" in step
    assert "uses: actions/upload-artifact" not in step
    assert text.index("Freeze read-only Champion") < text.index("Resume bounded DEV-011")
    assert "publish=True" in step
    assert "continue-on-error: true" in step
    assert "GH_TOKEN: ${{ github.token }}" in step


def test_concurrent_creation_and_late_old_run_discovery(tmp_path):
    body, _ = model_archive()
    initial = [artifact(10, 20, body), *[unrelated(i) for i in range(1000, 1101)]]
    api = FakeGitHub(initial, {10: body, 11: body, 12: body})
    with Recovery(tmp_path / "state", REPO) as recovery:
        recovery.sync(api, max_calls=4, scan_pages=1)
    # New head artifact and a late artifact belonging to an older run on the tail.
    api.rows = [artifact(11, 21, body), *initial, artifact(12, 19, body, created="2026-10-01T00:00:00Z")]
    with Recovery(tmp_path / "state", REPO) as recovery:
        interrupted = recovery.sync(api, max_calls=12, scan_pages=1)
        assert interrupted["last_scan_error"] == "ARTIFACT_PAGINATION_CONCURRENT_CHANGE"
        assert interrupted["discovered_originals"] == 3
        assert interrupted["states"] == {"VERIFIED": 3}
        assert not interrupted["persistent_recovery_ready"]
        assert recovery.export(tmp_path / "blocked")["coverage_complete"] is False
        recovery.sync(api, max_calls=10, scan_pages=2)
        final = recovery.sync(api, max_calls=10, scan_pages=2)
        assert final["persistent_recovery_ready"] is True
        assert recovery.export(tmp_path / "reconciled")["recovered_artifacts"] == 3
    assert api.downloads == [10, 12, 11]


def test_short_page_does_not_abandon_historical_tail(tmp_path):
    body, _ = model_archive()
    rows = [unrelated(i) for i in range(1000, 1201)] + [artifact(10, 20, body)]
    api = FakeGitHub(rows, {10: body})
    api.overrides[1] = {"total_count": 202, "artifacts": rows[:99]}
    with Recovery(tmp_path / "state", REPO) as recovery:
        result = recovery.sync(api, max_calls=10, scan_pages=3)
        assert result["last_scan_error"] == "INCOMPLETE_ARTIFACT_PAGINATION"
        assert result["states"] == {"VERIFIED": 1}
        assert not result["persistent_recovery_ready"]


def test_duplicate_page_ids_are_not_admitted_as_complete(tmp_path):
    body, _ = model_archive()
    rows = [artifact(10, 20, body), *[unrelated(i) for i in range(1000, 1100)]]
    api = FakeGitHub(rows, {10: body})
    api.overrides[2] = {"total_count": 101, "artifacts": [rows[0]]}
    with Recovery(tmp_path / "state", REPO) as recovery:
        report = recovery.sync(api, max_calls=10, scan_pages=2)
        assert report["last_scan_error"] == "ARTIFACT_DUPLICATE_OR_INVALID_ID"
        assert report["states"] == {"VERIFIED": 1}
        assert not report["persistent_recovery_ready"]


@pytest.mark.parametrize("mutation", ["digest", "branch", "slot"])
def test_contradictory_identities_block(tmp_path, mutation):
    body, _ = model_archive()
    item = artifact(10, 20, body)
    api = FakeGitHub([item], {10: body, 11: body})
    with Recovery(tmp_path / "state", REPO) as recovery:
        recovery.sync(api, max_calls=6, scan_pages=1)
        if mutation == "digest":
            api.rows = [{**item, "digest": "sha256:" + "a" * 64}]
        elif mutation == "branch":
            api.rows = [artifact(10, 20, body, branch="test")]
        else:
            api.rows = [item, artifact(11, 20, body)]
        result = recovery.sync(api, max_calls=6, scan_pages=1)
        assert result["states"]["CONFLICT"] >= 1
        assert not result["persistent_recovery_ready"]
        assert result["issues"]
    assert api.downloads == [10]


def test_expired_absent_and_unavailable_remain_explicit(tmp_path):
    body, _ = model_archive()
    rows = [artifact(10, 20, body, expired=True), artifact(11, 21, body), artifact(12, 22, body)]
    api = FakeGitHub(rows, {12: body})
    with Recovery(tmp_path / "state", REPO) as recovery:
        first = recovery.sync(api, max_calls=10, scan_pages=1)
        assert first["states"] == {"EXPIRED": 1, "UNAVAILABLE": 1, "VERIFIED": 1}
        api.rows = rows[:2]  # The retained verified ZIP is absent upstream; never discard it.
        second = recovery.sync(api, max_calls=10, scan_pages=1)
        assert second["absent_from_last_valid_scan"] == 1
        assert second["states"]["VERIFIED"] == 1
        assert not second["persistent_recovery_ready"]
    assert 10 not in api.downloads and api.downloads.count(12) == 1


def test_cached_expired_original_reused_with_original_digest_and_readback(tmp_path):
    body, _ = model_archive()
    api = FakeGitHub([artifact(10, 20, body)], {10: body})
    with Recovery(tmp_path / "state", REPO) as recovery:
        recovery.sync(api, max_calls=6, scan_pages=1)
        api.rows = [artifact(10, 20, body, expired=True)]
        recovery.sync(api, max_calls=6, scan_pages=1)
        result = recovery.sync(api, max_calls=6, scan_pages=1)
        assert result["states"] == {"VERIFIED": 1}
        assert result["provider_expired"] == 1
        assert result["persistent_recovery_ready"]
        assert recovery.read_blob(sha(body)) == body
        report = recovery.export(tmp_path / "export")
        assert report["coverage_complete"]
        assert report["selected_artifacts"][0]["expired"] is True
        assert report["selected_artifacts"][0]["retained_cache_zip_sha256"] == sha(body)
    assert api.downloads == [10]


def test_unavailable_retry_succeeds_without_retrying_verified(tmp_path):
    body, _ = model_archive()
    api = FakeGitHub([artifact(10, 20, body)], {})
    with Recovery(tmp_path / "state", REPO) as recovery:
        assert recovery.sync(api, max_calls=4, scan_pages=1)["states"] == {"UNAVAILABLE": 1}
    api.bodies[10] = body
    with Recovery(tmp_path / "state", REPO) as recovery:
        assert recovery.sync(api, max_calls=2, scan_pages=0)["states"] == {"VERIFIED": 1}
        recovery.sync(api, max_calls=4, scan_pages=0)
    assert api.downloads == [10, 10]


@pytest.mark.parametrize("mode", ["digest_mismatch", "not_zip", "unsafe_zip"])
def test_corrupt_archives_not_recovered(tmp_path, mode):
    body, _ = model_archive()
    download = b"not a zip" if mode != "unsafe_zip" else archive({"../escape": "bad"})
    expected = body if mode == "digest_mismatch" else download
    api = FakeGitHub([artifact(10, 20, expected)], {10: download})
    with Recovery(tmp_path / "state", REPO) as recovery:
        report = recovery.sync(api, max_calls=4, scan_pages=1)
        assert report["states"] == {"CORRUPT": 1}
        assert not report["persistent_recovery_ready"]
    assert not (tmp_path / "escape").exists()


def test_tampered_cached_bytes_block_after_restart(tmp_path):
    body, _ = model_archive()
    api = FakeGitHub([artifact(10, 20, body)], {10: body})
    root = tmp_path / "state"
    with Recovery(root, REPO) as recovery:
        recovery.sync(api, max_calls=4, scan_pages=1)
        recovery.sync(api, max_calls=4, scan_pages=1)
        recovery.path(sha(body)).write_bytes(body + b"tampered")
    with Recovery(root, REPO) as recovery:
        assert recovery.report()["states"] == {"CORRUPT": 1}
        output = recovery.export(tmp_path / "blocked")
        assert output["coverage_complete"] is False
        assert not inventory_status(output)[0]
    assert api.downloads == [10]


def test_two_valid_scans_but_original_outage_still_blocks(tmp_path):
    # Actual GitHub source-unavailable ZIP 15608267605, exact earlier pinned digest.
    body = evidence_bytes("dev009-source-unavailable-46887148810.zip")
    assert sha(body) == "237f86a84039a07520a524fca5cfe92ba31f2f298ab2c2dae824d98397ac365a"
    model, _ = model_archive()
    api = FakeGitHub([artifact(15608267605, 46887148810, body, kind="result"), artifact(10, 20, model)],
                     {15608267605: body, 10: model})
    with Recovery(tmp_path / "state", REPO) as recovery:
        recovery.sync(api, max_calls=6, scan_pages=1)
        result = recovery.sync(api, max_calls=6, scan_pages=1)
        assert result["persistent_recovery_ready"] is True  # ZIP recovery only.
        report = recovery.export(tmp_path / "blocked")
        assert report["coverage_complete"] is False
        assert report["persistent_recovery_ready"] is False
        assert report["missing_originals"]
        assert not (tmp_path / "blocked/scorecard/index.json").exists()
        diagnostic = json.loads((tmp_path / "blocked/scorecard/source-unavailable.json").read_bytes())
        assert diagnostic["cumulative_physical_races"] is None
        assert diagnostic["scorecard_generated"] is False
    assert api.downloads.count(15608267605) == 1


def test_actual_outage_manifest_guard_unchanged():
    body = evidence_bytes("dev011-manifest-46887148810.zip")
    assert sha(body) == "c097833f90b4e4f80b067d5cc97a7f52b0afdacc68341a7a37ab4087233c663a"
    with ZipFile(io.BytesIO(body)) as bundle:
        name = next(n for n in bundle.namelist() if n.endswith("manifest.json"))
        doc = json.loads(bundle.read(name))
    assert inventory_status(doc) == (False, "PAGINATED_GITHUB_INVENTORY_UNAVAILABLE")


def test_seed_partial_capture_is_not_an_attestation(tmp_path):
    body, _ = model_archive()
    page = {"total_count": 21799, "artifacts": [artifact(10, 20, body)]}
    with Recovery(tmp_path / "state", REPO) as recovery:
        recovery.seed(json.dumps([page, page]).encode())
        assert recovery.report()["discovered_originals"] == 1
        assert recovery.report()["retained_universe_count"] is None
        assert recovery.report()["persistent_recovery_ready"] is False


def test_no_2025_archive_download(tmp_path):
    body, _ = model_archive()
    api = FakeGitHub([artifact(10, 20, body, created="2025-12-31T00:00:00Z")], {10: body})
    with Recovery(tmp_path / "state", REPO) as recovery:
        assert recovery.sync(api, max_calls=8, scan_pages=1)["states"] == {"SCOPE_BLOCKED": 1}
    assert not api.downloads


def test_single_writer_lock_released_on_close(tmp_path):
    with Recovery(tmp_path / "state", REPO), pytest.raises(sqlite3.OperationalError):
        Recovery(tmp_path / "state", REPO)
    with Recovery(tmp_path / "state", REPO):
        pass


@pytest.mark.parametrize("remaining", [0, 99, 100, "unknown"])
def test_api_headroom(remaining):
    api = FakeGitHub([], {}, remaining=remaining)
    with pytest.raises(Deferred):
        Budget(api, 6).get("test")
    assert api.calls == ["rate_limit"]


def test_rate_limited_download_stops_window(tmp_path):
    body, _ = model_archive()
    api = FakeGitHub([artifact(10, 20, body), artifact(11, 21, body)],
                     {10: APIError("HTTP_403"), 11: body})
    with Recovery(tmp_path / "state", REPO) as recovery:
        result = recovery.sync(api, max_calls=20, scan_pages=1)
        assert result["states"] == {"PENDING": 1, "UNAVAILABLE": 1}
        assert result["last_window"]["terminal"] == "DEV011_DOWNLOAD_RATE_LIMIT"
    assert api.downloads == [10]


def test_previously_verified_original_disappears_from_provider(tmp_path):
    body, _ = model_archive()
    api = FakeGitHub([artifact(10, 20, body)], {10: body})
    with Recovery(tmp_path / "state", REPO) as recovery:
        recovery.sync(api, max_calls=6, scan_pages=1)
        api.rows = []
        recovery.sync(api, max_calls=6, scan_pages=1)
        result = recovery.sync(api, max_calls=6, scan_pages=1)
        assert result["retained_universe_count"] == 0
        assert result["known_historical_universe_count"] == 1
        assert result["persistent_recovery_ready"]
        report = recovery.export(tmp_path / "export")
        assert report["coverage_complete"]
        assert report["all_ever_produced_originals_proven"] is False
        assert report["selected_artifacts"][0]["provider_inventory_present"] is False
        assert report["selected_artifacts"][0]["retained_cache_zip_sha256"] == sha(body)
    assert api.downloads == [10]


def test_expired_original_without_cache_blocks_scorecard(tmp_path):
    body, _ = model_archive()
    api = FakeGitHub([artifact(10, 20, body, expired=True)], {})
    with Recovery(tmp_path / "state", REPO) as recovery:
        recovery.sync(api, max_calls=6, scan_pages=1)
        recovery.sync(api, max_calls=6, scan_pages=1)
        report = recovery.export(tmp_path / "export")
        assert not report["coverage_complete"]
        assert not report["persistent_recovery_ready"]
        assert report["missing_originals"][0]["reason"] == "EXPIRED_ORIGINAL_ARTIFACT"
        assert not (tmp_path / "export/scorecard/index.json").exists()
    assert api.downloads == []


def test_closed_window_resumes_cancelled_run_and_preserves_missing_identity(tmp_path):
    body, _ = model_archive()
    source = artifact(10, 20, body)
    source["workflow_run"]["head_sha"] = "a" * 40
    run = {**source["workflow_run"], "id": 20, "workflow_id": 7, "run_attempt": 2,
           "status": "completed", "conclusion": "cancelled", "created_at": source["created_at"]}

    class WindowGitHub(FakeGitHub):
        def get(self, endpoint):
            if "/workflows/7/runs?" in endpoint:
                assert "branch=main" in endpoint and "created=" in endpoint
                assert "status=" not in endpoint
                return json.dumps({"total_count": 1, "workflow_runs": [run]}).encode()
            return super().get(endpoint)

    api = WindowGitHub([source], {10: body})
    root = tmp_path / "state"
    scope = {"max_calls": 20, "workflow_id": 7, "start": "2026-12-01T01:00:00Z",
                 "end": "2026-12-01T01:59:59Z"}
    with Recovery(root, REPO) as recovery:
        first = recovery.sync_window(api, **scope)
        assert first["verified_downloads"] == [10]
        assert first["inventory"]["runs"] == [20]
    with Recovery(root, REPO) as recovery:
        second = recovery.sync_window(api, **scope)
        assert second["inventory"]["signature"] == first["inventory"]["signature"]
        assert second["verified_downloads"] == [] and api.downloads == [10]
        api.rows = []
        third = recovery.sync_window(api, **scope)
        assert third["inventory"]["selected_artifacts"] == []
        assert recovery.state["entries"]["10"]["status"] == "VERIFIED"
        assert recovery.state["entries"]["10"]["absent"] is True
        assert third["progress"]["persistent_recovery_ready"] is False


def closed_window_fixture(mode=None):
    body, _ = model_archive()
    source = artifact(10, 20, body)
    source["workflow_run"]["head_sha"] = "a" * 40
    run = {**source["workflow_run"], "id": 20, "workflow_id": 7, "run_attempt": 1,
           "status": "completed", "conclusion": "success", "created_at": source["created_at"]}

    class WindowGitHub(FakeGitHub):
        run_reads = 0

        def get(self, endpoint):
            if "/workflows/7/runs?" in endpoint:
                self.calls.append(endpoint)
                self.remaining -= 1
                self.run_reads += 1
                item = {**run, "status": "in_progress"} if mode == "open" else run
                return json.dumps({"total_count": 1, "workflow_runs": [item]}).encode()
            if "/runs/20/artifacts?" in endpoint:
                if mode == "missing_page":
                    self.overrides[1] = {"total_count": 101, "artifacts": [source]}
                elif mode == "wrong_parent":
                    self.overrides[1] = {"total_count": 1, "artifacts": [
                        {**source, "workflow_run": {**source["workflow_run"], "id": 21}},
                    ]}
                elif mode == "changed_readback" and self.run_reads == 2:
                    self.overrides[1] = {"total_count": 0, "artifacts": []}
            return super().get(endpoint)

    api = WindowGitHub([source], {10: body})
    scope = {"max_calls": 20, "workflow_id": 7, "start": "2026-12-01T01:00:00Z",
             "end": "2026-12-01T01:59:59Z"}
    return api, scope, body


@pytest.mark.parametrize(("mode", "reason"), [
    ("open", "WINDOW_RUN_IDENTITY_INVALID_OR_OPEN"),
    ("missing_page", "WINDOW_PAGINATION_INCOMPLETE"),
    ("wrong_parent", "WINDOW_ARTIFACT_PARENT_MISMATCH"),
    ("changed_readback", "WINDOW_INVENTORY_READBACK_CHANGED"),
])
def test_closed_window_rejects_invalid_inventory_before_download(tmp_path, mode, reason):
    api, scope, _ = closed_window_fixture(mode)
    with Recovery(tmp_path / "state", REPO) as recovery:
        with pytest.raises(ValueError, match=reason):
            recovery.sync_window(api, **scope)
        assert not recovery.state.get("closed_workflow_windows")
        assert not recovery.state["entries"]
        assert not recovery.report()["persistent_recovery_ready"]
    assert api.downloads == []


def test_closed_window_budget_stop_can_restart_without_redundant_zip_get(tmp_path):
    api, scope, _ = closed_window_fixture()
    root = tmp_path / "state"
    # Four calls cover the first run and artifact reads, not the second sweep.
    with Recovery(root, REPO) as recovery:
        first = recovery.sync_window(api, **{**scope, "max_calls": 4})
        assert first["terminal"] == "LOCAL_API_WINDOW_EXHAUSTED"
        assert first["inventory"] is None
        assert not recovery.state.get("closed_workflow_windows")
    assert api.downloads == []
    with Recovery(root, REPO) as recovery:
        assert recovery.sync_window(api, **scope)["verified_downloads"] == [10]
    with Recovery(root, REPO) as recovery:
        assert recovery.sync_window(api, **scope)["verified_downloads"] == []
    assert api.downloads == [10]


@pytest.mark.parametrize("missing", [False, True])
def test_closed_window_cannot_carry_forward_old_global_reconciliation(tmp_path, missing):
    api, scope, body = closed_window_fixture()
    root = tmp_path / "state"
    with Recovery(root, REPO) as recovery:
        recovery.sync(api, max_calls=6, scan_pages=1)
        assert recovery.sync(api, max_calls=6, scan_pages=1)["persistent_recovery_ready"]
        assert recovery.state["previous_valid"] is not None
        if missing:
            api.rows = []
        result = recovery.sync_window(api, **scope)
        assert result["inventory"] is not None
        assert result["progress"]["persistent_recovery_ready"] is False
        assert recovery.state["reconciled"] is None
        assert recovery.state["previous_valid"] is None
        assert recovery.state["entries"]["10"]["absent"] is missing
        assert recovery.state["entries"]["10"]["status"] == "VERIFIED"
        assert recovery.read_blob(sha(body)) == body
        report = recovery.export(tmp_path / "blocked")
        assert not report["coverage_complete"]
        assert not (tmp_path / "blocked/scorecard/index.json").exists()
    assert api.downloads == [10]

@pytest.mark.parametrize("budget_stop", [False, True])
def test_scheduled_cursor_retries_unstable_window_and_alternates(tmp_path, monkeypatch, budget_stop):
    calls = []

    def window(self, transport, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            if budget_stop:
                return {"inventory": None, "terminal": "LOCAL_API_WINDOW_EXHAUSTED"}
            raise ValueError("WINDOW_INVENTORY_READBACK_CHANGED")
        return {"inventory": {}, "terminal": "WINDOW_COMPLETE"}

    monkeypatch.setattr(Recovery, "sync_window", window)
    root = tmp_path / "checkpoint"
    with Recovery(root, REPO) as recovery:
        first = recovery.sync_scheduled(FakeGitHub([], {}), max_calls=48)
    with Recovery(root, REPO) as recovery:
        recent = recovery.sync_scheduled(FakeGitHub([], {}), max_calls=48)
        retried = recovery.sync_scheduled(FakeGitHub([], {}), max_calls=48)
    assert first["start"] == first["historical_cursor"] == "2026-11-02T00:00:00Z"
    assert not first["verified_inventory"]
    assert recent["start"] > first["start"]
    assert retried["start"] == first["start"]
    expected_minute = 15 if budget_stop else 30
    assert retried["historical_cursor"] == f"2026-11-02T00:{expected_minute}:00Z"
    assert {call["workflow_id"] for call in calls} == {401680811}


def test_partial_export_preserves_global_block_and_verifies_cached_zip(tmp_path):
    body, _ = model_archive()
    source = artifact(10, 20, body)
    api = FakeGitHub([source], {10: body})
    with Recovery(tmp_path / "checkpoint", REPO) as recovery:
        recovery.sync(api, max_calls=8, scan_pages=1)
        summary = recovery.export_subset(tmp_path / "subset")
    manifest = json.loads((tmp_path / "subset/manifest.json").read_bytes())
    assert summary["verified_model_indexes"] == 1
    assert manifest["historical_denominator"] is None
    assert manifest["coverage_complete"] is False
    assert inventory_status(manifest)[0] is False
    assert api.downloads == [10]
