"""PIT-003A: bounded, original-byte T-4 source receipts; never model/bet authority.

The receipt proves what the collector actually fetched, not source publication.
Independent certification is a separate, fail-closed evaluation.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sqlite3
import stat
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from .core_pit_roster_verification import (
    AuthenticatedCollectorEvidence,
    VerifiedCollectorEvidence,
    attest_t4_receipt,
    parse_rikstoto_roster,
    parse_time,
)
from .core_shadow_pilot import plan_t4_source_receipts
from .providers.rikstoto import FetchResult, RikstotoClient

SCHEMA = "PIT_T4_SOURCE_RECEIPT_V1"
# A five-minute cron is best effort: the original 4 Nov handoff reached us
# 327.6s before T4, then the next tick arrived AFTER T4. A bounded six-minute
# wait covers that observed gap while retaining the before-T4 clock checks.
# This changes no schedule, creates no jobs and cannot certify a past receipt.
MAX_WAIT_SECONDS = 360
TARGET_BEFORE_T4_SECONDS = 60


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def write_once(path: Path, raw: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as handle:
        handle.write(raw)
    if digest(path.read_bytes()) != digest(raw):
        raise OSError("ORIGINAL_RAW_READBACK_HASH_MISMATCH")
    return digest(raw)


def _received(fetch: FetchResult, now: datetime, t4: datetime) -> list[str]:
    problems = []
    completed = fetch.response_completed_at
    if not fetch.success or fetch.status_code != 200:
        problems.append("HTTP_SOURCE_UNAVAILABLE")
    if (not isinstance(getattr(fetch, "raw_body", None), bytes)
            or fetch.response_body_sha256 != digest(fetch.raw_body)):
        problems.append("RAW_BODY_HASH_MISMATCH_OR_MISSING")
    if completed is None or completed.utcoffset() is None:
        problems.append("SOURCE_OBSERVATION_CLOCK_MISSING")
    elif completed > now:
        problems.append("OBSERVATION_AFTER_COLLECTOR_RECEIPT")
    if now >= t4 or (completed is not None and completed >= t4):
        problems.append("RESPONSE_AFTER_T4")
    return problems


def _scratch_set(payload: Any, race_number: int) -> set[str] | None:
    if not isinstance(payload, dict) or payload.get("success") is not True:
        return None
    mapping = payload.get("result")
    if not isinstance(mapping, dict):
        return None
    rows = mapping.get(str(race_number))
    if not isinstance(rows, list) or not all(type(v) is int and v > 0 for v in rows):
        return None
    if len(rows) != len(set(rows)):
        return None
    return {str(value) for value in rows}


def _schedule_start(payload: Any, race_id: str) -> datetime | None:
    if not isinstance(payload, dict):
        return None
    try:
        races = RikstotoClient().discover_races(
            FetchResult("calendar", payload, True, 200, 0.0)
        )
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    found = [race.start_time for race in races if race.race_id == race_id]
    return found[0].astimezone(UTC) if len(found) == 1 else None


def capture_one(
    target: dict[str, Any], *, client: RikstotoClient, out: Path,
    clock: Callable[[], datetime], sleeper: Callable[[float], None],
    max_wait_seconds: float = MAX_WAIT_SECONDS,
) -> dict[str, Any]:
    """Capture three existing official GETs, strictly before conservative T-4.

    A late invocation writes only a BLOCKED receipt and makes ZERO provider GETs.
    Raw bodies remain immutable and outside the mutable CORE-003 SQLite state.
    """
    race_id = str(target["race_id"])
    t4 = parse_time(target["effective_t4_utc"])
    start = parse_time(target["canonical_start_utc"])
    if t4 is None or start is None:
        raise ValueError("INVALID_RECEIPT_TARGET_CLOCK")
    now = clock().astimezone(UTC)
    item: dict[str, Any] = {
        "schema": SCHEMA, "race_id": race_id,
        "raceday_key": target["raceday_key"], "race_number": target["race_number"],
        "canonical_start_utc": start.isoformat(), "t_minus_4_utc": t4.isoformat(),
        "earliest_source_start_utc": target.get("earliest_source_start_utc"),
        "attempt_started_at_utc": now.isoformat(), "source_published_at_utc": None,
        "sources": {}, "runners": [], "blockers": [], "pit_status": "PIT_NOT_CERTIFIED",
        "bet_authority": False, "research_only": True,
    }
    blockers: set[str] = set()
    delay = (t4 - timedelta(seconds=TARGET_BEFORE_T4_SECONDS) - now).total_seconds()
    if now >= t4:
        blockers.add("MISSED_T4")
    elif delay > max_wait_seconds:
        blockers.add("T4_NOT_YET_IN_CAPTURE_WINDOW")
    else:
        if delay > 0:
            sleeper(delay)
        if clock().astimezone(UTC) >= t4:
            blockers.add("MISSED_T4")
    if blockers:
        item["blockers"] = sorted(blockers)
        item["status"] = "PENDING" if "T4_NOT_YET_IN_CAPTURE_WINDOW" in blockers else "BLOCKED"
        item["receipt_written_at_utc"] = clock().astimezone(UTC).isoformat()
        return item

    # Bound every call by the clock. Failed/partial calls NEVER create a pass.
    for role in ("racedays", "starts", "scratched"):
        if clock().astimezone(UTC) >= t4:
            blockers.add("MISSED_T4")
            break
        request_at = clock().astimezone(UTC)
        try:
            if role == "racedays":
                fetch = client.racedays(retain_raw_body=True)
            elif role == "starts":
                fetch = client.starts(str(target["raceday_key"]), retain_raw_body=True)
            else:
                fetch = client.scratched(str(target["raceday_key"]), retain_raw_body=True)
        except (OSError, ValueError, TypeError, TimeoutError) as exc:
            blockers.add("SOURCE_FETCH_EXCEPTION_" + type(exc).__name__.upper())
            break
        received = clock().astimezone(UTC)
        blockers.update(_received(fetch, received, t4))
        receipt = {
            "source_uri": fetch.url,
            "request_started_at_utc": request_at.isoformat(),
            "source_observed_at_utc": (
                fetch.response_completed_at.isoformat()
                if fetch.response_completed_at is not None else None
            ),
            "collector_received_at_utc": received.isoformat(),
            "source_published_at_utc": None,
            "http_date": fetch.http_date, "etag": fetch.http_etag,
            "last_modified": fetch.http_last_modified, "http_status": fetch.status_code,
            "raw_sha256": fetch.response_body_sha256, "raw_path": None,
        }
        if isinstance(getattr(fetch, "raw_body", None), bytes):
            fname = role + ".raw.json"
            try:
                receipt["raw_sha256"] = write_once(out / fname, fetch.raw_body)
                receipt["raw_path"] = fname
            except (OSError, FileExistsError):
                blockers.add("ORIGINAL_RAW_ARCHIVE_WRITE_FAILED")
        item["sources"][role] = receipt
        if role == "starts":
            roster, error = parse_rikstoto_roster(
                json.dumps(fetch.payload) if isinstance(fetch.payload, dict) else None,
                int(target["race_number"]), str(target["raceday_key"])
            )
            if error:
                blockers.add(error)
            else:
                item["runners"] = [
                    {"start_number": int(k), "horse_name": v["name"],
                     "registration_number": v["reg"], "scratched": v["scratched"]}
                    for k, v in sorted(roster["all"].items(), key=lambda kv: int(kv[0]))
                ]
        if role == "scratched":
            flags = _scratch_set(fetch.payload, int(target["race_number"]))
            if flags is None:
                blockers.add("UNVERIFIED_SCRATCH_SOURCE")
            elif {str(r["start_number"]) for r in item["runners"] if r["scratched"]} != flags:
                blockers.add("SCRATCH_REVISION_CONFLICT")
        if role == "racedays":
            official = _schedule_start(fetch.payload, race_id)
            if official is None:
                blockers.add("INDEPENDENT_START_CLOCK_MISSING")
            elif official != start or official < t4 + timedelta(minutes=4):
                blockers.add("START_CLOCK_CONFLICT")
            else:
                item["source_start_utc"] = official.isoformat()
        if received >= t4:
            blockers.add("RESPONSE_AFTER_T4")
            break
    if set(item["sources"]) != {"racedays", "starts", "scratched"}:
        blockers.add("INCOMPLETE_T4_SOURCE_SET")
    registrations = [r["registration_number"] for r in item["runners"]]
    if not registrations or any(
        not isinstance(reg, str) or not reg.strip()
        or reg.upper().startswith(("TMP", "TEMP", "UNKNOWN"))
        for reg in registrations
    ) or len(registrations) != len(set(registrations)):
        blockers.add("STABLE_CROSS_PROVIDER_ID_NOT_ATTESTED")
    if item["sources"] and not blockers:
        item["status"] = "SOURCE_OBSERVED_BEFORE_T4"
    else:
        item["status"] = "BLOCKED"
    # Even valid receipts cannot prove publication or independent PIT on their own.
    blockers.add("SOURCE_PUBLICATION_UNATTESTED")
    blockers.add("COLLECTOR_ARCHIVE_NOT_CORROBORATED")
    item["blockers"] = sorted(blockers)
    item["receipt_written_at_utc"] = clock().astimezone(UTC).isoformat()
    return item


def run_source_capture(
    db: Path, out: Path, *, client: RikstotoClient | None = None,
    clock: Callable[[], datetime] | None = None,
    sleeper: Callable[[float], None] | None = None,
    max_wait_seconds: float = MAX_WAIT_SECONDS,
) -> dict[str, Any]:
    clock = clock or (lambda: datetime.now(UTC))
    sleeper = sleeper or time.sleep
    out.mkdir(parents=True, exist_ok=False)
    uri = "file:" + str(db.resolve()) + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    try:
        plan = plan_t4_source_receipts(connection, now=clock(), max_races=2)
    finally:
        connection.close()
    provider = client or RikstotoClient()
    records = []
    for index, target in enumerate(plan["eligible"], 1):
        folder = out / f"race-{index:03d}"
        folder.mkdir(exist_ok=False)
        receipt = capture_one(
            target, client=provider, out=folder, clock=clock,
            sleeper=sleeper, max_wait_seconds=max_wait_seconds,
        )
        receipt_bytes = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode()
        write_once(folder / "receipt.json", receipt_bytes)
        records.append({
            "race_id": receipt["race_id"], "status": receipt["status"],
            "blockers": receipt["blockers"],
            "receipt_path": str(folder.relative_to(out) / "receipt.json"),
            "receipt_sha256": digest(receipt_bytes),
        })
    index = {
        "schema": "PIT_T4_CAPTURE_INDEX_V1", "authority": "SOURCE_RESEARCH_ONLY_NO_BET",
        "created_at_utc": clock().astimezone(UTC).isoformat(),
        "plan": plan, "records": records, "bet_authority": False,
    }
    write_once(out / "index.json", (json.dumps(index, indent=2, sort_keys=True) + "\n").encode())
    return index


def _collector_meeting_source_path(
    collector_root: Path, manifest_path: Path, raceday_key: str,
    member: object,
) -> Path | None:
    """Read only an original member under this manifest's physical meeting.

    SHA matching alone does not bind an arbitrary absolute/traversing file or
    another meeting's identical bytes to the authenticated Collector artifact.
    Refuse symlinks in every path component, not only at the final file.
    """
    if (
        not isinstance(member, str) or not member
        or "\\" in member
    ):
        return None
    relative = PurePosixPath(member)
    if (
        relative.is_absolute()
        or member != relative.as_posix()
        or any(part in (".", "..") for part in member.split("/"))
    ):
        return None
    if collector_root.is_symlink():
        return None
    candidate = collector_root.joinpath(*relative.parts)
    meeting = manifest_path.parent / "meetings" / raceday_key
    try:
        # Match the exact physical meeting, rather than an unrelated
        # source that happens to have a valid manifest-declared SHA.
        candidate.relative_to(meeting)
        partial = collector_root
        for part in relative.parts:
            partial = partial / part
            if partial.is_symlink():
                return None
        if not candidate.is_file():
            return None
        if not candidate.resolve(strict=True).is_relative_to(
            meeting.resolve(strict=True)
        ):
            return None
    except (OSError, ValueError):
        return None
    return candidate


def verify_collector_original(
    collector_root: Path, provenance_path: Path, receipt: dict,
) -> VerifiedCollectorEvidence | None:
    """Offline original PDF + /starts replay; not a LIVE origin capability.

    A provenance document alone is not authentication. The LIVE wrapper
    obtains exact original bytes and metadata directly through GitHub.
    """
    try:
        origin = json.loads(provenance_path.read_text(encoding="utf-8"))
        race_id = str(receipt["race_id"])
        key = str(receipt["raceday_key"])
        race_no = int(receipt["race_number"])
        t4 = parse_time(receipt["t_minus_4_utc"])
        race_start = parse_time(receipt["canonical_start_utc"])
        from .collector_handoff import authenticated_collector_origin

        if (
            t4 is None or race_start is None
            or race_id != f"RIKSTOTO:{key}:{race_no}"
            or not authenticated_collector_origin(origin)
            or origin.get("workflow_name") != "Daily Rikstoto full programs – 07 Oslo"
            or origin.get("obtained_via_authenticated_gh_cli") is not True
            or type(origin.get("github_run_id")) is not int
            or origin["github_run_id"] <= 0
            or parse_time(origin.get("created_at_utc")) is None
            or parse_time(origin["created_at_utc"]) >= t4
        ):
            return None
        roots = sorted(collector_root.glob("**/manifest.json"))
        if len(roots) != 1 or roots[0].is_symlink():
            return None
        manifest_path = roots[0]
        archive_sha256 = digest(manifest_path.read_bytes())
        manifest = json.loads(manifest_path.read_bytes())
        if manifest.get("date_oslo") != key[-10:] or manifest.get("status") not in {
            "CAPTURED_UNVERIFIED", "COMPLETE", "PARTIAL", "SOURCE_AUDITED", "REVIEW_REQUIRED"
        }:
            # Unrecognized status is not itself proof of an original archive.
            return None
        meetings = [
            row for row in manifest.get("meetings", [])
            if row.get("meeting_id") == key
            and row.get("is_multi_track_product") is False
        ]
        if len(meetings) != 1:
            return None
        meeting = meetings[0]
        audit = meeting.get("startlist_pdf_audit") or {}
        if (
            audit.get("status") != "MATCHED_AS_OF_SNAPSHOT"
            or race_no not in audit.get("verified_race_numbers", [])
        ):
            return None
        # Meeting listing identifies the FIRST race only. Every physical race
        # clock is independently read from its own original PDF page below.
        if race_no == 1:
            from zoneinfo import ZoneInfo

            local = datetime.fromisoformat(str(meeting["listing_source"]["start_time"]))
            if local.utcoffset() is None:
                local = local.replace(tzinfo=ZoneInfo("Europe/Oslo"))
            if local.astimezone(UTC) != race_start:
                return None
        requests = manifest.get("requests")
        if not isinstance(requests, list):
            return None
        expected_urls = {
            "starts": "https://www.rikstoto.no/api/racedays/" + key + "/starts",
            "pdf": "https://www.rikstoto.no/api/programdownload/ProgramPdf/Utvidet/" + key,
        }
        matched: dict[str, tuple[dict, bytes]] = {}
        for role, url in expected_urls.items():
            entries = [r for r in requests if r.get("url") == url]
            if len(entries) != 1:
                return None
            entry = entries[0]
            when = parse_time(entry.get("at_utc"))
            if when is None or when >= t4:
                return None
            filename = entry.get("raw_path") if role == "starts" else entry.get("path")
            source_path = _collector_meeting_source_path(
                collector_root, manifest_path, key, filename
            )
            if source_path is None:
                return None
            raw = source_path.read_bytes()
            if digest(raw) != entry.get("sha256"):
                return None
            matched[role] = (entry, raw)
        original, err = parse_rikstoto_roster(
            matched["starts"][1].decode("utf-8"), race_no, key
        )
        if err or original is None:
            return None
        # Match exact physical race page, all original entrants and PDF clock.
        # Unlike the earlier implementation, this works for races 2..N.
        from .collector_handoff import pdf_field
        try:
            pdf_clock = pdf_field(
                matched["pdf"][1], race_no, original["all"], key[-10:]
            )
        except (ValueError, ImportError, RuntimeError):
            return None
        if parse_time(pdf_clock) != race_start:
            return None
        observed = {
            str(row["start_number"]): {
                "name": row["horse_name"],
                "scratched": row["scratched"],
                "reg": row["registration_number"],
            }
            for row in receipt.get("runners", []) if isinstance(row, dict)
        }
        if observed != original["all"] or len(observed) != len(receipt.get("runners", [])):
            return None
        return VerifiedCollectorEvidence(
            race_id=race_id,
            archive_sha256=archive_sha256,
            github_run_id=origin["github_run_id"],
            source_repository=origin["source_repository"],
            observed_at_utc=max(
                matched["starts"][0]["at_utc"],
                matched["pdf"][0]["at_utc"],
            ),
            original_bytes_sha256_verified=True,
            full_field_pdf_startlist_reconciled=True,
            origin_authenticated_independently=True,
            version_identical_to_t4=True,
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None


# Bound the existing original-artifact recovery to one archive per attestation.
_MAX_COLLECTOR_ZIP = 64 * 1024 * 1024
_MAX_COLLECTOR_EXPANDED = 256 * 1024 * 1024


def _github_bytes(endpoint: str) -> bytes:
    """Use the existing authenticated gh transport. Never expose token/stderr."""
    return subprocess.run(
        ["gh", "api", endpoint], check=True, capture_output=True, timeout=30,
    ).stdout


def recover_authenticated_collector(provenance_path: Path):
    """Treat staged provenance solely as a locator, not a source of authority.

    Re-fetch exact run + artifact metadata and original ZIP via authenticated
    GitHub API. Return a reason on failure, with no extracted local fallback.
    """
    from .collector_handoff import SOURCE_REPO

    try:
        if provenance_path.is_symlink():
            raise ValueError("COLLECTOR_LOCATOR_SYMLINK")
        locator = json.loads(provenance_path.read_bytes())
        run_id = locator.get("github_run_id")
        if type(run_id) is not int or run_id <= 0:
            raise ValueError("COLLECTOR_RUN_ID_INVALID")
        base = f"repos/{SOURCE_REPO}/actions"
        run = json.loads(_github_bytes(f"{base}/runs/{run_id}"))
        if run.get("id") != run_id:
            raise ValueError("COLLECTOR_RUN_ID_CONFLICT")
        inventory = json.loads(_github_bytes(f"{base}/runs/{run_id}/artifacts?per_page=100"))
        items = inventory["artifacts"]
        if not isinstance(items, list) or inventory["total_count"] != len(items):
            raise ValueError("COLLECTOR_ARTIFACT_INVENTORY_INCOMPLETE")
        matches = [item for item in items if item.get("name") == "rikstoto-morning-programs"]
        if len(matches) != 1:
            raise ValueError("COLLECTOR_ARTIFACT_NOT_UNIQUE")
        artifact = matches[0]
        artifact_id = artifact.get("id")
        size = artifact.get("size_in_bytes")
        expected = artifact.get("digest")
        link = artifact.get("workflow_run") or {}
        repo_id = (run.get("repository") or {}).get("id")
        head_repo_id = (run.get("head_repository") or {}).get("id")
        if (
            type(artifact_id) is not int or artifact_id <= 0
            or type(size) is not int or not 0 < size <= _MAX_COLLECTOR_ZIP
            or not isinstance(expected, str) or not re.fullmatch("sha256:[0-9a-f]{64}", expected)
            or artifact.get("expired") is not False
            or link.get("id") != run_id or link.get("head_branch") != "main"
            or link.get("head_sha") != run.get("head_sha")
            or type(repo_id) is not int or repo_id <= 0 or repo_id != head_repo_id
            or link.get("repository_id") != repo_id or link.get("head_repository_id") != head_repo_id
        ):
            raise ValueError("COLLECTOR_ARTIFACT_METADATA_CONFLICT")
        raw = _github_bytes(f"{base}/artifacts/{artifact_id}/zip")
        if len(raw) != size or "sha256:" + digest(raw) != expected:
            raise ValueError("COLLECTOR_ARCHIVE_HASH_OR_SIZE_MISMATCH")
        return (run, artifact, raw), "AUTHENTICATED_ZIP_RECOVERED"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
        # No provider payload, token, stderr, or untrusted path in logs.
        reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("COLLECTOR_") else "COLLECTOR_AUTHENTICATED_DOWNLOAD_UNAVAILABLE"
        return None, reason


def verify_live_collector_original(recovered, receipt: dict, receipt_dir: Path):
    """Re-use offline replay only AFTER authenticating the original ZIP.

    Availability, metadata and exact T4 starts bytes are bound to this race.
    Identity/history/model requirements remain separate PIT blockers.
    """
    from .collector_handoff import (
        OriginalArchive, select_collector_run,
    )

    if recovered is None:
        return None, "COLLECTOR_AUTHENTICATED_ARCHIVE_UNAVAILABLE"
    run, artifact, raw = recovered
    try:
        key = receipt["raceday_key"]
        race_id = receipt["race_id"]
        number = receipt["race_number"]
        t4 = parse_time(receipt["t_minus_4_utc"])
        start = parse_time(receipt["canonical_start_utc"])
        if (
            type(number) is not int or number <= 0
            or race_id != f"RIKSTOTO:{key}:{number}"
            or t4 is None or start is None or t4 > start - timedelta(minutes=4)
        ):
            raise ValueError("COLLECTOR_PHYSICAL_RACE_OR_CUTOFF_INVALID")
        actor = run.get("actor") or {}
        if (
            select_collector_run([run], {key[-10:]}, t4 - timedelta(microseconds=1)) is None
            or type(actor.get("id")) is not int or actor["id"] <= 0
            or not isinstance(actor.get("login"), str) or not actor["login"]
        ):
            raise ValueError("COLLECTOR_RUN_ORIGIN_OR_CLOCK_UNVERIFIED")
        created = parse_time(run.get("created_at"))
        completed = parse_time(run.get("updated_at"))
        uploaded = parse_time(artifact.get("created_at"))
        updated = parse_time(artifact.get("updated_at"))
        if (
            any(value is None for value in (created, completed, uploaded, updated))
            or not created <= uploaded <= updated <= completed < t4
        ):
            raise ValueError("COLLECTOR_ARTIFACT_NOT_AVAILABLE_BEFORE_T4")

        # Recheck original T4 bytes, source clocks and field/scratch/clock
        # semantics, not merely the receipt's caller-provided booleans.
        bodies = {}
        for role in ("racedays", "starts", "scratched"):
            row = receipt["sources"][role]
            request = parse_time(row.get("request_started_at_utc"))
            observed = parse_time(row.get("source_observed_at_utc"))
            received = parse_time(row.get("collector_received_at_utc"))
            path = receipt_dir / (role + ".raw.json")
            if (
                row.get("raw_path") != path.name or path.is_symlink()
                or row.get("http_status") != 200
                or any(value is None for value in (request, observed, received))
                or not request <= observed <= received < t4
            ):
                raise ValueError("COLLECTOR_T4_ORIGINAL_OR_CLOCK_UNVERIFIED")
            body = path.read_bytes()
            if digest(body) != row.get("raw_sha256"):
                raise ValueError("COLLECTOR_T4_ORIGINAL_HASH_MISMATCH")
            bodies[role] = body
        parsed, error = parse_rikstoto_roster(bodies["starts"].decode("utf-8"), number, key)
        if error or parsed is None:
            raise ValueError("COLLECTOR_T4_STARTS_INVALID")
        flags = _scratch_set(json.loads(bodies["scratched"]), number)
        if flags is None or flags != set(parsed["all"]) - set(parsed["active"]):
            raise ValueError("COLLECTOR_T4_SCRATCH_CONFLICT")
        if _schedule_start(json.loads(bodies["racedays"]), race_id) != start:
            raise ValueError("COLLECTOR_T4_RACE_CLOCK_CONFLICT")

        # Exact ZIP digest is checked by the authenticated recovery. Refuse
        # duplicate members, traversal, symlinks and oversized extraction.
        with tempfile.TemporaryDirectory(prefix="pit-collector-") as folder:
            root = Path(folder) / "original"
            root.mkdir()
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                members = zf.infolist()
                if (
                    len(members) > 10000
                    or len({item.filename for item in members}) != len(members)
                    or sum(item.file_size for item in members) > _MAX_COLLECTOR_EXPANDED
                ):
                    raise ValueError("COLLECTOR_UNSAFE_ZIP_MEMBERS")
                for item in members:
                    name = item.filename.rstrip("/")
                    member = PurePosixPath(name)
                    mode = stat.S_IFMT(item.external_attr >> 16)
                    if (
                        not name or "\\" in name or member.is_absolute()
                        or member.as_posix() != name
                        or any(part in ("", ".", "..") for part in name.split("/"))
                        or mode not in (0, stat.S_IFDIR, stat.S_IFREG)
                    ):
                        raise ValueError("COLLECTOR_UNSAFE_ZIP_MEMBERS")
                zf.extractall(root)

            archive = OriginalArchive(root)
            starts_receipt, original_starts = archive.request(key, "starts", race_id, t4)
            pdf_receipt, original_pdf = archive.request(key, "pdf", race_id, t4)
            for record, status in ((starts_receipt, "JSON_OK"), (pdf_receipt, "PDF_OK")):
                when = parse_time(record.get("at_utc"))
                if (
                    record.get("status") != status
                    or record.get("raw_readback_verified") is not True
                    or when is None or not created <= when <= uploaded < t4
                ):
                    raise ValueError("COLLECTOR_MANIFEST_CLOCK_OR_READBACK_UNVERIFIED")
            if original_starts != bodies["starts"]:
                raise ValueError("COLLECTOR_T4_VERSION_MISMATCH")
            # This provenance document is constructed ONLY from the authenticated
            # API response, outside the extracted archive. The offline reader
            # still performs its existing complete PDF/roster/race checks.
            origin = Path(folder) / "authenticated-origin.json"
            origin.write_text(json.dumps({
                "source_repository": run["repository"]["full_name"],
                "github_run_id": run["id"],
                "created_at_utc": run["created_at"],
                "event": run["event"],
                "conclusion": run["conclusion"],
                "workflow_name": run["name"],
                "workflow_id": run["workflow_id"],
                "workflow_path": run["path"],
                "head_branch": run["head_branch"],
                "head_repository": run["head_repository"]["full_name"],
                "actor_id": actor["id"],
                "actor_login": actor["login"],
                "obtained_via_authenticated_gh_cli": True,
            }), encoding="utf-8")
            replay = verify_collector_original(root, origin, receipt)
            if replay is None:
                raise ValueError("COLLECTOR_ORIGINAL_FULL_FIELD_REPLAY_BLOCKED")
            return AuthenticatedCollectorEvidence(
                race_id=race_id,
                archive_sha256=digest(raw),
                github_run_id=run["id"],
                source_repository=run["repository"]["full_name"],
                observed_at_utc=replay.observed_at_utc,
                original_bytes_sha256_verified=True,
                full_field_pdf_startlist_reconciled=True,
                origin_authenticated_independently=True,
                version_identical_to_t4=True,
                artifact_id=artifact["id"],
                artifact_available_at_utc=completed.isoformat(),
                collector_head_sha=run["head_sha"],
                manifest_sha256=digest(archive.manifest_raw),
                starts_sha256=digest(original_starts),
                pdf_sha256=digest(original_pdf),
            ), "AUTHENTICATED_COLLECTOR_ORIGIN_VERIFIED"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, UnicodeError, zipfile.BadZipFile, RuntimeError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("COLLECTOR_") else "COLLECTOR_AUTHENTICATED_REPLAY_BLOCKED"
        return None, reason


def run_attestation(
    receipts: Path, model_reports: Path, out: Path,
    prior_reports: Path | None = None,
    collector_root: Path | None = None,
    collector_provenance: Path | None = None,
) -> dict[str, Any]:
    """Bind original frozen bytes from this OR previous scheduled runs.

    Never recalculate p(win), backdate a model, or replace an older report.
    """
    out.mkdir(parents=True, exist_ok=False)
    index = json.loads((receipts / "index.json").read_text())
    models: dict[str, list[tuple[datetime, dict, bytes, str]]] = {}
    roots = [model_reports]
    if prior_reports is not None:
        roots.append(prior_reports)
    for root in roots:
        if not root.is_dir():
            continue
        for report_path in sorted(root.rglob("shadow.json")):
            try:
                raw = report_path.read_bytes()
                value = json.loads(raw)
                race_id = value.get("race", {}).get("race_id")
                freeze = parse_time(value.get("report_created_at_utc"))
            except (ValueError, OSError, TypeError, AttributeError):
                continue
            if (
                isinstance(race_id, str) and freeze is not None
                and value.get("run_kind") == "PROSPECTIVE_ATTEMPT"
            ):
                models.setdefault(race_id, []).append((
                    freeze, value, raw, str(report_path)
                ))
    # The local extracted directory remains a transport locator only. The
    # original ZIP is retrieved once from GitHub, never trusted from disk.
    recovered, recovery_status = (
        recover_authenticated_collector(collector_provenance)
        if index["records"] and collector_root is not None
        and collector_provenance is not None and collector_provenance.is_file()
        else (None, "COLLECTOR_AUTHENTICATED_ARCHIVE_UNAVAILABLE")
    )
    results = []
    for row in index["records"]:
        receipt_path = receipts / row["receipt_path"]
        original = receipt_path.read_bytes()
        if digest(original) != row["receipt_sha256"]:
            raise ValueError("RECEIPT_INDEX_HASH_MISMATCH")
        receipt = json.loads(original)
        cutoff = parse_time(receipt.get("t_minus_4_utc"))
        eligible = [
            item for item in models.get(receipt["race_id"], [])
            if cutoff is not None and item[0] <= cutoff
        ]
        eligible.sort(key=lambda item: (item[0], digest(item[2])), reverse=True)
        ambiguous = bool(
            len(eligible) > 1 and eligible[0][0] == eligible[1][0]
            and digest(eligible[0][2]) != digest(eligible[1][2])
        )
        chosen = eligible[0] if eligible and not ambiguous else None
        model = chosen[1] if chosen else None
        raw = chosen[2] if chosen else None
        if ambiguous:
            receipt["blockers"] = sorted(
                set(receipt.get("blockers", [])) | {"AMBIGUOUS_SAME_INSTANT_MODEL_FREEZE"}
            )
        independent, origin_status = (
            verify_live_collector_original(recovered, receipt, receipt_path.parent)
            if recovered is not None else (None, recovery_status)
        )
        result = attest_t4_receipt(
            receipt, receipt_dir=receipt_path.parent,
            model_report=model, model_raw=raw, collector_archive=independent,
            provenance_mode="LIVE",
        )
        result["collector_origin_status"] = origin_status
        result["model_report_artifact_path"] = chosen[3] if chosen else None
        results.append(result)
    output = {
        "schema": "PIT_T4_ATTESTATION_INDEX_V1", "results": results,
        "pit_certified_count": sum(x["pit_status"] == "INDEPENDENT_PIT_CERTIFIED" for x in results),
        "bet_authority": False,
    }
    write_once(out / "index.json", (json.dumps(output, indent=2, sort_keys=True) + "\n").encode())
    return output


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    capture = sub.add_parser("capture")
    capture.add_argument("--db", type=Path, required=True)
    capture.add_argument("--out", type=Path, required=True)
    attest = sub.add_parser("attest")
    attest.add_argument("--receipts", type=Path, required=True)
    attest.add_argument("--model-reports", type=Path, required=True)
    attest.add_argument("--out", type=Path, required=True)
    attest.add_argument("--prior-model-reports", type=Path)
    attest.add_argument("--collector-root", type=Path)
    attest.add_argument("--collector-provenance", type=Path)
    args = parser.parse_args()
    result = (
        run_source_capture(args.db, args.out)
        if args.action == "capture" else
        run_attestation(
            args.receipts, args.model_reports, args.out,
            prior_reports=args.prior_model_reports,
            collector_root=args.collector_root,
            collector_provenance=args.collector_provenance,
        )
    )
    print(json.dumps({
        "schema": result["schema"], "bet_authority": False,
        "captures": len(result["records"] if args.action == "capture" else result["results"]),
        "certified": result.get("pit_certified_count", 0),
    }))


if __name__ == "__main__":
    main()
