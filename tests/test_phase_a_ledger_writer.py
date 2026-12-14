import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from hbi.phase_a_ledger_writer import (
    FORMULA,
    HEADERS,
    MemoryLedger,
    digest,
    plan_test,
    positions_from_collector,
    prepare_isolated_batch,
    write_live,
    write_test,
)


def inputs():
    run = "20261127T075158195620Z"
    race = "2026-11-27|Test|1"
    rid = "RIKSTOTO:TEST_NR_2026-11-27:1"
    roster = {"status": "VERIFIED_AS_OF_SOURCE_CAPTURE", "first_blocker": None, "source_run_id": run,
              "runners": [{"start_number": n, "horse_name": f"Horse {n}", "effective_driver": f"Driver {n}",
                           "is_scratched": n == 2} for n in (1, 2, 3)]}
    for k in ("starts_source", "driver_changes_source"):
        roster[k] = {"status": "SHA_VERIFIED_SOURCE_RECEIPT", "sha256": "a"*64,
                     "url": "https://example.test/"+k, "observed_utc": "2026-11-27T08:00:00.125Z"}
    meta = {"ledger_race_id": race, "race_id": rid, "active_numbers": [1, 3], "scratch_numbers": [2],
            "scheduled_start_iso": "2026-11-27T12:00:00+01:00", "latest_freeze_utc": "2026-11-27T08:30:00.125Z"}
    p = {"collector_run_id": run, "reference_utc": "2026-11-27T08:01:00Z", "selected": {"metadata": meta,
         "source_pack": {"race_id": rid, "source_run_id": run, "official_roster": roster}}}
    scores = dict(zip(("data_25", "shape_20", "mispricing_30", "liquidity_15", "today_fit_10"), (20,15,20,8,7)))
    e = {"packet_sha256": digest(p), "draft": {"runners": [{"selection_id": str(n)} for n in (1,3)],
         "champion_provisional": scores, "race_shape": "synthetic"},
         "sports_first": {"selection_id": "1", "horse_name": "Horse 1"}, "mispricing_candidate": {
         "selection_id": "3", "horse_name": "Horse 3", "hypothesis": "synthetic", "counterargument": "synthetic"}}
    v = {"schema": "CORE_STABILITY_006A_TEST_CANDIDATE_V1", "status": "TEST_CANDIDATE_VALIDATED",
         "execution_mode": "OFFLINE_REPLAY_ONLY", "packet_sha256": digest(p), "draft_sha256": digest(e),
         "physical_race_id": race, "race_id": rid, "source_run_id": run, "active_count": 2, "scores": scores,
         "total_preview": 70, "classification_preview": "A_WATCH", "evaluated_at_test_utc": "2026-11-27T08:15:00Z",
         "latest_freeze_utc": meta["latest_freeze_utc"], **{k:False for k in ("sports_quality_verified", "live_rechecks_verified",
         "phase_a_completed", "production_freeze", "persist_authorized", "bet_authority")}}
    return p,e,v,digest(p),{n:{"post":n,"distance_m":2140} for n in (1,2,3)}


@pytest.mark.parametrize("change", [None, "missing_post", "wrong_offset", "wrong_identity", "tampered"])
def test_collector_positions_require_exact_full_field_evidence(change):
    packet, *_ = inputs()
    source = packet["selected"]["source_pack"]
    meeting = "TEST_NR_2026-11-27"
    source["program"] = {"race": {"meeting_id": meeting, "race_number": 1, "distance_m": 2140}}
    starts = [
        {"startNumber": n, "raceNumber": 1, "raceKey": f"{meeting}#1",
         "horseName": f"Horse {n}", "horseRegistrationNumber": f"ID{n}",
         "extraDistance": 20 if n > 1 else 0}
        for n in (1, 2, 3)
    ]
    detail = [dict(r, postPosition=post) for r, post in zip(starts, (1, 1, 2), strict=True)]
    if change == "missing_post":
        detail[1]["postPosition"] = None
    if change == "wrong_offset":
        detail[1]["extraDistance"] = 0
    if change == "wrong_identity":
        detail[1]["horseRegistrationNumber"] = "different"
    race_bytes = json.dumps({"success": True, "result": [
        {"raceNumber": 1, "distance": 2140, "starts": detail},
    ]}).encode()
    starts_bytes = json.dumps({"success": True, "result": {"1": starts}}).encode()
    source["official_roster"]["starts_source"]["sha256"] = hashlib.sha256(starts_bytes).hexdigest()
    source["source_receipts"] = [{
        "url": f"https://www.rikstoto.no/api/game/program/{meeting}/V/trot/1",
        "status": "JSON_OK", "sha256": hashlib.sha256(race_bytes).hexdigest(),
        "at_utc": "2026-11-27T08:00:30Z",
    }]
    if change == "tampered":
        race_bytes += b" "
    if change:
        with pytest.raises(ValueError):
            positions_from_collector(packet, race_bytes, starts_bytes)
    else:
        assert positions_from_collector(packet, race_bytes, starts_bytes) == {
            1: {"post": 1, "distance_m": 2140},
            2: {"post": 1, "distance_m": 2160},
            3: {"post": 2, "distance_m": 2160},
        }


def test_complete_and_idempotent():
    a=MemoryLedger(); i=inputs()
    assert write_test(a,*i)["status"] == "WRITE_CONFIRMED"
    before=a.read()
    assessment = before["RaceAssessments"][0]
    assert assessment["assessment_status"] == "TEST_ONLY"
    notes = json.loads(assessment["notes"])
    assert notes["sports_first"] == i[1]["sports_first"]
    assert notes["mispricing_candidate"] == i[1]["mispricing_candidate"]
    assert assessment["candidate_horse_no"] == 3
    assert assessment["candidate_horse_name"] == "Horse 3"
    assert len(before["RaceFieldSnapshots"]) == 3
    assert {r["scratch_state"] for r in before["RaceFieldSnapshots"]} == {"ACTIVE","SCRATCHED"}
    assert write_test(a,*i)["status"] == "ALREADY_WRITTEN_VERIFIED"
    assert a.attempts == 1 and a.read() == before
    for sheet, cols in FORMULA.items():
        assert all(not set(r) & {HEADERS[sheet][n] for n in cols} for r in before[sheet])


@pytest.mark.parametrize("fault,status", [("fail","WRITE_FAILED"),("partial","PARTIAL_WRITE"),
    ("timeout","WRITE_CONFIRMED"),("corrupt","READBACK_MISMATCH"),("missing_audit","PARTIAL_WRITE"),
    ("missing_runlog","PARTIAL_WRITE")])
def test_faults(fault,status):
    a=MemoryLedger(fault); i=inputs()
    assert write_test(a,*i)["status"] == status
    assert a.attempts == 1
    if status in ("PARTIAL_WRITE","READBACK_MISMATCH"):
        assert write_test(a,*i)["status"] in ("PARTIAL_WRITE","DUPLICATE_CONFLICT")
        assert a.attempts == 1


@pytest.mark.parametrize("mutation,status", [("field","VALIDATION_FAILED"),("hash","VALIDATION_FAILED"),
    ("stale","SOURCE_STALE"),("freeze","SOURCE_STALE"),("authority","VALIDATION_FAILED"),
    ("schema","VALIDATION_FAILED"),("position","VALIDATION_FAILED")])
def test_invalid(mutation,status):
    a=MemoryLedger(); p,e,v,s,pos=inputs()
    if mutation=="field":
        e["draft"]["runners"].pop(); v["draft_sha256"]=digest(e)
    elif mutation=="hash": s="bad"
    elif mutation=="stale": v["evaluated_at_test_utc"]="2026-11-27T08:30:00.125Z"
    elif mutation=="freeze": v["evaluated_at_test_utc"]="2026-11-27T11:00:00Z"
    elif mutation=="authority": v["persist_authorized"]=True
    elif mutation=="schema": a.headers["RaceAssessments"].pop()
    elif mutation=="position": pos.pop(1)
    assert write_test(a,p,e,v,s,pos)["status"]==status
    assert a.attempts==0


def test_changed_content_conflict():
    a=MemoryLedger(); p,e,v,s,pos=inputs(); write_test(a,p,e,v,s,pos)
    before=a.read(); e["draft"]["race_shape"]="changed"; v["draft_sha256"]=digest(e)
    assert write_test(a,p,e,v,s,pos)["status"]=="DUPLICATE_CONFLICT"
    assert a.read()==before and a.attempts==1


def test_isolated_sheets_batch_respects_empty_cells_and_formulas():
    plan = plan_test(*inputs())
    ids = {sheet: i for i, sheet in enumerate(HEADERS)}
    grids = {sheet: [headers, *([[""] * len(headers) for _ in range(4)])]
             for sheet, headers in HEADERS.items()}
    for sheet, columns in FORMULA.items():
        for col in columns:
            grids[sheet][1][col] = "=ARRAYFORMULA()"
    requests, expected = prepare_isolated_batch(plan, ids, grids)
    assert expected["RaceAssessments"][0]["assessment_status"] == "FULLY_ASSESSED"
    assert plan["RaceAssessments"][0]["assessment_status"] == "TEST_ONLY"
    notes = json.loads(expected["RaceAssessments"][0]["notes"])
    assert notes["sports_first"] == {"selection_id": "1", "horse_name": "Horse 1"}
    assert notes["mispricing_candidate"]["selection_id"] == "3"
    assert notes["mispricing_candidate"]["horse_name"] == "Horse 3"
    notes_col = HEADERS["RaceAssessments"].index("notes")
    notes_cell = next(r["updateCells"]["rows"][0]["values"][0]["userEnteredValue"]["stringValue"]
                      for r in requests if r["updateCells"]["start"] == {
                          "sheetId": ids["RaceAssessments"], "rowIndex": 1, "columnIndex": notes_col})
    assert json.loads(notes_cell) == notes
    assert len(requests) == sum(len(row) for rows in expected.values() for row in rows)
    for request in requests:
        start = request["updateCells"]["start"]
        sheet = next(name for name, i in ids.items() if i == start["sheetId"])
        assert start["columnIndex"] not in FORMULA.get(sheet, ())
    grids["RunLog"][1][0] = "existing"
    with pytest.raises(ValueError, match="TARGET_NOT_EMPTY"):
        prepare_isolated_batch(plan, ids, grids)


@pytest.mark.parametrize("choice", [
    {"selection_id": "2", "horse_name": "Horse 2"},
    {"selection_id": "1", "horse_name": "Horse 3"},
])
def test_invalid_sports_first_stops_before_write(choice):
    packet, envelope, validated, expected_sha, positions = inputs()
    envelope["sports_first"] = choice
    validated["draft_sha256"] = digest(envelope)
    adapter = MemoryLedger()
    outcome = write_test(adapter, packet, envelope, validated, expected_sha, positions)
    assert outcome["status"] == "VALIDATION_FAILED"
    assert outcome["reason"] == "SPORTS_FIRST"
    assert adapter.attempts == 0


def test_no_production():
    packet, envelope, *_ = inputs()
    assert write_live(object(), packet, envelope)["reason"] == "LOCAL_ADAPTER_REQUIRED"
    assert write_live(MemoryLedger(), packet, envelope)["reason"] == "LIVE_RECHECK_READER_REQUIRED"
    assert write_test(object(),*inputs())["status"]=="VALIDATION_FAILED"
    assert plan_test(*inputs())["RaceAssessments"][0]["freeze_ref"].startswith("TEST_ONLY_")


def test_live_cutoff_stops_before_recheck(monkeypatch):
    from hbi import phase_a_contract

    adapter = MemoryLedger()
    packet, envelope, *_ = inputs()
    packet["replay_only"] = False
    now = datetime.now(UTC)
    monkeypatch.setattr(phase_a_contract, "adapt_ready_packet",
                        lambda *a, **kw: {"deadline": now + timedelta(minutes=10),
                                          "start": now + timedelta(minutes=3)})

    def unexpected_read(_):
        pytest.fail("recheck called after cutoff")

    assert write_live(adapter, packet, envelope, read_rechecks=unexpected_read)["reason"] == "LIVE_CUTOFF"
    assert adapter.attempts == 0


def test_expired_rechecks_prevent_batch():
    adapter = MemoryLedger()
    status = write_test(adapter, *inputs(), write_deadline=datetime.now(UTC))
    assert status["reason"] == "LIVE_CUTOFF_OR_RECHECK_EXPIRED"
    assert adapter.attempts == 0


def test_live_reader_auth_failure_prevents_batch(monkeypatch):
    from hbi import phase_a_contract, phase_a_ledger_writer

    adapter = MemoryLedger()
    packet, envelope, _, _, positions = inputs()
    packet["replay_only"] = False
    expected_sha = digest(packet)
    now = datetime.now(UTC)
    monkeypatch.setattr(phase_a_contract, "adapt_ready_packet",
                        lambda *a, **kw: {"deadline": now + timedelta(minutes=10),
                                          "start": now + timedelta(minutes=15)})
    monkeypatch.setattr(phase_a_ledger_writer, "positions_from_collector",
                        lambda *a: positions)

    monkeypatch.setattr(phase_a_contract, "validate_envelope", lambda *_: None)

    def rejected_read(packet_sha):
        assert packet_sha == expected_sha
        raise PermissionError("READ_AUTH_REJECTED")

    status = write_live(adapter, packet, envelope, expected_sha=expected_sha,
                        read_rechecks=rejected_read)
    assert status["reason"] == "READ_AUTH_REJECTED"
    assert adapter.attempts == 0


def test_live_clock_validation_and_isolated_readback(monkeypatch):
    from test_phase_a_contract import envelope_fixture, packet_fixture
    from test_phase_a_finalizer import NOW, evidence

    from hbi import phase_a_ledger_writer

    class BeforeStartClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    packet = packet_fixture()
    packet["replay_only"] = False
    adapter = MemoryLedger()
    monkeypatch.setattr(phase_a_ledger_writer, "datetime", BeforeStartClock)
    monkeypatch.setattr(phase_a_ledger_writer, "positions_from_collector",
                        lambda *a: {n: {"post": n, "distance_m": 2140} for n in (1, 2, 3)})

    envelope = envelope_fixture(packet)
    options = {"expected_sha": digest(packet), "read_rechecks": lambda _: evidence(packet)}
    status = write_live(adapter, packet, envelope, **options)
    assert status["status"] == "WRITE_CONFIRMED"
    assert status["live_write_authority"] is False
    assert all(adapter.read()[sheet] for sheet in HEADERS)
    assert write_live(adapter, packet, envelope, **options)["status"] == "ALREADY_WRITTEN_VERIFIED"
    assert adapter.attempts == 1


def test_extra_field_member_conflicts():
    a=MemoryLedger(); i=inputs(); write_test(a,*i)
    extra=dict(a.rows["RaceFieldSnapshots"][0], horse_no=99)
    a.rows["RaceFieldSnapshots"].append(extra)
    assert write_test(a,*i)["status"]=="DUPLICATE_CONFLICT"
    assert a.attempts==1


@pytest.mark.parametrize("fault,attempts", [("read_fail",0),("read_after_fail",1)])
def test_read_failure(fault,attempts):
    a=MemoryLedger(fault); i=inputs()
    assert write_test(a,*i)["status"]=="READBACK_MISMATCH"
    assert a.attempts==attempts
    if attempts:
        a.fault=None
        assert write_test(a,*i)["status"]=="ALREADY_WRITTEN_VERIFIED"
        assert a.attempts==1

class FakeIsolatedSpreadsheet:
    """No API calls: exercises the same transport methods with synthetic grids."""

    id = "synthetic-test-workbook"

    def __init__(self, monkeypatch, *, fault=None):
        from hbi import phase_a_ledger_writer as writer

        monkeypatch.setattr(writer, "ISOLATED_ID_SHA256",
                            hashlib.sha256(self.id.encode()).hexdigest())
        monkeypatch.setattr(writer, "ISOLATED_LAYOUT",
                            {s: (i, 6) for i, s in enumerate(HEADERS)})
        self.layout = writer.ISOLATED_LAYOUT
        self.raw = {s: [list(h), *([[""] * len(h) for _ in range(5)])]
                    for s, h in HEADERS.items()}
        for s, cols in FORMULA.items():
            for col in cols:
                self.raw[s][1][col] = "=ARRAYFORMULA()"
        self.calls = 0
        self.fault = fault

    def fetch_sheet_metadata(self, **_):
        return {"spreadsheetId": self.id, "sheets": [
            {"properties": {"title": s, "sheetId": sid,
                            "gridProperties": {"rowCount": count,
                                               "columnCount": len(HEADERS[s])}}}
            for s, (sid, count) in self.layout.items()
        ]}

    def values_get(self, range_name, *, params):
        from copy import deepcopy

        sheet = range_name.split("!")[0].strip("'")
        grid = deepcopy(self.raw[sheet])
        if params["valueRenderOption"] == "UNFORMATTED_VALUE":
            for i, cells in enumerate(grid[1:], 1):
                if not cells[0]:
                    for col in FORMULA.get(sheet, ()):
                        cells[col] = ""
                    continue
                if sheet == "RaceAssessments":
                    values = {14: sum(cells[9:14]), 15: "YES", 16: "YES",
                              17: "YES", 29: "YES", 30: "YES", 32: "YES"}
                elif sheet == "RaceFieldSnapshots":
                    values = {16: "|".join(str(v) for v in cells[:3]),
                              17: "YES", 18: "YES", 20: "YES"}
                else:
                    values = {}
                for col, value in values.items():
                    grid[i][col] = "NO" if self.fault == "formula" else value
        return {"values": grid}

    def batch_update(self, body):
        self.calls += 1
        for request in body["requests"]:
            update = request["updateCells"]
            start = update["start"]
            sheet = next(s for s, v in self.layout.items() if v[0] == start["sheetId"])
            col = start["columnIndex"]
            assert col not in FORMULA.get(sheet, ())
            value = update["rows"][0]["values"][0]["userEnteredValue"]
            self.raw[sheet][start["rowIndex"]][col] = next(iter(value.values()))
        if self.fault == "timeout":
            raise TimeoutError


def _isolated_args(monkeypatch, *, expired=False):
    from hbi import phase_a_ledger_writer as writer

    p, e, validated, sha, positions = inputs()
    deadline = datetime.now(UTC) + timedelta(seconds=-1 if expired else 60)
    monkeypatch.setattr(writer, "prepare_live",
                        lambda *a, **kw: (validated, positions, deadline))
    return p, e, {"expected_sha": sha, "read_rechecks": lambda _: None,
                  "race_bytes": b"TEST_ONLY", "starts_bytes": b"TEST_ONLY"}


@pytest.mark.parametrize("fault", [None, "timeout", "formula"])
def test_isolated_authenticated_transport_mock(monkeypatch, fault):
    from hbi.phase_a_ledger_writer import write_isolated_sheets

    sheet = FakeIsolatedSpreadsheet(monkeypatch, fault=fault)
    p, e, kwargs = _isolated_args(monkeypatch)
    answer = write_isolated_sheets(sheet, p, e, **kwargs)
    assert answer["status"] == ("READBACK_MISMATCH" if fault == "formula"
                                else "WRITE_CONFIRMED")
    assert answer["production_written"] is False
    if fault == "timeout":
        assert answer["reason"] == "ACK_UNKNOWN_READBACK_CONFIRMED"
    notes = json.loads(sheet.raw["RaceAssessments"][1][26])
    assert notes["sports_first"] == e["sports_first"]
    assert notes["mispricing_candidate"] == e["mispricing_candidate"]
    second = write_isolated_sheets(sheet, p, e, **kwargs)
    assert second["status"] == ("VALIDATION_FAILED" if fault == "formula"
                                else "ALREADY_WRITTEN_VERIFIED")
    assert sheet.calls == 1


@pytest.mark.parametrize("fault", ["destination", "occupied", "expired", "anchor"])
def test_isolated_authenticated_transport_refuses_unsafe_batch(monkeypatch, fault):
    from hbi.phase_a_ledger_writer import write_isolated_sheets

    sheet = FakeIsolatedSpreadsheet(monkeypatch)
    p, e, kwargs = _isolated_args(monkeypatch, expired=fault == "expired")
    if fault == "destination":
        sheet.id = "not-authorized"
    elif fault == "occupied":
        sheet.raw["RunLog"][1][0] = "existing"
    elif fault == "anchor":
        sheet.raw["RaceAssessments"][1][14] = ""
    answer = write_isolated_sheets(sheet, p, e, **kwargs)
    assert answer["status"] == "VALIDATION_FAILED"
    assert sheet.calls == 0

@pytest.mark.parametrize("stage", ["preflight", "write", "readback"])
def test_isolated_transport_error_is_redacted_and_never_retried(monkeypatch, stage):
    from hbi.phase_a_ledger_writer import write_isolated_sheets

    sheet = FakeIsolatedSpreadsheet(monkeypatch)
    p, e, kwargs = _isolated_args(monkeypatch)
    original_read = sheet.values_get
    original_write = sheet.batch_update

    def failing_read(*args, **options):
        if stage == "preflight" or (stage == "readback" and sheet.calls):
            raise PermissionError("private-provider-error")
        return original_read(*args, **options)

    def failing_write(body):
        if stage == "write":
            sheet.calls += 1
            raise TimeoutError("private-provider-error")
        return original_write(body)

    monkeypatch.setattr(sheet, "values_get", failing_read)
    monkeypatch.setattr(sheet, "batch_update", failing_write)
    answer = write_isolated_sheets(sheet, p, e, **kwargs)
    if stage == "preflight":
        assert answer["status"] == "VALIDATION_FAILED"
        assert answer["reason"] == "ISOLATED_PREFLIGHT_TRANSPORT_FAILED"
        assert sheet.calls == 0
    else:
        assert answer["status"] == "READBACK_MISMATCH"
        assert answer["reason"] == "WRITE_STATUS_OR_FORMULA_UNVERIFIED"
        assert sheet.calls == 1
    assert "private-provider-error" not in json.dumps(answer)

def test_unscored_draft_does_not_start_fresh_rechecks(monkeypatch):
    from test_phase_a_contract import envelope_fixture, packet_fixture
    from test_phase_a_finalizer import NOW

    from hbi import phase_a_ledger_writer

    class BeforeStartClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    packet = packet_fixture()
    packet["replay_only"] = False
    envelope = envelope_fixture(packet)
    del envelope["draft"]["champion_provisional"]
    del envelope["draft"]["champion_evidence"]
    monkeypatch.setattr(phase_a_ledger_writer, "datetime", BeforeStartClock)
    ledger = MemoryLedger()

    def forbidden(_):
        pytest.fail("Unscored DRAFT started fresh source rechecks")

    report = write_live(ledger, packet, envelope, expected_sha=digest(packet), read_rechecks=forbidden)
    assert report["reason"] == "006A_MISSING_SCORE_EVIDENCE"
    assert ledger.attempts == 0

def test_isolated_new_evaluation_reuses_original_batch(monkeypatch):
    from hbi import phase_a_ledger_writer as writer

    sheet = FakeIsolatedSpreadsheet(monkeypatch)
    packet, envelope, validated, sha, positions = inputs()
    deadline = datetime.now(UTC) + timedelta(seconds=30)
    options = {"expected_sha": sha, "read_rechecks": lambda _: None, "race_bytes": b"", "starts_bytes": b""}
    live = dict(validated)
    monkeypatch.setattr(writer, "prepare_live", lambda *_, **__: (live, positions, deadline))
    original = writer.plan_test(packet, envelope, live, sha, positions)
    assert writer.write_isolated_sheets(sheet, packet, envelope, **options)["status"] == "WRITE_CONFIRMED"
    live["evaluated_at_test_utc"] = (
        writer.stamp(live["evaluated_at_test_utc"]) + timedelta(seconds=1)
    ).isoformat()
    later = writer.plan_test(packet, envelope, live, sha, positions)
    assert {s: [writer.key(s, r) for r in rs] for s, rs in original.items()} == {
        s: [writer.key(s, r) for r in rs] for s, rs in later.items()
    }
    assert writer.write_isolated_sheets(sheet, packet, envelope, **options)["status"] == "ALREADY_WRITTEN_VERIFIED"
    changed = json.loads(json.dumps(envelope))
    changed["draft"]["uncertainty"] = "Additional uncertainty."
    live["draft_sha256"] = writer.digest(changed)
    assert writer.write_isolated_sheets(sheet, packet, changed, **options)["reason"] == "TARGET_NOT_EMPTY"
    live["draft_sha256"] = writer.digest(envelope)
    sheet.raw["RunLog"][1][13] = "unexpected"
    assert writer.write_isolated_sheets(sheet, packet, envelope, **options)["status"] == "VALIDATION_FAILED"
    assert sheet.calls == 1


@pytest.mark.parametrize("fault", [None, "approval", "race", "packet", "draft", "cap"])
def test_manual_positive_entry_binds_exact_approval_and_cap(monkeypatch, fault):
    from hbi import phase_a_ledger_writer as writer

    sheet = FakeIsolatedSpreadsheet(monkeypatch)
    packet, envelope, kwargs = _isolated_args(monkeypatch)
    kwargs.update(approval="ONE_ATOMIC_PHASE_A_TEST_ONLY",
                  race_id=packet["selected"]["metadata"]["ledger_race_id"],
                  expected_envelope_sha=writer.digest(envelope))
    if fault in {"approval", "race", "packet", "draft"}:
        field = {"approval": "approval", "race": "race_id",
                 "packet": "expected_sha", "draft": "expected_envelope_sha"}[fault]
        kwargs[field] = "different"
    if fault == "cap":
        plan_test = writer.plan_test

        def oversized(*args, **opts):
            plan = plan_test(*args, **opts)
            plan["RaceFieldSnapshots"] = plan["RaceFieldSnapshots"][:1] * 10
            return plan

        monkeypatch.setattr(writer, "plan_test", oversized)
    actual = writer.submit_approved_isolated_test(sheet, packet, envelope, **kwargs)
    assert actual["status"] == ("WRITE_CONFIRMED" if fault is None else "VALIDATION_FAILED")
    if fault == "cap":
        assert actual["reason"] == "ISOLATED_ROW_CAP_EXCEEDED"
    assert sheet.calls == int(fault is None)
