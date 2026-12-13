"""Manual 006C TEST preflight; no production or positive write authority.

Use the existing authenticated source and recheck modules. The current LIVE
PIT verifier unconditionally blocks cross-provider identity; do not create a
positive writer route until that contract is satisfied and independently reviewed.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import tempfile
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

from . import phase_a_ledger_writer as writer
from .phase_a_contract import adapt_ready_packet

REPO = "Maremoo2/Betting"
REPO_ID = "1391118654"
SOURCE_REPO = "Maremoo2/rikstoto-program-collector"
SOURCE_ID = 1424144324
COLLECTOR_CODE = "49f92418dae5b6891a373a39e373550aee74375f"
ENVIRONMENT = "prewatch-isolated-test"
APPROVAL = "TEST_PREFLIGHT_ONLY"
MODES = {"auth_only", "negative_replay", "source_preflight"}
LIMIT = 64 * 1024 * 1024


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def context(env, mode):
    require(mode in MODES, "TEST_MODE_INVALID")
    require(
        env.get("GITHUB_ACTIONS") == "true"
        and env.get("GITHUB_REPOSITORY") == REPO
        and env.get("GITHUB_REPOSITORY_ID") == REPO_ID
        and env.get("GITHUB_REF") == "refs/heads/main"
        and env.get("GITHUB_WORKFLOW_REF")
        == REPO + "/.github/workflows/prewatch-test-runtime.yml@refs/heads/main"
        and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and env.get("GITHUB_JOB") == "test-preflight"
        and env.get("GITHUB_ACTOR") == "Maremoo2"
        and env.get("TEST_APPROVAL") == APPROVAL,
        "TEST_RUNTIME_CONTEXT_INVALID",
    )


def target_id(env):
    value = env.get("PREWATCH_TEST_SPREADSHEET_ID", "")
    require(
        hashlib.sha256(value.encode()).hexdigest() == writer.ISOLATED_ID_SHA256,
        "ISOLATED_DESTINATION_REQUIRED",
    )
    return value


class ReadOnlyTestWorkbook:
    """A live gspread handle wrapped with a hard deny on all mutation."""

    def __init__(self, sheet):
        self._sheet = sheet
        self.id = sheet.id
        self.write_attempts = 0
        writer._isolated_identity(self)

    def fetch_sheet_metadata(self, **kwargs):
        return self._sheet.fetch_sheet_metadata(**kwargs)

    def values_get(self, *args, **kwargs):
        return self._sheet.values_get(*args, **kwargs)

    def batch_update(self, *_args, **_kwargs):
        self.write_attempts += 1
        raise AssertionError("TEST_PREFLIGHT_WRITE_FORBIDDEN")


def open_test_workbook(env):
    # Reject the wrong destination BEFORE obtaining/opening any workbook.
    identity = target_id(env)
    token = env.get("PREWATCH_TEST_ACCESS_TOKEN", "")
    require(bool(token), "TEST_ACCESS_TOKEN_MISSING")
    import gspread
    from google.oauth2.credentials import Credentials

    scope = "https://www.googleapis.com/auth/spreadsheets.readonly"
    client = gspread.authorize(Credentials(token=token, scopes=[scope]))
    return ReadOnlyTestWorkbook(client.open_by_key(identity))


def snapshot(book):
    raw = writer._isolated_grids(book, "FORMULA")
    effective = writer._isolated_grids(book, "UNFORMATTED_VALUE")
    empty = {name: [] for name in writer.HEADERS}
    require(writer._isolated_inspect(raw, empty) == "FULL", "TEST_TARGET_NOT_EMPTY")
    require(writer._isolated_inspect(effective, empty) == "FULL", "TEST_TARGET_NOT_EMPTY")
    for sheet, cols in writer.FORMULA.items():
        for col in cols:
            require(
                isinstance(raw[sheet][1][col], str)
                and raw[sheet][1][col].startswith("="),
                "FORMULA_ANCHOR_MISSING",
            )
            require(
                all(row[col] == "" for row in effective[sheet][1:]),
                "TEST_FORMULA_NOT_EMPTY_OR_ERROR",
            )
    return writer.digest(raw), writer.digest(effective)


def reject_replay(book, packet):
    require(packet.get("replay_only") is True, "TEST_REPLAY_REQUIRED")

    def no_rechecks(_sha):
        raise AssertionError("REPLAY_RECHECK_FORBIDDEN")

    answer = writer.write_isolated_sheets(
        book, packet, {}, expected_sha=writer.digest(packet),
        read_rechecks=no_rechecks, race_bytes=b"", starts_bytes=b"",
    )
    require(
        answer["status"] == "VALIDATION_FAILED"
        and answer["reason"] == "REPLAY_PACKET"
        and book.write_attempts == 0,
        "REPLAY_REJECTION_FAILED",
    )
    return answer


def gh_bytes(endpoint):
    # Fixed source repo and API path constructed internally; no token in logs.
    return subprocess.run(
        ["gh", "api", endpoint], capture_output=True, check=True, timeout=45,
    ).stdout


def verified_bridge(run_id, root, *, source_sha=COLLECTOR_CODE):
    from zoneinfo import ZoneInfo

    from .collector_handoff import select_collector_run

    require(re.fullmatch(r"[0-9]{1,20}", run_id or ""), "COLLECTOR_RUN_INVALID")
    base = f"repos/{SOURCE_REPO}/actions"
    run = json.loads(gh_bytes(f"{base}/runs/{run_id}"))
    now = datetime.now(UTC)
    today = now.astimezone(ZoneInfo("Europe/Oslo")).date().isoformat()
    require(
        run.get("id") == int(run_id)
        and (run.get("repository") or {}).get("id") == SOURCE_ID
        and (run.get("head_repository") or {}).get("id") == SOURCE_ID
        and run.get("head_sha") == source_sha
        and select_collector_run([run], {today}, now) is not None,
        "COLLECTOR_RUN_NOT_APPROVED",
    )
    inv = json.loads(gh_bytes(f"{base}/runs/{run_id}/artifacts?per_page=100"))
    items = inv["artifacts"]
    require(inv["total_count"] == len(items), "COLLECTOR_INVENTORY_INCOMPLETE")
    matches = [a for a in items if a.get("name") == "prewatch-bridge-fallback"]
    require(len(matches) == 1, "COLLECTOR_BRIDGE_NOT_UNIQUE")
    a = matches[0]
    link = a.get("workflow_run") or {}
    size, aid = a.get("size_in_bytes"), a.get("id")
    require(
        type(aid) is int and aid > 0 and type(size) is int and 0 < size <= LIMIT
        and a.get("expired") is False and link.get("id") == int(run_id)
        and link.get("repository_id") == SOURCE_ID
        and link.get("head_repository_id") == SOURCE_ID
        and link.get("head_branch") == "main" and link.get("head_sha") == source_sha
        and re.fullmatch(r"sha256:[0-9a-f]{64}", a.get("digest") or ""),
        "COLLECTOR_BRIDGE_METADATA_INVALID",
    )
    raw = gh_bytes(f"{base}/artifacts/{aid}/zip")
    require(
        len(raw) == size and "sha256:" + hashlib.sha256(raw).hexdigest() == a["digest"],
        "COLLECTOR_BRIDGE_HASH_MISMATCH",
    )
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        members = z.infolist()
        require(
            len(members) <= 10000
            and len({m.filename for m in members}) == len(members)
            and sum(m.file_size for m in members) <= 256 * 1024 * 1024,
            "COLLECTOR_BRIDGE_UNSAFE",
        )
        for m in members:
            name = m.filename.rstrip("/")
            path = PurePosixPath(name)
            mode = stat.S_IFMT(m.external_attr >> 16)
            require(
                bool(name) and not path.is_absolute() and path.as_posix() == name
                and chr(92) not in name
                and all(p not in ("", ".", "..") for p in name.split("/"))
                and mode in (0, stat.S_IFDIR, stat.S_IFREG),
                "COLLECTOR_BRIDGE_UNSAFE",
            )
        z.extractall(root)
    feed, assets = root / "prewatch_feed", root / "release-assets"
    archives = list(assets.glob("rikstoto-*.zip"))
    require(len(archives) == 1, "COLLECTOR_BRIDGE_ARCHIVE_INVALID")
    return feed, archives[0], assets / "release_notes.md", aid, a["digest"]


def receipt_cipher(encoded_key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        key = base64.b64decode(encoded_key or "", validate=True)
    except (ValueError, binascii.Error):
        key = b""
    require(len(key) == 32, "RECEIPT_TEST_KEY_MISSING_OR_INVALID")
    return AESGCM(key)


def verified_release_receipt(producer_id, producer_sha, run_id, index, archive, *, clock, cipher):
    from cryptography.exceptions import InvalidTag

    require(re.fullmatch(r"[0-9]{1,20}", producer_id or "")
            and re.fullmatch(r"[a-f0-9]{40}", producer_sha or ""),
            "RECEIPT_PRODUCER_PIN_REQUIRED")
    repository = json.loads(gh_bytes(f"repos/{SOURCE_REPO}"))
    require(repository.get("id") == SOURCE_ID, "RECEIPT_PRODUCER_NOT_APPROVED")
    base = f"repos/{SOURCE_REPO}/actions"
    run = json.loads(gh_bytes(f"{base}/runs/{producer_id}"))
    require(
        run.get("id") == int(producer_id) and run.get("workflow_id") == 430277993
        and run.get("path") == ".github/workflows/prewatch-ledger-read-diagnostic.yml"
        and (run.get("repository") or {}).get("id") == SOURCE_ID
        and (run.get("head_repository") or {}).get("id") == SOURCE_ID
        and run.get("head_branch") == "main" and run.get("head_sha") == producer_sha
        and run.get("event") == "workflow_dispatch" and run.get("run_attempt") == 1
        and run.get("status") == "completed" and run.get("conclusion") == "success",
        "RECEIPT_PRODUCER_NOT_APPROVED",
    )
    inventory = json.loads(gh_bytes(f"{base}/runs/{producer_id}/artifacts?per_page=100"))
    items = inventory["artifacts"]
    matches = [a for a in items if a.get("name") == "prewatch-release-receipt-v1"]
    require(inventory["total_count"] == len(items) and len(matches) == 1,
            "RECEIPT_ARTIFACT_NOT_UNIQUE")
    a, = matches
    link = a.get("workflow_run") or {}
    aid, size = a.get("id"), a.get("size_in_bytes")
    require(
        type(aid) is int and aid > 0 and type(size) is int and 0 < size <= 131072
        and a.get("expired") is False and link.get("id") == int(producer_id)
        and link.get("repository_id") == SOURCE_ID and link.get("head_repository_id") == SOURCE_ID
        and link.get("head_branch") == "main" and link.get("head_sha") == producer_sha
        and re.fullmatch(r"sha256:[a-f0-9]{64}", a.get("digest") or ""),
        "RECEIPT_ARTIFACT_METADATA_INVALID",
    )
    raw = gh_bytes(f"{base}/artifacts/{aid}/zip")
    require(len(raw) == size and "sha256:" + hashlib.sha256(raw).hexdigest() == a["digest"],
            "RECEIPT_ARTIFACT_HASH_MISMATCH")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        entries = z.infolist()
        require(len(entries) == 1 and entries[0].filename == "prewatch-release-receipt.b64"
                and 0 < entries[0].file_size <= 133372, "RECEIPT_ARTIFACT_LAYOUT_INVALID")
        sealed = z.read(entries[0])
    context = f"prewatch-release-receipt-v1:{SOURCE_ID}:{producer_sha}:{producer_id}:{run_id}".encode("ascii")
    try:
        encrypted = base64.b64decode(sealed, validate=True)
        receipt = json.loads(cipher.decrypt(encrypted[:12], encrypted[12:], context))
    except (ValueError, binascii.Error, InvalidTag):
        raise ValueError("RECEIPT_AUTHENTICATION_FAILED") from None
    require(
        receipt.get("schema") == "prewatch_release_receipt_v1"
        and receipt.get("repository_id") == SOURCE_ID
        and receipt.get("source_run_id") == index["run_id"]
        and receipt.get("collector_run_id") == run_id
        and receipt.get("diagnostic_run_id") == producer_id,
        "RECEIPT_SOURCE_BINDING_INVALID",
    )
    start, finish = (writer.stamp(receipt[k]) for k in ("read_started_utc", "read_finished_utc"))
    require(0 <= (finish - start).total_seconds() <= 240
            and 0 <= (clock() - finish).total_seconds() <= 180
            and writer.stamp(run["run_started_at"]) <= start
            and finish <= writer.stamp(a["created_at"]),
            "RECEIPT_STALE_OR_CLOCK_INVALID")
    records = receipt.get("records")
    require(isinstance(records, list) and 0 < len(records) <= 300, "RECEIPT_RECORDS_INVALID")
    archives = [r for r in records if r.get("tag_name") == index["source_archive_tag"]]
    require(len(archives) == 1 and writer.stamp(archives[0]["observed_utc"])
            == writer.stamp(index["snapshot_observed_utc"])
            and writer.stamp(archives[0]["observed_utc"]) <= start,
            "RECEIPT_ARCHIVE_OBSERVATION_CONFLICT")
    assets = [asset for asset in archives[0]["assets"] if asset.get("name") == archive.name]
    require(len(assets) == 1
            and assets[0].get("digest") == "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest(),
            "RECEIPT_ARCHIVE_DIGEST_CONFLICT")
    return receipt, aid, a["digest"]


def verified_source(root, run_id, producer_id, producer_sha, *, cipher):
    from collector.prewatch_ready_integration import verify_sources

    require(re.fullmatch(r"[a-f0-9]{40}", producer_sha or ""), "RECEIPT_PRODUCER_PIN_REQUIRED")
    feed, archive, notes, aid, sha = verified_bridge(run_id, root, source_sha=producer_sha)
    index = json.loads((feed / "index.json").read_bytes())
    receipt, receipt_aid, receipt_sha = verified_release_receipt(
        producer_id, producer_sha, run_id, index, archive, clock=lambda: datetime.now(UTC), cipher=cipher,
    )
    ids = verify_sources(
        feed, archive, notes, receipt["records"], datetime.now(UTC), verified_receipt=True,
    )
    return feed, archive, notes, index, receipt, ids, aid, sha, receipt_aid, receipt_sha


def fresh_rechecks(packet, archive, index):
    """Actual independent reader path. Never accept caller-supplied timestamps."""
    from collector.prewatch_shadow_mailbox import (
        current_archive,
        final_gate,
        final_ledger,
        recheck_roster,
    )

    from .phase_a_finalizer import TestRechecks

    sha = writer.digest(packet)
    adapted = adapt_ready_packet(packet, expected_packet_sha256=sha)
    cutoff = min(adapted["deadline"], adapted["start"] - timedelta(minutes=4))
    require(datetime.now(UTC) < cutoff, "LIVE_CUTOFF")
    roster_at = recheck_roster(packet, archive)
    archive_at = current_archive(index)
    ledger = final_ledger(packet)
    at = final_gate(packet, roster_at, archive_at, ledger)
    require(at < cutoff, "LIVE_CUTOFF")
    # This remains test-only evidence; no positive write or PIT promotion.
    return TestRechecks(
        sha, index["run_id"], adapted["roster_sha256"],
        roster_at, archive_at, writer.stamp(ledger["read_finished_utc"]),
        frozenset(ledger["completed_ids"]),
    )


def run(mode, env):
    context(env, mode)
    book = open_test_workbook(env)
    before = snapshot(book)
    status = "TEST_AUTH_READ_PASS"
    summary = {"status": status, "write_attempts": 0, "external_rows": 0}
    if mode != "auth_only":
        with tempfile.TemporaryDirectory(prefix="prewatch-test-") as folder:
            feed, archive, notes, index, receipt, ids, aid, sha, receipt_aid, receipt_sha = verified_source(
                Path(folder), env.get("COLLECTOR_RUN_ID"), env.get("RECEIPT_PRODUCER_RUN_ID"),
                env.get("PREWATCH_TEST_RECEIPT_PRODUCER_SHA"),
                cipher=receipt_cipher(env.get("PREWATCH_TEST_RECEIPT_KEY")),
            )
            summary.update(collector_artifact_id=aid, collector_artifact_sha256=sha,
                           receipt_artifact_id=receipt_aid, receipt_artifact_sha256=receipt_sha,
                           receipt_age_seconds=(datetime.now(UTC) - writer.stamp(
                               receipt["read_finished_utc"])).total_seconds(),
                           archive_age_seconds=(datetime.now(UTC) - writer.stamp(
                               index["snapshot_observed_utc"])).total_seconds())
            if mode == "negative_replay":
                from collector.prewatch_ready import build_ready

                # Real authenticated source, deliberately replay-only, never a live clock override.
                packet = build_ready([feed], ids, datetime.now(UTC), replay=True)
                answer = reject_replay(book, packet)
                summary["status"] = answer["reason"]
            else:
                from collector.prewatch_ready_integration import prepare

                require(
                    bool(env.get("PREWATCH_LEDGER_ACCESS_TOKEN"))
                    and bool(env.get("PREWATCH_LEDGER_SPREADSHEET_ID"))
                    and env["PREWATCH_LEDGER_SPREADSHEET_ID"] != book.id,
                    "INDEPENDENT_READ_CONFIGURATION_REQUIRED",
                )
                packet = prepare(
                    feed, archive, notes, receipt["records"], datetime.now(UTC),
                    read_ledger=True, release_receipt=receipt,
                )
                if packet["status"] != "SOURCE_READY":
                    summary["status"] = "NO_ELIGIBLE_RACE"
                else:
                    fresh_rechecks(packet, archive, index)
                    summary["rechecks"] = "AUTHENTIC_SOURCE_RECHECKS_PASS"
                    # #237's LIVE gate is unconditionally blocked today. Do not
                    # add a bypass or a fabricated qualified DRAFT here.
                    summary["status"] = "PIT_POSITIVE_WRITE_NOT_AUTHORIZED"
    after = snapshot(book)
    require(before == after and book.write_attempts == 0, "TEST_LEDGER_CHANGED")
    summary.update({"before": before, "after": after, "unchanged": True})
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=sorted(MODES), required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(run(args.mode, os.environ), sort_keys=True))
    except ValueError as exc:
        # Only expose short validation reason codes, never a provider body.
        reason = str(exc)
        print(reason if re.fullmatch(r"[A-Z0-9_]{3,100}", reason)
              else "TEST_RUNTIME_FAILED_CLOSED")
        raise SystemExit(1) from None
    except Exception:  # noqa: BLE001 - terminal credential boundary; redact unexpected errors
        print("TEST_RUNTIME_FAILED_CLOSED")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
