"""006C runtime boundaries; no Google credentials, no network."""
import base64
import hashlib
import io
import json
import zipfile
from datetime import UTC, datetime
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

@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        (None, None),
        ("wrong_key", "RECEIPT_AUTHENTICATION_FAILED"),
        ("ciphertext", "RECEIPT_AUTHENTICATION_FAILED"),
        ("context", "RECEIPT_AUTHENTICATION_FAILED"),
        ("plaintext", "RECEIPT_ARTIFACT_LAYOUT_INVALID"),
        ("producer", "RECEIPT_PRODUCER_NOT_APPROVED"),
        ("bytes", "RECEIPT_ARTIFACT_HASH_MISMATCH"),
        ("source", "RECEIPT_SOURCE_BINDING_INVALID"),
        ("expired", "RECEIPT_STALE_OR_CLOCK_INVALID"),
        ("archive", "RECEIPT_ARCHIVE_DIGEST_CONFLICT"),
        ("observation", "RECEIPT_ARCHIVE_OBSERVATION_CONFLICT"),
    ],
)
def test_receipt_artifact_provenance(monkeypatch, tmp_path, fault, reason):
    sha = "a" * 40
    repo = {"id": runtime.SOURCE_ID}
    run = {
        "id": 99,
        "workflow_id": 430277993,
        "path": ".github/workflows/prewatch-ledger-read-diagnostic.yml",
        "repository": repo,
        "head_repository": repo,
        "head_branch": "main",
        "head_sha": sha,
        "event": "workflow_dispatch",
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "run_started_at": "2026-12-13T11:00:00Z",
    }
    if fault == "producer":
        run["workflow_id"] += 1
    observed = "2026-12-13T10:59:00Z"
    index = {
        "run_id": "snapshot",
        "snapshot_observed_utc": observed,
        "source_archive_tag": "program-tag",
    }
    archive = tmp_path / "rikstoto-snapshot.zip"
    archive.write_bytes(b"original collector archive")
    archive_hash = hashlib.sha256(archive.read_bytes()).hexdigest()
    receipt = {
        "schema": "prewatch_release_receipt_v1",
        "repository_id": runtime.SOURCE_ID,
        "source_run_id": "snapshot",
        "collector_run_id": "98",
        "diagnostic_run_id": "99",
        "read_started_utc": "2026-12-13T11:00:01Z",
        "read_finished_utc": "2026-12-13T11:00:15Z",
        "records": [
            {
                "tag_name": "program-tag",
                "observed_utc": "2026-12-13T10:58:00Z" if fault == "observation" else observed,
                "assets": [{"name": archive.name, "digest": "sha256:" + archive_hash}],
            }
        ],
    }
    if fault == "source":
        receipt["collector_run_id"] = "97"
    if fault == "archive":
        receipt["records"][0]["assets"][0]["digest"] = "sha256:" + "b" * 64
    key = base64.b64encode(b"a" * 32).decode()
    cipher = runtime.receipt_cipher(key)
    nonce = b"t" * 12
    context_run = "97" if fault == "context" else "98"
    context = f"prewatch-release-receipt-v1:{runtime.SOURCE_ID}:{sha}:99:{context_run}".encode()
    encrypted = nonce + cipher.encrypt(nonce, json.dumps(receipt).encode(), context)
    if fault == "ciphertext":
        encrypted = encrypted[:-1] + bytes([encrypted[-1] ^ 1])
    if fault == "wrong_key":
        cipher = runtime.receipt_cipher(base64.b64encode(b"b" * 32))
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w") as z:
        if fault == "plaintext":
            z.writestr("prewatch-release-receipt.json", json.dumps(receipt))
        else:
            z.writestr("prewatch-release-receipt.b64", base64.b64encode(encrypted))
    raw = blob.getvalue()
    a = {
        "id": 7,
        "name": "prewatch-release-receipt-v1",
        "size_in_bytes": len(raw),
        "expired": False,
        "created_at": "2026-12-13T11:00:16Z",
        "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "workflow_run": {
            "id": 99,
            "repository_id": runtime.SOURCE_ID,
            "head_repository_id": runtime.SOURCE_ID,
            "head_branch": "main",
            "head_sha": sha,
        },
    }
    base = f"repos/{runtime.SOURCE_REPO}/actions"
    responses = {
        f"repos/{runtime.SOURCE_REPO}": json.dumps({
            "id": runtime.SOURCE_ID, "private": False, "visibility": "public",
        }).encode(),
        f"{base}/runs/99": json.dumps(run).encode(),
        f"{base}/runs/99/artifacts?per_page=100": json.dumps(
            {"total_count": 1, "artifacts": [a]}
        ).encode(),
        f"{base}/artifacts/7/zip": raw[:-1] + bytes([raw[-1] ^ 1]) if fault == "bytes" else raw,
    }
    monkeypatch.setattr(runtime, "gh_bytes", responses.__getitem__)
    now = datetime(2026, 12, 13, 11, 4 if fault == "expired" else 1, tzinfo=UTC)
    if reason:
        with pytest.raises(ValueError, match=reason):
            runtime.verified_release_receipt("99", sha, "98", index, archive, clock=lambda: now, cipher=cipher)
    else:
        assert runtime.verified_release_receipt(
            "99", sha, "98", index, archive, clock=lambda: now, cipher=cipher
        ) == (
            receipt,
            7,
            a["digest"],
        )

@pytest.mark.parametrize("value", [None, "", "bad", base64.b64encode(b"x" * 31)])
def test_receipt_requires_dedicated_key(value):
    with pytest.raises(ValueError, match="RECEIPT_TEST_KEY_MISSING_OR_INVALID"):
        runtime.receipt_cipher(value)
