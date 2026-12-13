"""Stage a completed Collector publication for the scheduled research run."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep
from zoneinfo import ZoneInfo

from .cloud_run001_archive import audit_release
from .cloud_run002_import import is_no_se_physical_trot
from .collector_handoff import SOURCE_REPO, OriginalArchive, select_collector_run
from .prewatch_terminal import classify_collector_scope

WAIT_SECONDS = 600
POLL_SECONDS = 30
STALE = "COLLECTOR_ARCHIVE_STALE_OR_WRONG_DAY"
MISSING = "COLLECTOR_SAME_DAY_ORIGINAL_UNAVAILABLE"


def exclude_out_of_scope_races(report: dict, meetings: list[dict]) -> None:
    eligible, excluded = set(), set()
    for meeting in meetings:
        meeting_id = meeting.get("meeting_id")
        numbers = meeting.get("race_numbers")
        if not isinstance(meeting_id, str) or not isinstance(numbers, list):
            continue
        race_ids = {f"RIKSTOTO:{meeting_id}:{number}" for number in numbers if type(number) is int}
        listed = meeting.get("listing_source")
        country = listed.get("country") if isinstance(listed, dict) else None
        multi_track = meeting.get("is_multi_track_product")
        if (isinstance(listed, dict) and listed.get("meeting_id") == meeting_id
                and meeting.get("source_date") == report["date_oslo"]
                and (multi_track is True or (multi_track is False
                     and isinstance(country, str) and re.fullmatch(r"[A-Z]{2}", country)
                     and listed.get("sport_type") in {"T", "G"}
                     and not is_no_se_physical_trot(meeting)))):
            excluded.update(race_ids)
        else:
            eligible.update(race_ids)
    outside = excluded - eligible
    for row in report["records"]:
        if row["race_id"] in outside:
            row.update(terminal_status="OUTSIDE_NO_SE_PHYSICAL_SCOPE", source_ready=False)
    if report["scope"]:
        report["scope"] = [race_id for race_id in report["scope"] if race_id not in outside]
        if not report["scope"]:
            report.update(terminal_status="BLOCKED", reason="COLLECTOR_NO_UPCOMING_NO_SE_PHYSICAL_RACES")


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
    if report["records"]:
        source = OriginalArchive(archive)
        try:
            exclude_out_of_scope_races(report, source.manifest["meetings"])
        finally:
            source.zipped.close()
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
