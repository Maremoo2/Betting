"""Pinned original-state full importer replay; no runtime adoption or model admission."""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import tempfile
import zipfile
from pathlib import Path

from p0_settlement_exact_state_replay import need, sha_file

from hbi.cloud_run002_import import import_source
from hbi.storage import SQLiteStore

STATE_SHA = "28474801d914b0860dffb1cc2c5145432d188bc0f1d6866a22ec2bcde949dc10"
DB_SHA = "007992ab303a9687e46d3ba6665f74188dc0dc187db1cae0f1594d8d853733be"
OLD_SHA = "b33cfd2202ff58973d1d8456f302579743098877dcb40030e34b767087142601"
NEW_SHA = "a7474f890bb3d05c1e746838d4805343e3a1495c827a44cade6db1ea76bb2516"


def bridge(path, digest, root):
    need(sha_file(path) == digest, "LEGACY_BRIDGE_HASH_MISMATCH")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        zips = [name for name in names if name.startswith("release-assets/")
                and name.endswith(".zip")]
        need(len(zips) == 1 and names.count(zips[0] + ".sha256") == 1,
             "LEGACY_BRIDGE_MEMBERS_INVALID")
        body = root / Path(zips[0]).name
        checksum = body.with_suffix(".zip.sha256")
        body.write_bytes(archive.read(zips[0]))
        checksum.write_bytes(archive.read(zips[0] + ".sha256"))
    return body, checksum


def fingerprint(db):
    result = {}
    for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
        table = row[0]
        quoted = '"' + table.replace('"', '""') + '"'
        digest = hashlib.sha256()
        count = 0
        for values in db.execute(f"SELECT * FROM {quoted} ORDER BY rowid"):
            digest.update(json.dumps(tuple(values), separators=(",", ":")).encode() + b"\n")
            count += 1
        result[table] = (count, digest.hexdigest())
    return result


def replay(state, old, new, root):
    need(sha_file(state) == STATE_SHA, "LEGACY_STATE_HASH_MISMATCH")
    path = root / "isolated.sqlite"
    with zipfile.ZipFile(state) as archive:
        need(archive.namelist().count("data/hbi.sqlite") == 1, "LEGACY_DB_MEMBER_INVALID")
        with archive.open("data/hbi.sqlite") as src, path.open("xb") as dest:
            shutil.copyfileobj(src, dest)
    need(sha_file(path) == DB_SHA, "LEGACY_DB_HASH_MISMATCH")
    old_root, new_root, receipts = [root / n for n in ("old", "new", "receipts")]
    for folder in (old_root, new_root, receipts):
        folder.mkdir(mode=0o700)
    old_zip, old_sum = bridge(old, OLD_SHA, old_root)
    new_zip, new_sum = bridge(new, NEW_SHA, new_root)
    store = SQLiteStore(path)
    with store.connect() as db:
        payloads = db.execute(
            "SELECT payload_json FROM provider_payloads WHERE provider='collector' "
            "AND category='COLLECTOR_ARCHIVED_PROGRAM_V1' "
            "AND provider_raceday_key LIKE '%2026-12-03'"
        ).fetchall()
        baseline = fingerprint(db)
    values = [json.loads(row[0]) for row in payloads]
    old_ids = sorted(v["race_id"] for v in values if "race_starts_binding" not in v)
    new_ids = sorted(v["race_id"] for v in values if v.get("archive_sha256") ==
                     "fbd1a11ee679130238dcf98f6b150a158dac88f9b949696d0b53d0ca15021535")
    need(len(values) == 84 and len(old_ids) == len(set(old_ids)) == 27 and len(new_ids) == len(set(new_ids)) == 19,
         "LEGACY_PINNED_DENOMINATOR_CHANGED")
    args = {"race_ids": new_ids, "date_oslo": "2026-12-03"}
    first = import_source(store, new_zip, new_sum, **args)
    extra = {"legacy_archives": ((old_zip, old_sum, old_ids),),
             "legacy_receipt_root": receipts}
    second = import_source(store, new_zip, new_sum, **args, **extra)
    third = import_source(store, new_zip, new_sum, **args, **extra)
    need(first["source_ready"] == 9 and second["source_ready"] >= first["source_ready"]
         and second == third and len(list(receipts.glob("*.json"))) == 27,
         "LEGACY_EXACT_REPLAY_COVERAGE_MISMATCH")
    need(any(r["race_id"] == "RIKSTOTO:S2_NR_2026-12-03:8" and not r["source_ready"]
             for r in second["records"]), "LEGACY_SCRATCH_GATE_CHANGED")
    need(second["model_ready"] == second["bet_ready"] == 0
         and not second["pit_certified"] and not second["bet_authorized"],
         "LEGACY_UNAUTHORIZED_PROMOTION")
    with store.connect() as db:
        need(fingerprint(db) == baseline, "LEGACY_DATABASE_ROWS_CHANGED")
    need(sha_file(state) == STATE_SHA, "LEGACY_ORIGINAL_STATE_CHANGED")
    return {"schema": "WP9_LEGACY_FULL_IMPORT_REPLAY_V1",
            "state_artifact": 15748355518, "old_bridge_artifact": 15706516716,
            "new_bridge_artifact": 15743224831, "database_sha256": DB_SHA,
            "before": first["source_ready"], "after": second["source_ready"],
            "observed": 19, "receipts": 27, "unchanged_tables": len(baseline),
            "idempotent": True, "production_written": False, "pit_certified": False,
            "bet_authority": False,
            "records": [{k: r[k] for k in ("race_id", "status", "revision_kind")}
                        for r in second["records"]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("state", "old", "new", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="wp8-legacy-") as temp:
        report = replay(args.state, args.old, args.new, Path(temp))
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "records"}))


if __name__ == "__main__":
    main()
