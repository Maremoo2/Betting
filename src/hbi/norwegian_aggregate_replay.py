"""Manual, isolated Norwegian career-aggregate replay; not canonical admission.

Reuse the original Collector gate and frozen research estimators. An in-memory
feature projection is not a provider-history attestation, PIT certificate or
prospective prediction. No persistence, network access, market input or BET.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import fitz

from .collector_handoff import OriginalArchive, sha
from .core_multifactor_research import analyze_multifactor
from .daily_v2 import collector_packet
from .fundamental import MarketFreeFundamentalChampionV1
from .fundamental_view import verified_counts
from .v2_result_codes import native

FIELDS = ("starts", "wins", "seconds", "thirds")
AMOUNT = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)")


def _clock(value):
    dt = datetime.fromisoformat(value)
    if dt.utcoffset() is None:
        raise ValueError("SOURCE_CLOCK_NOT_AWARE")
    return dt.astimezone(UTC)


def _header_pattern(row):
    return re.compile(
        rf"^[ \t]*{row['startNumber']}[ \t]+{re.escape(row['horseName'])}[ \t]*,",
        re.IGNORECASE | re.MULTILINE,
    )


def pdf_career_rows(raw, roster, local_clock):
    """Bounded original Rikstoto extended-PDF layout; no history-row interpretation."""
    with fitz.open(stream=raw, filetype="pdf") as doc:
        candidates = []
        for page in doc:
            text = page.get_text()
            clocks = re.findall(r"\bSTART\s+KL\.?\s*(\d{1,2}:\d{2})\b", text, re.IGNORECASE)
            if clocks != [local_clock]:
                continue
            matches = [list(_header_pattern(r).finditer(text)) for r in roster]
            if all(len(x) == 1 for x in matches):
                candidates.append((page, text, [x[0] for x in matches]))
        if len(candidates) != 1:
            raise ValueError("PDF_AGGREGATE_FIELD_UNVERIFIED")
        page, text, matches = candidates[0]
        if len(re.findall(r"(?m)^Tot:", text)) != len(roster):
            raise ValueError("PDF_AGGREGATE_FIELD_COUNT_MISMATCH")
        if not (594 <= page.rect.width <= 596 and 841 <= page.rect.height <= 843):
            raise ValueError("PDF_AGGREGATE_LAYOUT_UNSUPPORTED")
        sections = sorted(zip(matches, roster, strict=True), key=lambda x: x[0].start())
        if len({m.start() for m, _ in sections}) != len(roster):
            raise ValueError("PDF_AGGREGATE_DUPLICATE_HEADER")
        header = text[:sections[0][0].start()]
        if re.search(r"\bmont[eé](?:l[oø]p)?\b", header, re.IGNORECASE):
            raise ValueError("PDF_MONTE_NOT_HARNESS")
        propositions = re.findall(r"(?m)^(\d{3,4})\s*m\s+(Auto|Volte)start\s*$", header)
        if len(propositions) != 1 or not re.search(r"(?m)^(?:Varmblods|Kaldblods)\.", header):
            raise ValueError("PDF_TROT_PROPOSITION_UNVERIFIED")
        distance, method = propositions[0]
        context = {"distance_m": int(distance), "start_method": "Auto" if method == "Auto" else "Volt",
                   "discipline_evidence": "PDF_TROT_PROPOSITION_NO_MONTE_MARKER"}
        words = page.get_text("words")
        output = {}
        for i, (match, row) in enumerate(sections):
            end = sections[i + 1][0].start() if i + 1 < len(sections) else len(text)
            section = text[match.start():end]
            totals = re.findall(r"(?m)^Tot:\s*(\d+)-(\d+)-(\d+)-(\d+)\s*$", section)
            if len(totals) != 1:
                raise ValueError("PDF_AGGREGATE_TOTAL_MISSING_OR_AMBIGUOUS")
            counts = tuple(map(int, totals[0]))
            if sum(counts[1:]) > counts[0]:
                raise ValueError("PDF_AGGREGATE_IMPOSSIBLE_COUNTS")
            # The supported layout puts career earnings at the far right of the
            # name row, not in the numeric post/record or annual-stat columns.
            anchors = [
                a for a in page.search_for(row["horseName"].upper() + ",")
                if a.x0 < 100 and a.height > 9
            ]
            if len(anchors) != 1:
                raise ValueError("PDF_AGGREGATE_NAME_GEOMETRY_UNVERIFIED")
            anchor = anchors[0]
            amounts = [
                w[4] for w in words if w[2] > 580 and w[0] > 510
                and abs((w[1] + w[3]) / 2 - (anchor.y0 + anchor.y1) / 2) < 4
                and AMOUNT.fullmatch(w[4])
            ]
            if len(amounts) != 1:
                raise ValueError("PDF_AGGREGATE_EARNINGS_UNVERIFIED")
            earnings = int(amounts[0].replace(",", ""))
            if counts[0] == 0 and earnings != 0:
                raise ValueError("PDF_ZERO_STARTS_WITH_EARNINGS")
            output[row["startNumber"]] = {
                **dict(zip(FIELDS, counts, strict=True)), "earnings": earnings,
                "section": section,
            }
        return output, context


def verify_program(raw, packet, aggregates):
    """Require full raw-JSON roster and exact PDF count/earnings concordance."""
    body = json.loads(raw)
    result = body.get("result")
    if body.get("success") is not True or not isinstance(result, list) or len(result) != 1:
        raise ValueError("PROGRAM_AGGREGATE_RESPONSE_INVALID")
    race = result[0]
    if (race.get("raceKey") != f"{packet['key']}#{packet['number']}"
            or race.get("raceNumber") != packet["number"] or race.get("raceForm") != "Harness"):
        raise ValueError("PROGRAM_AGGREGATE_RACE_CONFLICT")
    context = packet["pdf_context"]
    if (race.get("distance") != context["distance_m"]
            or race.get("startMethod") != context["start_method"]
            or race.get("isMonte") is not False):
        raise ValueError("PROGRAM_AGGREGATE_PROPOSITION_CONFLICT")
    rows = race["starts"]
    by_number = {r["startNumber"]: r for r in rows}
    if len(by_number) != len(rows) or set(by_number) != set(aggregates):
        raise ValueError("PROGRAM_AGGREGATE_FIELD_CONFLICT")
    for r in packet["roster"]:
        number = r["startNumber"]
        api, pdf = by_number[number], aggregates[number]
        if (api.get("horseRegistrationNumber") != r["horseRegistrationNumber"]
                or api.get("horseName", "").casefold() != r["horseName"].casefold()):
            raise ValueError("PROGRAM_AGGREGATE_IDENTITY_CONFLICT")
        if "isScratched" in api and (
            type(api["isScratched"]) is not bool or api["isScratched"] != r["isScratched"]
        ):
            raise ValueError("PROGRAM_AGGREGATE_SCRATCH_CONFLICT")
        total = api["horseAnnualStatistics"]["total"]
        counts = verified_counts(total, pdf["section"], "Tot:")
        if counts != {k: pdf[k] for k in FIELDS} or total.get("year") != 0:
            raise ValueError("PROGRAM_AGGREGATE_COUNTS_CONFLICT")
        if (type(total.get("totalEarnings")) is not int
                or type(api.get("totalEarnings")) is not int
                or total["totalEarnings"] != pdf["earnings"]
                or api["totalEarnings"] != 100 * pdf["earnings"]):
            raise ValueError("PROGRAM_AGGREGATE_EARNINGS_UNIT_CONFLICT")


def _project(packet, aggregates, observed, uri):
    """Disposable SQL projection for the existing read-only CORE-004 function."""
    roster = packet["roster"]
    if (len({r["startNumber"] for r in roster}) != len(roster)
            or len({r["horseRegistrationNumber"] for r in roster}) != len(roster)
            or any(type(r["isScratched"]) is not bool for r in roster)):
        raise ValueError("AGGREGATE_ROSTER_CONFLICT")
    if any(not native(r["horseRegistrationNumber"]) for r in roster):
        raise ValueError("NATIVE_REGISTRATION_UNRESOLVED")
    if set(aggregates) != {r["startNumber"] for r in roster}:
        raise ValueError("AGGREGATE_FIELD_INCOMPLETE")
    rows = []
    for r in roster:
        a = aggregates[r["startNumber"]]
        rows.append({
            "selection_id": str(r["startNumber"]),
            "scratched": r["isScratched"],
            "feature_as_of_utc": observed.isoformat(),
            **{"history_total_" + k: a[k] for k in FIELDS},
            "history_total_earnings": a["earnings"],
        })
    run = MarketFreeFundamentalChampionV1().estimate(
        race_id=packet["race_id"], rows=rows, created_at=observed,
    )
    if run.known_history_runners != run.active_runners or not run.probabilities:
        raise ValueError("AGGREGATE_CHAMPION_INCOMPLETE")
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE races(race_id text, start_time_utc text, race_no int);
            CREATE TABLE runners(race_id text, selection_id text, horse_name text,
              post_position int, driver_or_jockey text, trainer text, scratched int);
            CREATE TABLE runner_fundamental_snapshots(race_id text, selection_id text,
              observed_at_utc text, feature_as_of_utc text, full_field_history_complete int,
              source_uri text, scratched int, history_total_starts int, history_total_wins int,
              history_total_seconds int, history_total_thirds int, history_total_earnings real);
        """)
        rid = packet["race_id"]
        db.execute("INSERT INTO races VALUES (?,?,?)", (rid, packet["start_at"], packet["number"]))
        for r, v in zip(roster, rows, strict=True):
            db.execute("INSERT INTO runners VALUES (?,?,?,?,?,?,?)", (
                rid, v["selection_id"], r["horseName"], None,
                r.get("driverName"), None, int(v["scratched"]),
            ))
            # This flag is local to the disposable estimator projection and
            # means complete career-aggregate input, never provider admission.
            db.execute("INSERT INTO runner_fundamental_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                rid, v["selection_id"], observed.isoformat(), observed.isoformat(), 1,
                uri, int(v["scratched"]), *(v["history_total_" + k] for k in FIELDS),
                v["history_total_earnings"],
            ))
        core = analyze_multifactor(db, race_id=rid, as_of=observed.isoformat())
    if core["status"] != "CANDIDATE_READY_UNCALIBRATED":
        raise ValueError("AGGREGATE_CORE_BLOCKED:" + ",".join(core["blocked_reasons"]))
    candidate = {r["selection_id"]: r["p_candidate"] for r in core["runners"]
                 if not r["scratched"]}
    if (set(candidate) != set(run.probabilities)
            or not math.isclose(sum(candidate.values()), 1, abs_tol=1e-12)
            or not math.isclose(sum(run.probabilities.values()), 1, abs_tol=1e-12)
            or any(not math.isclose(r["p_champion"], run.probabilities[r["selection_id"]],
                                    abs_tol=1e-12)
                   for r in core["runners"] if not r["scratched"])):
        raise ValueError("AGGREGATE_ESTIMATOR_PARITY_FAILED")
    return {
        "champion_version": MarketFreeFundamentalChampionV1.VERSION,
        "core_model_id": core["model_id"],
        "active_runners": run.active_runners,
        "champion": run.probabilities,
        "core": candidate,
    }


def replay(root, race_id, *, source_as_of=None):
    """Replay one historical source snapshot, not a newly frozen pre-race run."""
    generated = datetime.now(UTC)
    now = min(generated, _clock(source_as_of)) if source_as_of is not None else generated
    packet = collector_packet(root, race_id, now=now)
    if packet["country"] != "NO":
        raise ValueError("NORWEGIAN_AGGREGATE_ONLY")
    start = _clock(packet["start_at"])
    cutoff = start - timedelta(minutes=4)
    archive = OriginalArchive(Path(root))
    try:
        key, number = packet["key"], packet["number"]
        pr, pdf = archive.request(key, "pdf", race_id, now)
        sr, _ = archive.request(key, "starts", race_id, now)
        if not all(r.get("raw_readback_verified") is True for r in (pr, sr)):
            raise ValueError("ORIGINAL_READBACK_UNVERIFIED")
        local_clock = start.astimezone(ZoneInfo("Europe/Oslo")).strftime("%H:%M")
        aggregates, context = pdf_career_rows(pdf, packet["roster"], local_clock)
        packet["pdf_context"] = context
        # All clocks in the original calendar set were checked by collector_packet.
        calendar_hashes = set(packet["source_hashes"]["calendar"])
        clocks = [_clock(r["at_utc"]) for r in archive.manifest["requests"]
                  if r.get("sha256") in calendar_hashes]
        clocks.extend((_clock(pr["at_utc"]), _clock(sr["at_utc"])))
        url = f"https://www.rikstoto.no/api/game/program/{key}/V/trot/{number}"
        records = [r for r in archive.manifest["requests"] if r.get("url") == url]
        source_quality, detail_sha = "PDF_AGGREGATE_ONLY", None
        if records:
            if len(records) != 1:
                raise ValueError("PROGRAM_AGGREGATE_RECEIPT_AMBIGUOUS")
            record = records[0]
            member = archive.prefix + f"meetings/{key}/race_{number:02d}.raw.json"
            if (record.get("status") != "JSON_OK" or record.get("raw_path") != member
                    or record.get("raw_readback_verified") is not True):
                raise ValueError("PROGRAM_AGGREGATE_RECEIPT_INVALID")
            raw = archive.read(member)
            detail_sha = sha(raw)
            if detail_sha != record.get("sha256"):
                raise ValueError("PROGRAM_AGGREGATE_HASH_CONFLICT")
            verify_program(raw, packet, aggregates)
            clocks.append(_clock(record["at_utc"]))
            source_quality = "SAME_PROVIDER_PDF_JSON_CONCORDANT"
        observed = max(clocks)
        if (observed >= cutoff or observed > now
                or observed - _clock(sr["at_utc"]) > timedelta(minutes=30)):
            raise ValueError("AGGREGATE_SOURCE_CLOCK_OR_ROSTER_STALE")
        return {
            "schema": "NORWEGIAN_CAREER_AGGREGATE_REPLAY_V1",
            "race_id": race_id, "generated_at_utc": generated.isoformat(),
            "replay_as_of_utc": observed.isoformat(), "source_quality": source_quality,
            "scheduled_start_utc": start.isoformat(), "cutoff_utc": cutoff.isoformat(),
            "source_as_of_utc": now.isoformat(), "race_context": context,
            "feature_scope": "CAREER_AGGREGATES_ONLY_NOT_COMPLETE_INDIVIDUAL_HISTORY",
            "roster": [
                {"selection_id": str(r["startNumber"]), "horse_name": r["horseName"],
                 "registration_observed": r["horseRegistrationNumber"], "scratched": r["isScratched"],
                 "career": {k: aggregates[r["startNumber"]][k] for k in (*FIELDS, "earnings")}}
                for r in packet["roster"]
            ],
            "source_hashes": {**packet["source_hashes"], "detail": detail_sha},
            "status": "ISOLATED_REPLAY_NOT_ADMITTED",
            "pit_certified": False, "model_input_approved": False,
            "prospective_prediction": False, "bet_authority": False,
            "independent_registry_attested": False,
            "season_challenger": "BLOCKED_ATG_ID_AND_SOURCE_CONTRACT",
            **_project(packet, aggregates, observed, pr["url"]),
        }
    finally:
        if archive.zipped:
            archive.zipped.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--race-id", required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    result = replay(args.archive, args.race_id)
    with args.out.open("x", encoding="utf-8") as output:
        json.dump(result, output, indent=2, allow_nan=False)


if __name__ == "__main__":
    main()
