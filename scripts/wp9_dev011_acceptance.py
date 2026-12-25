"""Bounded genuine GitHub GET recovery and isolated restart readback, NO BET."""
from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from hbi.dev011_recovery import GitHubCLI, Recovery
from hbi.state_artifact import private_pilot_recovery

REPO = "Maremoo2/Betting"


def run(root):
    mount, first, second = (root / n for n in ("temporary-archive", "first", "restored"))
    mount.mkdir(mode=0o700)
    with Recovery(first, REPO) as recovery:
        before = recovery.sync(GitHubCLI(), max_calls=16, scan_pages=2)
        verified = {k: (v["zip_sha256"], v["attempts"])
                    for k, v in recovery.state["entries"].items() if v["status"] == "VERIFIED"}
    checkpoint = private_pilot_recovery(mount, first, publish=True)
    restored = private_pilot_recovery(mount, second)
    assert checkpoint == restored
    with Recovery(second, REPO) as recovery:
        after_restore = recovery.report()
        assert before == after_restore
        for key, (digest, attempts) in verified.items():
            row = recovery.state["entries"][key]
            assert row["status"] == "VERIFIED" and row["zip_sha256"] == digest
            assert row["attempts"] == attempts
            recovery.historical_entry(row)
        after = recovery.sync(GitHubCLI(), max_calls=16, scan_pages=2)
        for key, (digest, attempts) in verified.items():
            row = recovery.state["entries"][key]
            assert row["status"] == "VERIFIED" and row["zip_sha256"] == digest
            assert row["attempts"] == attempts
        # Export through the existing fail-closed scorecard guard.
        exported = recovery.export(root / "export")
    second_checkpoint = private_pilot_recovery(mount, second, publish=True)
    assert before["bet_authority"] is after["bet_authority"] is False
    return {
        "schema": "WP9_DEV011_BOUNDED_GET_RESTART_V1",
        "repository": REPO, "first_checkpoint_sha256": checkpoint,
        "restored_checkpoint_sha256": restored, "second_checkpoint_sha256": second_checkpoint,
        "first": before, "after_restore": after_restore, "second": after,
        "verified_first_artifacts": len(verified),
        "verified_second_artifacts": after["states"].get("VERIFIED", 0),
        "verified_first_not_redownloaded": len(verified),
        "export_coverage_complete": exported["coverage_complete"],
        "restore_scope": "TEMPORARY_HOSTED_RUNNER_REOPEN_NOT_EXTERNAL_MOUNT",
        "production_written": False, "bet_authority": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="wp9-dev011-") as temp:
        report = run(Path(temp))
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, sort_keys=True))
    if report["verified_first_artifacts"] < 1 or (
        report["verified_second_artifacts"] <= report["verified_first_artifacts"]
    ):
        raise SystemExit("GENUINE_INCREMENTAL_RECOVERY_NOT_PROVEN")


if __name__ == "__main__":
    main()
