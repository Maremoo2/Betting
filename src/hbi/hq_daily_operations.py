"""Assemble a Nordic research day from published CORE-003 originals."""

import argparse
import json
import os
import re
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path
from zipfile import ZipFile

from .hq_acceptance import COLLECTOR_REPOSITORY, pinned_zip, run
from .private_win_archive import _put_once
from .prospective_outcome_scorecard import digest
from .providers.rikstoto import OSLO

REPO = "Maremoo2/Betting"
PREFIXES = {
    "ledger": "research-ledger",
    "core": "core003-pilot-report",
    "cohort": "bet-mvp-shadow",
    "handoff": "collector-handoff",
    "collector": "pit003a-collector-evidence",
}


def pages(endpoint):
    if os.environ.get("GITHUB_REPOSITORY") != REPO:
        raise ValueError("Unexpected source repository")
    return json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp", endpoint]))


def day_runs(day):
    """Filter UTC API inventory on the exact Oslo civil-day bounds."""
    start = datetime.combine(day, datetime.min.time(), tzinfo=OSLO)
    end = start + timedelta(days=1)
    query = f"created={start.date() - timedelta(days=1)}..{end.date()}"
    endpoint = f"repos/{REPO}/actions/workflows/core-003-shadow-pilot.yml/runs?branch=main&{query}&per_page=100"
    return sorted(
        (r for page in pages(endpoint) for r in page["workflow_runs"]
         if start <= datetime.fromisoformat(r["created_at"]) < end),
        key=lambda r: (r["created_at"], r["id"]),
    )


def morning_aggregate_source(day, archive):
    """Select only the exact scheduled Oslo-day original; never a latest fallback."""
    source = {"repository": COLLECTOR_REPOSITORY, "date": day.isoformat()}

    def blocked(reason):
        return {**source, "status": "BLOCKED", "reason": reason}

    start = datetime.combine(day, datetime.min.time(), tzinfo=OSLO)
    end = start + timedelta(days=1)
    query = f"created={start.date() - timedelta(days=1)}..{end.date()}"
    endpoint = (f"repos/{COLLECTOR_REPOSITORY}/actions/workflows/rikstoto-morning.yml/runs"
                f"?branch=main&event=schedule&{query}&per_page=100")
    try:
        runs = [r for page in pages(endpoint) for r in page["workflow_runs"]
                if start <= datetime.fromisoformat(r["created_at"]) < end
                and r.get("event") == "schedule" and r.get("head_branch") == "main"
                and r.get("status") == "completed" and r.get("conclusion") == "success"]
        if len(runs) != 1:
            return blocked("MORNING_RUN_MISSING_OR_AMBIGUOUS")
        run_id = runs[0]["id"]
        if type(run_id) is not int or run_id < 1:
            raise ValueError("Invalid Collector run ID")
        source["run_id"] = run_id
        matches = [a for page in pages(f"repos/{COLLECTOR_REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100")
                   for a in page["artifacts"] if a["name"] == "rikstoto-morning-programs"]
        if len(matches) != 1 or matches[0].get("expired") is not False:
            return blocked("MORNING_ORIGINAL_MISSING_OR_AMBIGUOUS")
        artifact = matches[0]
        pin = artifact.get("digest") or ""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", pin):
            return blocked("MORNING_ORIGINAL_PIN_MISSING")
        if type(artifact.get("id")) is not int or artifact["id"] < 1:
            raise ValueError("Invalid Collector artifact ID")
        artifact_id = str(artifact["id"])
        pinned_zip(archive, artifact_id, pin[7:], download=True, repository=COLLECTOR_REPOSITORY)
    except subprocess.CalledProcessError:
        return blocked("MORNING_ORIGINAL_ACCESS_UNAVAILABLE")
    return {**source, "status": "VERIFIED_ARCHIVE", "artifact_id": artifact_id, "sha256": pin[7:]}


def inventory(day, archive, *, norwegian_aggregate_replay=False):
    runs = day_runs(day)
    pinned = {}

    def retain(artifact, pin):
        try:
            pinned_zip(archive, artifact, pin, download=True)
        except subprocess.CalledProcessError:
            return False
        pinned[artifact] = pin
        return True

    sources = []
    gaps = []
    for entry in runs:
        rid = entry["id"]
        if entry["status"] != "completed":
            gaps.append({"run_id": rid, "reason": entry["conclusion"] or entry["status"]})
            continue
        if entry["conclusion"] != "success":
            gaps.append({"run_id": rid, "reason": entry["conclusion"]})
        # A later sidecar failure or cancellation cannot revoke an original
        # published by the source job. Inspect artifacts for every terminal run.
        names = {f"{prefix}-{rid}": key for key, prefix in PREFIXES.items()}
        names["core003-pilot-state"] = "db"
        matches = {}
        try:
            listing = pages(f"repos/{REPO}/actions/runs/{rid}/artifacts?per_page=100")
        except subprocess.CalledProcessError:
            gaps.append({"run_id": rid, "reason": "ARTIFACT_INVENTORY_UNAVAILABLE"})
            continue
        for page in listing:
            for artifact in page["artifacts"]:
                key = names.get(artifact["name"])
                pin = artifact.get("digest") or ""
                if key and not artifact["expired"] and pin.startswith("sha256:"):
                    if key in matches:
                        raise ValueError(f"Duplicate artifact role: {rid}/{key}")
                    matches[key] = (str(artifact["id"]), pin.removeprefix("sha256:"))
        for role in ("core", "cohort"):
            if role in matches:
                artifact, pin = matches[role]
                if not retain(artifact, pin):
                    matches.pop(role)
                    gaps.append({"run_id": rid, "role": role, "reason": "ORIGINAL_DOWNLOAD_FAILED"})
        missing = set(names.values()) - matches.keys()
        if missing:
            gaps.append({"run_id": rid, "missing_roles": sorted(missing)})
        sources.append((rid, matches))
    required = {"core", "cohort", "collector", "handoff", "db"}
    complete = [(rid, files) for rid, files in sources if required <= files.keys()]
    if not complete:
        raise ValueError("No completed run with all primary report inputs")

    def member_pin(artifact, name):
        with ZipFile(archive / f"{artifact}.zip") as z:
            return digest(z.read(name))

    for rid, files in reversed(complete):
        failed = [role for role in required if not retain(*files[role])]
        if failed:
            gaps.append({"run_id": rid, "missing_roles": sorted(failed), "reason": "ORIGINAL_DOWNLOAD_FAILED"})
            continue
        # The daily view can verify the current observations even if the
        # cumulative Research Ledger sidecar was cancelled or unavailable.
        if "ledger" not in files or not retain(*files["ledger"]):
            gaps.append({"run_id": rid, "role": "ledger", "reason": "DAILY_LEDGER_REBUILT_FROM_PRIMARY_ORIGINALS"})
            ledger = None
        else:
            ledger = files["ledger"][0]
            with ZipFile(archive / f"{ledger}.zip") as ledger_archive:
                if "index.json" not in ledger_archive.namelist():
                    gaps.append({"run_id": rid, "role": "ledger", "reason": "DAILY_LEDGER_REBUILT_FROM_PRIMARY_ORIGINALS"})
                    ledger = None
        break
    else:
        raise ValueError("No complete report source could be recovered")

    args = ["--date", day.isoformat(), "--run", str(rid), "--report-at", datetime.now(OSLO).isoformat(),
            "--db", "pilot.sqlite"]
    for role in ("core", "cohort", "handoff", "collector"):
        args.extend([f"--{role}", f"{files[role][0]}.zip"])
    if ledger is not None:
        args.extend(["--ledger", f"{ledger}.zip", "--ledger-sha", member_pin(ledger, "index.json")])
    for source_run, members in sources:
        if source_run == rid:
            continue
        for role, option, member in (
            ("cohort", "--prior-cohort", "cohort-index.json"),
            ("core", "--timing-core", "core003-pilot-report.json"),
        ):
            if role in members:
                artifact = members[role][0]
                args.extend([option, f"{artifact}.zip", member_pin(artifact, member)])
    config = {"artifacts": pinned, "state_artifact": files["db"][0], "args": args,
              "runs": [r["id"] for r in runs], "gaps": gaps, "compare_atg_calendar": True}
    if norwegian_aggregate_replay:
        config["norwegian_aggregate_source"] = morning_aggregate_source(day, archive)
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    for name in ("archive", "stage", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--norwegian-aggregate-replay", action="store_true",
                        help="Opt-in daily isolated aggregate replay; never canonical admission")
    args = parser.parse_args()
    archive = args.archive.resolve()
    archive.mkdir(parents=True, exist_ok=True)
    config = inventory(args.date, archive, norwegian_aggregate_replay=args.norwegian_aggregate_replay)
    snapshot = json.dumps(config, indent=2, sort_keys=True).encode()
    _put_once(archive / f"day-{digest(snapshot)}.json", snapshot)
    output = args.output.resolve()
    report = run(config, archive, args.stage.resolve(), output)
    rendered = json.loads((output / "betting-hq.json").read_bytes())
    at = config["args"].index("--report-at") + 1
    config["args"][at] = rendered["report_at"]
    config["result_versions"] = {
        row["race_id"]: row["result_version_sha256"]
        for row in report["results"] if row["status"] == "LINKED"
    }
    calendar = report.get("calendar_reconciliation") or {}
    config["compare_atg_calendar"] = False
    if calendar.get("status") == "VERIFIED_BYTES":
        config["atg_calendar_sha256"] = calendar["sha256"]
    replay = json.dumps(config, indent=2, sort_keys=True).encode()
    _put_once(archive / f"day-replay-{digest(replay)}.json", replay)


if __name__ == "__main__":
    main()
