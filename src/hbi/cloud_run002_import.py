"""CLOUD-RUN-002: ingest verified Collector NO/SE program snapshots into existing HBI.

Research-only. Reuses Collector's already parsed structured_program and the original
starts/PDF receipt verifier in collector_handoff. No live odds, model or bet promotion.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .cloud_run001_archive import audit_release
from .collector_handoff import OriginalArchive, name_key
from .collector_legacy_recovery import recover_original_bindings
from .ingestion import RaceCard
from .storage import SQLiteStore

SCHEMA = "CLOUD_RUN002_COLLECTOR_SOURCE_V1"
CATEGORY = "COLLECTOR_ARCHIVED_PROGRAM_V1"
COUNTRIES = {"NO", "SE"}
HHMM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")
OSLO = ZoneInfo("Europe/Oslo")


@dataclass(frozen=True)
class SourceRace:
    card: RaceCard
    meeting_id: str
    race_no: int
    received_at: datetime
    source_uri: str
    payload: dict[str, object]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _unique_json_object(pairs):
    value = {}
    for key, member in pairs:
        if key in value:
            raise ValueError("COLLECTOR_DUPLICATE_JSON_KEY")
        value[key] = member
    return value


def _race_starts_binding(field, *, race_no: int, response_sha256: str) -> dict:
    # This is a deterministic digest of the complete parsed race array, not
    # a claim that its serialized bytes were a separate HTTP response.
    encoded = json.dumps(field, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return {"schema": "COLLECTOR_RACE_STARTS_JSON_V1",
            "pointer": f"/result/{race_no}", "response_sha256": response_sha256,
            "race_array_sha256": _sha(encoded)}


def _binding_digest(payload, race_no):
    binding = payload.get("race_starts_binding")
    if binding is None:
        return None
    if (not isinstance(binding, dict)
            or binding.get("schema") != "COLLECTOR_RACE_STARTS_JSON_V1"
            or binding.get("pointer") != f"/result/{race_no}"
            or binding.get("response_sha256") != payload.get("starts_original_sha256")
            or not isinstance(binding.get("race_array_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", binding["race_array_sha256"])):
        raise ValueError("COLLECTOR_RACE_STARTS_BINDING_INVALID")
    return binding["race_array_sha256"]


def _when(raw: object) -> datetime:
    if not isinstance(raw, str):
        raise TypeError("COLLECTOR_SOURCE_CLOCK_MISSING")
    stamp = datetime.fromisoformat(raw)
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("COLLECTOR_SOURCE_CLOCK_NAIVE")
    return stamp.astimezone(UTC)


def _time(day: str, raw: object) -> datetime:
    if not isinstance(raw, str) or HHMM.fullmatch(raw) is None:
        raise ValueError("COLLECTOR_RACE_LOCAL_START_UNATTESTED")
    local = datetime.fromisoformat(f"{day}T{raw}").replace(tzinfo=OSLO)
    if local.astimezone(UTC).astimezone(OSLO).strftime("%Y-%m-%dT%H:%M") != f"{day}T{raw}":
        raise ValueError("COLLECTOR_RACE_LOCAL_START_INVALID")
    return local.astimezone(UTC)


def prepare_source(
    archive: Path, checksum: Path, *, date_oslo: str | None = None,
    race_ids: list[str] | None = None,
) -> tuple[dict[str, object], list[SourceRace]]:
    """Validate the *entire* daily ZIP and selected NO/SE field before DB writes."""
    if race_ids is not None and (
        not isinstance(race_ids, list) or not race_ids
        or any(not isinstance(x, str) or not x for x in race_ids)
        or len(set(race_ids)) != len(race_ids)
    ):
        raise ValueError("COLLECTOR_EXPLICIT_RACE_SCOPE_INVALID")
    selected = set(race_ids) if race_ids is not None else None
    receipt = audit_release(archive, checksum)
    excluded = []
    day = str(receipt["date_oslo"])
    if date_oslo is not None and day != date_oslo:
        raise ValueError("COLLECTOR_REQUESTED_DATE_MISMATCH")
    source = OriginalArchive(archive)
    # Collector receipts retain the original Actions workspace prefix, whereas
    # the immutable release ZIP deliberately omits "output/daily/". Normalize
    # *lookup paths only* in a separate manifest view; original bytes and their
    # manifest SHA-256 are never edited or re-created.
    normalized_requests: list[dict[str, object]] = []
    for record in source.manifest.get("requests", []):
        if not isinstance(record, dict):
            raise TypeError("COLLECTOR_SOURCE_REQUEST_INVALID")
        view = dict(record)
        for column in ("path", "raw_path"):
            original_path = view.get(column)
            if isinstance(original_path, str) and original_path.startswith("output/daily/"):
                relative = original_path.removeprefix("output/daily/")
                if relative not in source.names:
                    raise ValueError("COLLECTOR_ORIGINAL_RECEIPT_PATH_MISSING")
                view[column] = relative
        normalized_requests.append(view)
    source.manifest = {**source.manifest, "requests": normalized_requests}
    manifest = source.manifest
    capture_status = manifest.get("status")
    reviewed_scope = capture_status == "REVIEW_REQUIRED" and selected is not None
    if capture_status != "CAPTURED_UNVERIFIED" and not reviewed_scope:
        # A partial day is never admissible as a complete-day capture.
        raise ValueError("COLLECTOR_UNREVIEWED_CAPTURE_STATUS")
    excluded_meetings: list[dict[str, object]] = []
    selected_meetings: set[str] = set()
    if reviewed_scope:
        # Collector publishes REVIEW_REQUIRED when day-level coverage or an
        # unrelated meeting fails QA. Only exact requested physical meetings
        # may proceed, with additional producer-contract checks below.
        warnings = manifest.get("warnings")
        if (manifest.get("completeness_verified") is not False
                or not isinstance(warnings, list)
                or any(not isinstance(w, str) or w.startswith("FATAL:") for w in warnings)):
            raise ValueError("COLLECTOR_REVIEW_CAPTURE_INVALID")
        selected_meetings = {race_id.rsplit(":", 1)[0].removeprefix("RIKSTOTO:")
                             for race_id in selected}
    prepared: list[SourceRace] = []
    seen: set[str] = set()
    seen_meetings: set[str] = set()
    for meeting in manifest["meetings"]:
        if not isinstance(meeting, dict):
            raise TypeError("COLLECTOR_INVALID_MEETING")
        listed = meeting.get("listing_source") or {}
        if listed.get("country") not in COUNTRIES or listed.get("sport_type") != "T":
            continue
        if meeting.get("is_multi_track_product") is not False:
            continue
        mid = meeting.get("meeting_id")
        if (not isinstance(mid, str) or not re.fullmatch(r"[A-Z0-9_]+_\d{4}-\d{2}-\d{2}", mid)
                or mid != listed.get("meeting_id") or meeting.get("source_date") != day):
            raise ValueError("COLLECTOR_MEETING_IDENTITY_MISMATCH")
        if reviewed_scope:
            if mid in seen_meetings:
                raise ValueError("COLLECTOR_DUPLICATE_PHYSICAL_MEETING")
            seen_meetings.add(mid)
            if mid not in selected_meetings:
                excluded_meetings.append({"meeting_id": mid,
                                          "reason": "OUTSIDE_REVIEW_REQUIRED_IMPORT_SCOPE",
                                          "source_ready": False, "pit_certified": False})
                continue
            calendar = meeting.get("calendar_source")
            numbers = meeting.get("race_numbers")
            pdf_numbers = meeting.get("pdf_race_numbers")
            if (meeting.get("program_pdf") != "PDF_TEXT_OK"
                    or meeting.get("scratching_status") != "EXPLICIT_FLAGS_OBSERVED"
                    or not isinstance(numbers, list) or not numbers
                    or not isinstance(pdf_numbers, list)
                    or any(type(n) is not int or n <= 0 for n in numbers + pdf_numbers)
                    or len(set(numbers)) != len(numbers)
                    or sorted(numbers) != sorted(pdf_numbers)
                    or not isinstance(calendar, dict)
                    or (calendar.get("race_numbers") and
                        sorted(calendar["race_numbers"]) != sorted(numbers))):
                raise ValueError("COLLECTOR_REVIEW_MEETING_CONTRACT_UNVERIFIED")
        qa = meeting.get("startlist_pdf_audit") or {}
        if (qa.get("status") != "MATCHED_AS_OF_SNAPSHOT" or qa.get("mismatches")
                or qa.get("race_numbers_match") is not True):
            raise ValueError("COLLECTOR_PDF_STARTLIST_NOT_RECONCILED")
        received = _when(meeting.get("captured_utc"))
        starts_receipt, starts_bytes = source.request(mid, "starts", f"RIKSTOTO:{mid}:1", received)
        pdf_receipt, pdf_bytes = source.request(mid, "pdf", f"RIKSTOTO:{mid}:1", received)
        starts = json.loads(starts_bytes, object_pairs_hook=_unique_json_object).get("result")
        if not isinstance(starts, dict):
            raise TypeError("COLLECTOR_ORIGINAL_STARTS_INVALID")
        if reviewed_scope and (
            starts_receipt.get("status") != "JSON_OK"
            or pdf_receipt.get("status") != "PDF_OK"
            or set(starts) != {str(n) for n in meeting["race_numbers"]}
        ):
            raise ValueError("COLLECTOR_REVIEW_ORIGINALS_UNVERIFIED")
        structure_path = f"{source.prefix}meetings/{mid}/structured_program.json"
        structured_bytes = source.read(structure_path)
        structured = json.loads(structured_bytes)
        parts = structured.get("races") if isinstance(structured, dict) else None
        if not isinstance(parts, list) or not parts:
            raise ValueError("COLLECTOR_PARSED_RACE_FIELD_MISSING")
        if sorted(meeting.get("pdf_race_numbers") or []) != sorted(
            part.get("race", {}).get("race_number") for part in parts
        ):
            raise ValueError("COLLECTOR_RACE_NUMBERS_DISAGREE")
        reconciled_runners = 0
        for part in parts:
            race = part["race"]
            n = race.get("race_number")
            if type(n) is not int or n <= 0 or race.get("meeting_id") != mid:
                raise ValueError("COLLECTOR_RACE_ID_INVALID")
            race_id = f"RIKSTOTO:{mid}:{n}"
            if race_id in seen:
                raise ValueError("COLLECTOR_DUPLICATE_PHYSICAL_RACE")
            seen.add(race_id)
            pdf_field = part.get("entrants")
            original_field = starts.get(str(n))
            if not isinstance(pdf_field, list) or not isinstance(original_field, list):
                raise TypeError("COLLECTOR_RACE_FIELD_UNVERIFIED")
            by_number: dict[str, dict] = {}
            for entrant in original_field:
                number = entrant.get("startNumber") if isinstance(entrant, dict) else None
                if type(number) is not int or number <= 0 or str(number) in by_number:
                    raise ValueError("COLLECTOR_ORIGINAL_FIELD_NUMBER_INVALID")
                if reviewed_scope and type(entrant.get("isScratched")) is not bool:
                    raise ValueError("COLLECTOR_REVIEW_EXPLICIT_SCRATCH_REQUIRED")
                by_number[str(number)] = entrant
            runners: list[dict[str, object]] = []
            for parsed in pdf_field:
                number = parsed.get("program_number") if isinstance(parsed, dict) else None
                if type(number) is not int or number <= 0:
                    raise ValueError("COLLECTOR_PARSED_SELECTION_INVALID")
                official = by_number.get(str(number))
                if official is None or name_key(str(parsed.get("name") or "")) != name_key(
                    str(official.get("horseName") or "")
                ) or bool(parsed.get("scratched")) != bool(official.get("isScratched")):
                    raise ValueError("COLLECTOR_STARTLIST_PDF_IDENTITY_OR_SCRATCH_CONFLICT")
                runners.append({
                    "race_id": race_id, "selection_id": str(number),
                    "horse_name": str(official["horseName"]),
                    "post_position": official.get("postPosition")
                    if type(official.get("postPosition")) is int else number,
                    "driver_or_jockey": official.get("driverName"),
                    "trainer": None, "scratched": int(bool(official.get("isScratched"))),
                })
            if len(runners) != len(by_number) or len({r["selection_id"] for r in runners}) != len(runners):
                raise ValueError("COLLECTOR_FIELD_SIZE_CONFLICT")
            reconciled_runners += len(runners)
            start_at = _time(day, race.get("scheduled_time_local"))
            if selected is not None and race_id not in selected:
                excluded.append({
                    "race_id": race_id, "reason": "OUTSIDE_EXPLICIT_IMPORT_SCOPE",
                    "start_time_utc": start_at.isoformat(),
                    "source_observed_at_utc": received.isoformat(),
                    "source_completed_before_start": received < start_at,
                    "model_ready": False, "pit_certified": False,
                })
                continue
            if received >= start_at:
                raise ValueError("COLLECTOR_SNAPSHOT_AFTER_RACE_START")
            if not isinstance(race.get("distance_m"), int) or race["distance_m"] <= 0:
                raise ValueError("COLLECTOR_RACE_DISTANCE_INVALID")
            card = RaceCard(
                race={
                    "race_id": race_id, "race_date": day,
                    "country": listed["country"], "track": listed["track"],
                    "race_no": n, "start_time_utc": start_at.isoformat(),
                    "discipline": "trot", "distance_m": race["distance_m"],
                    "start_method": race.get("start_method"), "race_class": None,
                    "created_at_utc": received.isoformat(),
                },
                runners=tuple(runners),
            )
            payload: dict[str, object] = {
                "schema": SCHEMA, "race_id": race_id,
                "archive_sha256": receipt["archive_sha256"],
                "manifest_sha256": receipt["manifest_sha256"],
                "release_tag": f"rikstoto-program-{day}-{receipt['run_id']}",
                "starts_original_sha256": _sha(starts_bytes),
                "race_starts_binding": _race_starts_binding(
                    original_field, race_no=n, response_sha256=_sha(starts_bytes)),
                "race_snapshot": {key: card.race[key] for key in (
                    "race_date", "country", "track", "race_no", "start_time_utc",
                    "discipline", "distance_m", "start_method",
                )},
                "program_pdf_original_sha256": _sha(pdf_bytes),
                "structured_program_sha256": _sha(structured_bytes),
                "source_observed_at_utc": received.isoformat(),
                "collector_capture_status": manifest["status"],
                "original_field": [
                    {"selection_id": r["selection_id"], "horse_name": r["horse_name"],
                     "scratched": r["scratched"], "horse_id": None,
                     "horse_identity_status": "UNATTESTED"}
                    for r in sorted(runners, key=lambda x: int(str(x["selection_id"])))
                ],
                "source_ready_snapshot": True, "model_ready": False,
                "bet_ready": False, "pit_certified": False,
                "independent_t4_attested": False,
            }
            prepared.append(SourceRace(card, mid, n, received, str(race["source_url"]), payload))
        if reconciled_runners != qa.get("horses_verified"):
            raise ValueError("COLLECTOR_RECONCILED_FIELD_TOTAL_MISMATCH")
    if selected is not None and not selected.issubset(seen):
        raise ValueError("COLLECTOR_REQUESTED_RACE_NOT_VERIFIED_IN_ARCHIVE")
    if not prepared:
        raise ValueError("COLLECTOR_NO_VERIFIED_NO_SE_RACES")
    if selected is not None:
        receipt["explicit_import_scope"] = sorted(selected)
        receipt["excluded_races"] = excluded
    if reviewed_scope:
        receipt["excluded_meetings"] = excluded_meetings
        receipt["complete_race_coverage_verified"] = False
    return receipt, prepared


def classify_source_revision(db, item, prior):
    """Compare all prior versions; never launder a blocked version through repetition."""
    card = item.card
    race_id = str(card.race["race_id"])
    canonical = db.execute("SELECT * FROM races WHERE race_id=?", (race_id,)).fetchone()
    if canonical is None:
        return "CANONICAL_RACE_MISSING"
    if any(canonical[k] != card.race[k] for k in (
        "race_date", "country", "track", "race_no", "discipline", "distance_m", "start_method",
    )):
        return "RACE_IDENTITY_CONFLICT"
    if canonical["start_time_utc"] != card.race["start_time_utc"]:
        return "START_CLOCK_REVISION"
    rows = db.execute("SELECT * FROM runners WHERE race_id=?", (race_id,)).fetchall()
    old = {str(r["selection_id"]): r for r in rows}
    new = {str(r["selection_id"]): r for r in card.runners}
    if len(old) != len(rows) or len(new) != len(card.runners) or old.keys() != new.keys():
        return "FIELD_IDENTITY_CONFLICT"
    if any(old[n][k] != new[n].get(k) for n in old for k in (
        "horse_name", "post_position", "driver_or_jockey", "trainer",
    )):
        return "FIELD_IDENTITY_CONFLICT"
    if any(old[n]["scratched"] != new[n].get("scratched") for n in old):
        return "SCRATCH_REVISION_REQUIRES_ATTESTATION"
    try:
        if item.received_at >= _when(canonical["start_time_utc"]) - timedelta(minutes=4):
            return "REVISION_AT_OR_AFTER_T4"
        latest = max(_when(r["observed_at_utc"]) for r in prior)
        if item.received_at < latest:
            return "OLDER_SOURCE_OBSERVATION"
        digest = item.payload.get("starts_original_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return "ORIGINAL_STARTS_HASH_UNAVAILABLE"
        current_race_digest = _binding_digest(item.payload, item.race_no)
        for row in prior:
            payload = json.loads(row["payload_json"])
            if payload.get("original_field") != item.payload.get("original_field"):
                return "PRIOR_FIELD_REVISION_UNRESOLVED"
            previous_snapshot = payload.get("race_snapshot")
            if (previous_snapshot is not None
                    and previous_snapshot != item.payload.get("race_snapshot")):
                return "PRIOR_RACE_REVISION_UNRESOLVED"
            previous_race_digest = _binding_digest(payload, item.race_no)
            if current_race_digest is not None and previous_race_digest is not None:
                if current_race_digest != previous_race_digest:
                    return "ORIGINAL_STARTS_REVISION_REQUIRES_REVIEW"
            elif payload.get("starts_original_sha256") != digest:
                # Existing V1 rows do not prove per-race equivalence.
                return "ORIGINAL_STARTS_REVISION_REQUIRES_REVIEW"
            if (item.received_at == _when(row["observed_at_utc"])
                    and payload.get("archive_sha256") != item.payload.get("archive_sha256")):
                return "CONFLICTING_SOURCE_CLOCK"
        if not isinstance(item.payload.get("original_field"), list) or not item.payload["original_field"]:
            return "ORIGINAL_FIELD_UNAVAILABLE"
    except (ValueError, TypeError, KeyError):
        return "PRIOR_SOURCE_PROVENANCE_INVALID"
    return "UNCHANGED_ORIGINAL_REOBSERVATION"


def persist_source(
    store: SQLiteStore, races: list[SourceRace], *,
    legacy_archives=(), legacy_receipt_root: Path | None = None,
) -> dict[str, object]:
    """One transaction: original source provenance and canonical race/runner rows."""
    statuses: list[dict[str, object]] = []
    if bool(legacy_archives) != (legacy_receipt_root is not None):
        raise ValueError("LEGACY_ORIGINALS_AND_RECEIPT_ROOT_REQUIRED")
    with store.connect() as db:
        overlay = (recover_original_bindings(db, legacy_archives, legacy_receipt_root)
                   if legacy_archives else {})
        for item in races:
            card = item.card
            race_id = str(card.race["race_id"])
            text = json.dumps(item.payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            payload_id = _sha(text.encode("utf-8"))
            fields = (
                "payload_id", "provider", "category", "provider_raceday_key",
                "race_number", "product", "observed_at_utc", "source_uri", "payload_json",
            )
            values = (payload_id, "collector", CATEGORY, item.meeting_id, item.race_no,
                      "PROGRAM", item.received_at.isoformat(), item.source_uri, text)
            existing = db.execute(
                "SELECT * FROM provider_payloads WHERE payload_id=?", (payload_id,)
            ).fetchone()
            same_clock = db.execute(
                "SELECT * FROM provider_payloads WHERE provider='collector' AND category=? "
                "AND provider_raceday_key=? AND race_number=? AND product='PROGRAM' "
                "AND observed_at_utc=?", (CATEGORY, item.meeting_id, item.race_no,
                                          item.received_at.isoformat()),
            ).fetchone()
            if existing is None and same_clock is not None:
                # Replaying the exact original archive through the enhanced parser
                # must not rewrite or duplicate its previously stored V1 projection.
                legacy = {k: v for k, v in item.payload.items()
                          if k not in {"race_starts_binding", "race_snapshot"}}
                legacy_text = json.dumps(legacy, sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":"))
                if (same_clock["payload_json"] == legacy_text
                        and same_clock["payload_id"] == _sha(legacy_text.encode("utf-8"))
                        and same_clock["source_uri"] == item.source_uri):
                    existing = same_clock
                    payload_id = same_clock["payload_id"]
                    values = (payload_id, *values[1:-1], legacy_text)
                else:
                    # Preserve the original external archive; UNIQUE forbids this
                    # second representation. Fail the entire import, never mutate time.
                    raise ValueError(f"CONFLICTING_SOURCE_CLOCK:{race_id}:{payload_id}")
            prior = db.execute(
                "SELECT payload_id, observed_at_utc, payload_json FROM provider_payloads "
                "WHERE provider='collector' AND category=? AND provider_raceday_key=? "
                "AND race_number=? AND payload_id<>?",
                (CATEGORY, item.meeting_id, item.race_no, payload_id),
            ).fetchall()
            if existing is not None:
                if tuple(existing[field] for field in fields) != values:
                    raise ValueError("COLLECTOR_ARCHIVE_PAYLOAD_ID_CONFLICT")
            else:
                # Always retain the newly observed immutable original provenance.
                db.execute(
                    f"INSERT INTO provider_payloads ({','.join(fields)}) "
                    f"VALUES ({','.join('?' for _ in fields)})", values,
                )
            compared = [overlay.get(row["payload_id"], row) for row in prior]
            revision = classify_source_revision(db, item, compared) if prior else "INITIAL_SOURCE"
            state = ("SOURCE_READY_SNAPSHOT" if revision in
                     {"INITIAL_SOURCE", "UNCHANGED_ORIGINAL_REOBSERVATION"}
                     else "REVISION_REQUIRES_REVIEW")
            if state == "SOURCE_READY_SNAPSHOT":
                canonical = db.execute("SELECT * FROM races WHERE race_id=?", (race_id,)).fetchone()
                if canonical is None:
                    columns = (
                        "race_id", "race_date", "country", "track", "race_no",
                        "start_time_utc", "discipline", "distance_m",
                        "start_method", "race_class", "created_at_utc",
                    )
                    db.execute(
                        f"INSERT INTO races ({','.join(columns)}) "
                        f"VALUES ({','.join('?' for _ in columns)})",
                        tuple(card.race.get(col) for col in columns),
                    )
                else:
                    for col in ("race_date", "country", "track", "race_no",
                                "start_time_utc", "discipline", "distance_m", "start_method"):
                        if canonical[col] != card.race[col]:
                            raise ValueError("COLLECTOR_EXISTING_CANONICAL_RACE_CONFLICT")
                ref = db.execute(
                    "SELECT race_id FROM provider_race_refs WHERE provider='rikstoto' "
                    "AND provider_raceday_key=? AND race_number=?",
                    (item.meeting_id, item.race_no),
                ).fetchone()
                if ref is None:
                    db.execute(
                        "INSERT INTO provider_race_refs "
                        "(provider,provider_raceday_key,race_number,race_id,discovered_at_utc) "
                        "VALUES ('rikstoto',?,?,?,?)",
                        (item.meeting_id, item.race_no, race_id, item.received_at.isoformat()),
                    )
                elif ref["race_id"] != race_id:
                    raise ValueError("COLLECTOR_EXISTING_PROVIDER_REFERENCE_CONFLICT")
                for runner in card.runners:
                    selected = db.execute(
                        "SELECT * FROM runners WHERE race_id=? AND selection_id=?",
                        (race_id, runner["selection_id"]),
                    ).fetchone()
                    columns = (
                        "race_id", "selection_id", "horse_name", "post_position",
                        "driver_or_jockey", "trainer", "scratched",
                    )
                    if selected is None:
                        db.execute(
                            f"INSERT INTO runners ({','.join(columns)}) "
                            f"VALUES ({','.join('?' for _ in columns)})",
                            tuple(runner.get(col) for col in columns),
                        )
                    elif any(selected[col] != runner.get(col) for col in columns):
                        raise ValueError("COLLECTOR_EXISTING_CANONICAL_RUNNER_CONFLICT")
                runner_count = db.execute(
                    "SELECT COUNT(*) FROM runners WHERE race_id=?", (race_id,)
                ).fetchone()[0]
                if runner_count != len(card.runners):
                    raise ValueError("COLLECTOR_EXISTING_CANONICAL_FIELD_SIZE_CONFLICT")
            readback = db.execute(
                "SELECT * FROM provider_payloads WHERE payload_id=?", (payload_id,)
            ).fetchone()
            if readback is None or tuple(readback[col] for col in fields) != values:
                raise ValueError("COLLECTOR_ARCHIVE_READBACK_MISMATCH")
            statuses.append({
                "race_id": race_id, "status": state, "revision_kind": revision,
                "source_ready": state == "SOURCE_READY_SNAPSHOT",
                "model_ready": False, "bet_ready": False,
                "runners": len(card.runners), "payload_id": payload_id,
                "identity": "PERMANENT_HORSE_ID_UNATTESTED",
                "blockers": (["LIVE_WIN_MISSING", "FUNDAMENTAL_INPUT_UNVERIFIED",
                              "PERMANENT_HORSE_ID_UNATTESTED", "PIT_NOT_QUALIFIED"]
                             if state == "SOURCE_READY_SNAPSHOT"
                             else ["SOURCE_REVISION_REQUIRES_REVIEW"]),
            })
    return {
        "schema": SCHEMA, "provider_status": "COLLECTOR_VERIFIED_ARCHIVE_RESEARCH_ONLY",
        "observed_races": len(statuses),
        "observed_runners": sum(int(s["runners"]) for s in statuses),
        "source_ready": sum(bool(s["source_ready"]) for s in statuses),
        "model_ready": 0, "bet_ready": 0,
        "revisions_needing_review": sum(
            s["status"] == "REVISION_REQUIRES_REVIEW" for s in statuses
        ),
        "records": statuses, "pit_certified": False, "bet_authorized": False,
    }


def import_source(
    store: SQLiteStore, archive: Path, checksum: Path, *, date_oslo: str | None = None,
    race_ids: list[str] | None = None,
    legacy_archives=(), legacy_receipt_root: Path | None = None,
) -> dict[str, object]:
    receipt, races = prepare_source(archive, checksum, date_oslo=date_oslo, race_ids=race_ids)
    result = persist_source(store, races, legacy_archives=legacy_archives,
                            legacy_receipt_root=legacy_receipt_root)
    result["archive_sha256"] = receipt["archive_sha256"]
    result["manifest_sha256"] = receipt["manifest_sha256"]
    result["collector_status"] = receipt["collector_status"]
    if race_ids is not None:
        result["explicit_import_scope"] = receipt["explicit_import_scope"]
        result["excluded_races"] = receipt["excluded_races"]
    if "excluded_meetings" in receipt:
        result["excluded_meetings"] = receipt["excluded_meetings"]
        result["complete_race_coverage_verified"] = False
    return result
