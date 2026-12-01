import hashlib

import pytest

from hbi.hq_acceptance import pinned_zip


def test_pinned_archive_replay_rejects_changed_bytes(tmp_path):
    original = tmp_path / "123.zip"
    body = b"fixture bytes"
    original.write_bytes(body)
    pin = hashlib.sha256(body).hexdigest()
    assert pinned_zip(tmp_path, "123", pin) == original
    assert pinned_zip(tmp_path, "123", pin) == original
    original.write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA mismatch"):
        pinned_zip(tmp_path, "123", pin)


def test_archive_id_cannot_escape_root(tmp_path):
    with pytest.raises(ValueError, match="artifact ID"):
        pinned_zip(tmp_path, "../123", "0" * 64)

def test_daily_inventory_uses_oslo_day_and_sorts(monkeypatch):
    from datetime import date

    from hbi import hq_daily_operations as daily

    rows = [
        {"id": 3, "created_at": "2026-11-13T23:00:00Z"},
        {"id": 2, "created_at": "2026-11-13T21:00:00Z"},
        {"id": 1, "created_at": "2026-11-12T23:00:00Z"},
        {"id": 0, "created_at": "2026-11-12T22:59:59Z"},
    ]
    monkeypatch.setattr(daily, "pages", lambda _: [{"workflow_runs": rows}])
    assert [r["id"] for r in daily.day_runs(date(2026, 11, 13))] == [1, 2]


def test_daily_inventory_preserves_cancelled_run_originals(monkeypatch, tmp_path):
    from datetime import date
    from zipfile import ZipFile

    from hbi import hq_daily_operations as daily

    runs = [
        {"id": 10, "status": "completed", "conclusion": "cancelled"},
        {"id": 11, "status": "completed", "conclusion": "success"},
    ]
    listings = {}
    for run in runs:
        rid = run["id"]
        artifacts = []
        for number, (name, member) in enumerate((
            (f"core003-pilot-report-{rid}", "core003-pilot-report.json"),
            (f"bet-mvp-shadow-{rid}", "cohort-index.json"),
            (f"collector-handoff-{rid}", "collector-handoff.json"),
            (f"pit003a-collector-evidence-{rid}", "manifest.json"),
            ("core003-pilot-state", "core003-pilot.sqlite"),
        ), 1):
            artifact_id = rid * 10 + number
            archive = tmp_path / f"{artifact_id}.zip"
            with ZipFile(archive, "w") as output:
                output.writestr(member, b"isolated inventory fixture")
            artifacts.append({
                "name": name, "id": artifact_id, "expired": False,
                "digest": "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest(),
            })
        listings[rid] = [{"artifacts": artifacts}]
    monkeypatch.setattr(daily, "day_runs", lambda _: runs)
    monkeypatch.setattr(daily, "pages", lambda url: listings[int(url.split("/")[5])])
    config = daily.inventory(date(2026, 11, 13), tmp_path)
    assert config["state_artifact"] == "115"
    assert config["args"][config["args"].index("--prior-cohort") + 1] == "102.zip"
    assert {"run_id": 10, "reason": "cancelled"} in config["gaps"]


def test_daily_result_capture_includes_started_race_without_model(monkeypatch, tmp_path):
    import json

    from hbi import hq_acceptance as acceptance
    race_id = "RIKSTOTO:S2_NR_2026-11-13:2"
    future_id = "RIKSTOTO:S2_NR_2026-11-13:3"
    seen = []
    day = {"races": [
        {"race_id": race_id, "start": "2020-11-13T18:00:00Z", "analysis": None,
         "active": 4, "official": None},
        {"race_id": future_id, "start": "2099-11-13T18:00:00Z", "analysis": None,
         "active": 4, "official": None},
    ]}

    def render(command, **_):
        destination = acceptance.Path(command[-1])
        destination.mkdir(exist_ok=True)
        (destination / "betting-hq.json").write_text(json.dumps(day))

    def capture(folder, rid, client):
        seen.append(rid)
        (folder / "example").write_bytes(b"isolated result fixture")

    monkeypatch.setattr(acceptance.subprocess, "run", render)
    monkeypatch.setattr(acceptance, "capture_result", capture)
    monkeypatch.setattr(acceptance, "official_observation", lambda *args: None)
    out, stage, archive = [tmp_path / name for name in ("out", "stage", "archive")]
    out.mkdir()
    stage.mkdir()
    summary = acceptance.render_daily(
        ["--report-at", "2026-11-13T18:00:00Z"], archive, stage, out, {"runs": [], "gaps": []},
    )
    assert seen == [race_id]
    assert summary["results"][0]["status"] == "LINKED"
    assert summary["model_freezes"] == summary["scored"] == 0

def test_offline_daily_replay_uses_pinned_result_and_no_provider_calls(monkeypatch, tmp_path):
    import json
    from pathlib import Path

    from hbi import hq_acceptance as acceptance
    rid = "RIKSTOTO:S2_NR_2026-11-13:1"
    result_bytes = b"saved result fixture"
    version = acceptance.digest(json.dumps(
        {"fixture": acceptance.digest(result_bytes)}, sort_keys=True,
    ).encode())
    archive, stage, output = [tmp_path / label for label in ("archive", "stage", "output")]
    stage.mkdir()
    target = archive / "results" / version
    target.mkdir(parents=True)
    (target / "fixture").write_bytes(result_bytes)
    race = {"race_id": rid, "start": "2026-11-13T18:00:00+00:00",
            "analysis": None, "active": 4, "official": None}

    def render(command, **_):
        destination = Path(command[-1])
        destination.mkdir(exist_ok=True)
        (destination / "betting-hq.json").write_text(json.dumps({"races": [race]}))

    def unexpected(*_):
        pytest.fail("Offline replay must not fetch a live result")

    monkeypatch.setattr(acceptance.subprocess, "run", render)
    monkeypatch.setattr(acceptance, "capture_result", unexpected)
    monkeypatch.setattr(acceptance, "official_observation", lambda *args: None)
    config = {"runs": [], "gaps": [], "result_versions": {rid: version}}
    args = ["--report-at", "2026-11-13T18:01:00+00:00"]
    summary = acceptance.render_daily(args, archive, stage, output, config)
    assert summary["results"] == [{"race_id": rid, "status": "LINKED", "result_version_sha256": version}]
    (target / "fixture").write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="Archived result version SHA mismatch"):
        acceptance.render_daily(args, archive, stage, output, config)

def test_live_result_falls_back_to_verified_archive_only_for_unavailable_source(monkeypatch, tmp_path):
    import json

    from hbi import hq_acceptance as acceptance

    rid = "RIKSTOTO:S2_NR_2026-11-13:1"
    race = {"race_id": rid, "start": "2026-11-12T18:00:00+00:00", "analysis": None,
            "active": 4, "official": None}
    observation = {"receipts": {"complete": {"observed_at_utc": "2026-11-12T18:30:00+00:00"}}}
    files = {"fixture": b"saved result fixture"}
    version = acceptance.result_version(files)
    archive = tmp_path / "archive"
    target = archive / "results" / version
    target.mkdir(parents=True)
    (target / "fixture").write_bytes(files["fixture"])
    acceptance.remember_result(archive, rid, version, observation)

    def render(command, **_):
        destination = acceptance.Path(command[-1])
        destination.mkdir(exist_ok=True)
        (destination / "betting-hq.json").write_text(json.dumps({"races": [race]}))

    def capture(*_):
        raise capture.error

    monkeypatch.setattr(acceptance.subprocess, "run", render)
    monkeypatch.setattr(acceptance, "capture_result", capture)
    monkeypatch.setattr(acceptance, "official_observation", lambda *args: observation)
    for index, error, status in (
        (1, acceptance.OfficialResultUnavailable("Source incomplete"), "LINKED"),
        (2, ValueError("Source race ID mismatch"), "BLOCKED"),
    ):
        capture.error = error
        stage, output = [tmp_path / f"{label}-{index}" for label in ("stage", "output")]
        stage.mkdir()
        args = ["--report-at", "2026-11-13T18:01:00+00:00"]
        summary = acceptance.render_daily(args, archive, stage, output, {"runs": [], "gaps": []})
        assert summary["results"][0]["status"] == status
        if status == "LINKED":
            assert summary["results"][0]["result_version_sha256"] == version
            assert summary["results"][0]["retrieval"] == "ARCHIVED_AFTER_SOURCE_UNAVAILABLE"


@pytest.fixture
def morning_inventory(monkeypatch, tmp_path):
    from datetime import date

    from hbi import hq_daily_operations as daily

    day = date(2026, 11, 29)
    archive = tmp_path / "123.zip"
    archive.write_bytes(b"test morning bytes")
    pin = hashlib.sha256(archive.read_bytes()).hexdigest()
    state = {"runs": [{"id": 101, "event": "schedule", "head_branch": "main",
                       "status": "completed", "conclusion": "success",
                       "created_at": "2026-11-29T06:20:00Z"}],
             "artifacts": [{"id": 123, "name": "rikstoto-morning-programs",
                            "expired": False, "digest": "sha256:" + pin}], "requests": []}

    def pages(endpoint):
        state["requests"].append(endpoint)
        if "/workflows/" in endpoint:
            return [{"workflow_runs": state["runs"]}]
        assert endpoint.endswith("/101/artifacts?per_page=100")
        return [{"artifacts": state["artifacts"]}]

    monkeypatch.setattr(daily, "pages", pages)
    return daily, day, state, pin


def test_daily_morning_archive_exact_oslo_day_and_pin(morning_inventory, tmp_path):
    daily, day, state, pin = morning_inventory
    row = state["runs"][0]
    state["runs"].extend([{**row, "created_at": "2026-11-28T22:59:59Z"},
                          {**row, "created_at": "2026-11-29T23:00:00Z"},
                          {**row, "event": "workflow_dispatch"}])
    result = daily.morning_aggregate_source(day, tmp_path)
    assert result == {"repository": daily.COLLECTOR_REPOSITORY, "date": day.isoformat(),
                      "status": "VERIFIED_ARCHIVE", "run_id": 101,
                      "artifact_id": "123", "sha256": pin}
    assert len(state["requests"]) == 2
    assert all(daily.COLLECTOR_REPOSITORY in request for request in state["requests"])


@pytest.mark.parametrize("case,reason", [
    ("no-run", "MORNING_RUN_MISSING_OR_AMBIGUOUS"),
    ("two-runs", "MORNING_RUN_MISSING_OR_AMBIGUOUS"),
    ("no-artifact", "MORNING_ORIGINAL_MISSING_OR_AMBIGUOUS"),
    ("two-artifacts", "MORNING_ORIGINAL_MISSING_OR_AMBIGUOUS"),
    ("expired", "MORNING_ORIGINAL_MISSING_OR_AMBIGUOUS"),
    ("no-pin", "MORNING_ORIGINAL_PIN_MISSING"),
])
def test_daily_morning_missing_or_ambiguous_is_not_admitted(morning_inventory, tmp_path, case, reason):
    daily, day, state, _ = morning_inventory
    if case == "no-run":
        state["runs"].clear()
    elif case == "two-runs":
        state["runs"].append({**state["runs"][0], "id": 102})
    elif case == "no-artifact":
        state["artifacts"].clear()
    elif case == "two-artifacts":
        state["artifacts"].append({**state["artifacts"][0], "id": 124})
    elif case == "expired":
        state["artifacts"][0]["expired"] = True
    else:
        state["artifacts"][0]["digest"] = None
    result = daily.morning_aggregate_source(day, tmp_path)
    assert result["status"] == "BLOCKED" and result["reason"] == reason
    assert "artifact_id" not in result


def test_daily_morning_corruption_cannot_fallback(morning_inventory, tmp_path):
    daily, day, _, _ = morning_inventory
    (tmp_path / "123.zip").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="SHA mismatch"):
        daily.morning_aggregate_source(day, tmp_path)


def test_daily_morning_access_failure_is_explicit(morning_inventory, tmp_path, monkeypatch):
    import subprocess

    daily, day, _, _ = morning_inventory

    def fail(*_):
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(daily, "pages", fail)
    result = daily.morning_aggregate_source(day, tmp_path)
    assert result["reason"] == "MORNING_ORIGINAL_ACCESS_UNAVAILABLE"


def test_collector_archive_download_is_bound_to_named_repository(monkeypatch, tmp_path):
    from hbi import hq_acceptance as acceptance

    body = b"morning download"
    pin = hashlib.sha256(body).hexdigest()
    called = []
    monkeypatch.setenv("GITHUB_REPOSITORY", "Maremoo2/Betting")

    def download(command):
        called.append(command)
        return body

    monkeypatch.setattr(acceptance.subprocess, "check_output", download)
    assert acceptance.pinned_zip(tmp_path, "123", pin, download=True,
                                 repository=acceptance.COLLECTOR_REPOSITORY).read_bytes() == body
    assert called == [["gh", "api", "repos/Maremoo2/rikstoto-program-collector/actions/artifacts/123/zip"]]
    with pytest.raises(ValueError, match="Unexpected archive repository"):
        acceptance.pinned_zip(tmp_path, "124", pin, download=True, repository="other/repo")


@pytest.mark.parametrize("status", ["VERIFIED_ARCHIVE", "BLOCKED"])
def test_daily_source_is_pinned_and_only_added_to_final_report(tmp_path, monkeypatch, status):
    import json
    from zipfile import ZipFile

    from hbi import hq_acceptance as acceptance

    archive = tmp_path / "archive"
    archive.mkdir()
    with ZipFile(archive / "1.zip", "w") as state:
        state.writestr("core003-pilot.sqlite", b"isolated state fixture")
    body = b"isolated morning fixture"
    (archive / "2.zip").write_bytes(body)
    pin = hashlib.sha256(body).hexdigest()
    source = {"repository": acceptance.COLLECTOR_REPOSITORY, "date": "2026-11-29", "status": status}
    if status == "VERIFIED_ARCHIVE":
        source.update(artifact_id="2", sha256=pin, run_id=3)
    else:
        source["reason"] = "MORNING_ORIGINAL_ACCESS_UNAVAILABLE"
    config = {"artifacts": {"1": hashlib.sha256((archive / "1.zip").read_bytes()).hexdigest()},
              "state_artifact": "1", "args": ["--date", "2026-11-29", "--report-at",
                  "2026-11-29T22:00:00Z", "--ledger", "ledger.zip"],
              "runs": [], "gaps": [], "result_versions": {}, "norwegian_aggregate_source": source}
    commands = []

    def render(command, **_):
        commands.append(command)
        destination = acceptance.Path(command[-1])
        destination.mkdir(exist_ok=True)
        report = {"races": []}
        if "--norwegian-aggregate-replay" in command:
            report["aggregate_research_coverage"] = {"NO": {"aggregate_replay_fields": 0}}
        (destination / "betting-hq.json").write_text(json.dumps(report))

    monkeypatch.setattr(acceptance.subprocess, "run", render)
    summary = acceptance.run(config, archive, tmp_path / "stage", tmp_path / "out")
    assert "--norwegian-aggregate-replay" not in commands[0]
    assert summary["norwegian_aggregate_source"] == source
    assert summary["model_freezes"] == summary["scored"] == 0
    if status == "VERIFIED_ARCHIVE":
        assert "--norwegian-aggregate-replay" in commands[1]
        assert commands[1][commands[1].index("--norwegian-aggregate-archive-sha") + 1] == pin
        assert summary["aggregate_research_coverage"]["NO"]["aggregate_replay_fields"] == 0
    else:
        assert "--norwegian-aggregate-replay" not in commands[1]
        assert summary["aggregate_research_coverage"] is None
    source["date"] = "2026-11-28"
    with pytest.raises(ValueError, match="Invalid Norwegian daily aggregate source contract"):
        acceptance.run(config, archive, tmp_path / "stage2", tmp_path / "out2")
