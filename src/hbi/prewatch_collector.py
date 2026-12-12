"""Stage a completed Collector publication for the scheduled research run."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from zoneinfo import ZoneInfo

from .cloud_run001_archive import audit_release
from .collector_handoff import SOURCE_REPO, select_collector_run
from .prewatch_terminal import classify_collector_scope

WAIT_SECONDS = 600
POLL_SECONDS = 30
STALE = "COLLECTOR_ARCHIVE_STALE_OR_WRONG_DAY"
MISSING = "COLLECTOR_SAME_DAY_ORIGINAL_UNAVAILABLE"


def verify_publication(root: Path, day: str, *, clock):
    archives = list((root / "release-assets").glob(f"rikstoto-{day}-*.zip"))
    if len(archives) != 1:
        raise ValueError("COLLECTOR_SAME_DAY_ARCHIVE_MISSING_OR_AMBIGUOUS")
    archive = archives[0]
    checksum = archive.with_name(archive.name + ".sha256")
    receipt = audit_release(archive, checksum)
    if receipt["date_oslo"] != day:
        raise ValueError("COLLECTOR_ARCHIVE_WRONG_DAY")
    index = json.loads((root / "prewatch_feed/index.json").read_bytes())
    now = clock()
    report = classify_collector_scope(index, day=day, run_id=receipt["run_id"], now=now)
    observed = report["observed_at_utc"]
    if report["reason"] == STALE:
        # The classifier has already validated the date, run ID and clock.
        observed = index["snapshot_observed_utc"]
    report.update(archive_sha256=receipt["archive_sha256"], freshness_checked_at_utc=now.isoformat(),
                  snapshot_age_seconds=(now - datetime.fromisoformat(observed)).total_seconds()
                  if observed else None)
    return archive, checksum, report


def stage(root: Path, *, list_runs, download, clock, elapsed, pause):
    day = clock().astimezone(ZoneInfo("Europe/Oslo")).date().isoformat()
    deadline = elapsed() + WAIT_SECONDS
    previous = None
    checked = None
    while True:
        run = select_collector_run(list_runs(), {day}, clock())
        if run is not None and run["id"] != previous:
            previous = run["id"]
            destination = root / str(previous)
            download(previous, destination)
            archive, checksum, report = verify_publication(destination, day, clock=clock)
            report["collector_github_run_id"] = previous
            checked = archive, checksum, report
            if report["reason"] != STALE:
                return checked
        remaining = deadline - elapsed()
        if remaining <= 0:
            if checked is None:
                raise ValueError(MISSING)
            return checked
        pause(min(remaining, POLL_SECONDS))


def gh(*args):
    return subprocess.run(["gh", *args], check=True, stdout=subprocess.PIPE, timeout=40).stdout


def list_runs():
    return json.loads(gh(
        "api", "-X", "GET", f"repos/{SOURCE_REPO}/actions/workflows/rikstoto-morning.yml/runs",
        "-f", "branch=main", "-f", "status=success", "-f", "per_page=30",
    ))["workflow_runs"]


def download(run_id, destination):
    gh("run", "download", str(run_id), "--repo", SOURCE_REPO,
       "--name", "prewatch-bridge-fallback", "--dir", str(destination))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    args.root.mkdir(parents=True)
    scope_file = args.root / "scope-report.json"
    archive, checksum, report = stage(
        args.root, list_runs=list_runs, download=download, clock=lambda: datetime.now(UTC),
        elapsed=monotonic, pause=sleep,
    )
    scope_file.write_text(json.dumps(report), encoding="utf-8")
    print(json.dumps({key: report[key] for key in (
        "collector_github_run_id", "archive_sha256", "freshness_checked_at_utc", "snapshot_age_seconds",
    )}))
    scope = report["scope"]
    if not scope:
        empty_ok = report["coverage_complete"] and report["terminal_status"] in {
            "NO_PLANNED_RACES", "NO_REMAINING_BEFORE_CUTOFF",
        }
        Path("run-audit.json").write_text(json.dumps(dict(report, status="OK" if empty_ok else "BLOCKED")),
                                          encoding="utf-8")
        if not empty_ok:
            raise SystemExit(report["reason"])
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            output.write("terminal_only=true\n")
        return

    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as output:
        output.write(f"HBI_COLLECTOR_ARCHIVE_ZIP={archive}\n")
        output.write(f"HBI_COLLECTOR_ARCHIVE_SHA256={checksum}\n")
        output.write(f"HBI_COLLECTOR_DATE_OSLO={report['date_oslo']}\n")
        output.write(f"HBI_COLLECTOR_RACE_IDS_JSON={json.dumps(scope)}\n")
        output.write(f"HBI_COLLECTOR_SCOPE_REPORT={scope_file}\n")


if __name__ == "__main__":
    main()
