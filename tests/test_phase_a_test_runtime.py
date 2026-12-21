"""006C runtime boundaries; no Google credentials, no network."""
import hashlib
from pathlib import Path

import pytest

from hbi import phase_a_test_runtime as runtime


def test_context_refuses_every_unauthorized_mode():
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": runtime.REPO,
        "GITHUB_REPOSITORY_ID": runtime.REPO_ID,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKFLOW_REF": runtime.REPO
        + "/.github/workflows/prewatch-test-runtime.yml@refs/heads/main",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_JOB": "test-preflight",
        "GITHUB_ACTOR": "Maremoo2",
        "TEST_APPROVAL": runtime.APPROVAL,
    }
    for mode in runtime.MODES:
        runtime.context(env, mode)
    for key in env:
        with pytest.raises(ValueError, match="TEST_RUNTIME_CONTEXT_INVALID"):
            runtime.context({**env, key: "wrong"}, "auth_only")
    with pytest.raises(ValueError, match="TEST_MODE_INVALID"):
        runtime.context(env, "write")


def test_destination_check_precedes_open():
    with pytest.raises(ValueError, match="ISOLATED_DESTINATION_REQUIRED"):
        runtime.open_test_workbook({"PREWATCH_TEST_SPREADSHEET_ID": "not-the-test"})


class FakeSheet:
    id = "test-fixture"

    def __init__(self):
        self.calls = 0

    def batch_update(self, *_args, **_kwargs):
        self.calls += 1
        raise AssertionError("must not call transport")


def test_replay_rejected_with_actual_writer(monkeypatch):
    fixture = FakeSheet()
    monkeypatch.setattr(
        runtime.writer, "ISOLATED_ID_SHA256", hashlib.sha256(fixture.id.encode()).hexdigest(),
    )
    book = runtime.ReadOnlyTestWorkbook(fixture)
    answer = runtime.reject_replay(book, {"replay_only": True})
    assert answer["reason"] == "REPLAY_PACKET"
    assert book.write_attempts == fixture.calls == 0
    with pytest.raises(ValueError, match="TEST_REPLAY_REQUIRED"):
        runtime.reject_replay(book, {"replay_only": False})
    with pytest.raises(AssertionError, match="TEST_PREFLIGHT_WRITE_FORBIDDEN"):
        book.batch_update({})
    assert fixture.calls == 0


def test_auth_snapshot_rejects_nonempty_or_bad_formula(monkeypatch):
    fixture = FakeSheet()
    monkeypatch.setattr(
        runtime.writer, "ISOLATED_ID_SHA256", hashlib.sha256(fixture.id.encode()).hexdigest(),
    )
    book = runtime.ReadOnlyTestWorkbook(fixture)
    raw = {s: [list(h), [""] * len(h)] for s, h in runtime.writer.HEADERS.items()}
    effective = {s: [list(h), [""] * len(h)] for s, h in runtime.writer.HEADERS.items()}
    for s, columns in runtime.writer.FORMULA.items():
        for c in columns:
            raw[s][1][c] = "=ARRAYFORMULA()"
    monkeypatch.setattr(runtime.writer, "_isolated_grids",
                        lambda _book, render: raw if render == "FORMULA" else effective)
    before = runtime.snapshot(book)
    assert before == runtime.snapshot(book)
    effective["RaceAssessments"][1][14] = "#REF!"
    with pytest.raises(ValueError, match="TEST_FORMULA_NOT_EMPTY_OR_ERROR"):
        runtime.snapshot(book)
    effective["RaceAssessments"][1][14] = ""
    raw["RunLog"][1][0] = "existing"
    with pytest.raises(ValueError, match="TEST_TARGET_NOT_EMPTY"):
        runtime.snapshot(book)
    assert fixture.calls == 0


def test_collector_pin_matches_reviewed_source_import():
    workflow = (Path(__file__).parents[1] / ".github/workflows/prewatch-test-runtime.yml").read_text()
    assert runtime.COLLECTOR_CODE == "49f92418dae5b6891a373a39e373550aee74375f"
    assert f"?ref={runtime.COLLECTOR_CODE}" in workflow
    assert "9be132da564714e774a55564a47384dd5269186c" not in workflow


def test_verified_bridge_enforces_explicit_producer_sha_on_run_and_artifact(tmp_path, monkeypatch):
    import json

    from hbi import collector_handoff

    sha = "a" * 40
    wrong = "b" * 40
    monkeypatch.setattr(collector_handoff, "select_collector_run", lambda *_: {})
    run = {"id": 123, "head_sha": sha, "repository": {"id": runtime.SOURCE_ID},
           "head_repository": {"id": runtime.SOURCE_ID}}
    ref = {"id": 123, "repository_id": runtime.SOURCE_ID, "head_repository_id": runtime.SOURCE_ID,
           "head_branch": "main", "head_sha": sha}
    item = {"name": "prewatch-bridge-fallback", "id": 456, "size_in_bytes": 100,
            "digest": "sha256:" + "c" * 64, "expired": False, "workflow_run": ref}
    inventory = {"total_count": 1, "artifacts": [item]}
    monkeypatch.setattr(runtime, "gh_bytes", lambda path: json.dumps(
        inventory if path.endswith("per_page=100") else run
    ).encode())
    with pytest.raises(ValueError, match="COLLECTOR_RUN_NOT_APPROVED"):
        runtime.verified_bridge("123", tmp_path, source_sha=wrong)
    ref["head_sha"] = wrong
    with pytest.raises(ValueError, match="COLLECTOR_BRIDGE_METADATA_INVALID"):
        runtime.verified_bridge("123", tmp_path, source_sha=sha)
