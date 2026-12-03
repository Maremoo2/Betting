"""Original-bound append-only legacy Collector binding recovery, research only."""
from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path

from .private_win_archive import _put_once


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _recover_prepared(db, items, receipt_root: Path):
    """Internal only: items must come from prepare_source's original verification."""
    if (not receipt_root.is_absolute() or receipt_root.resolve(strict=True) != receipt_root
            or not receipt_root.is_dir() or stat.S_IMODE(receipt_root.stat().st_mode) & 0o077):
        raise ValueError("LEGACY_RECEIPT_PRIVATE_ROOT_REQUIRED")
    overlay = {}
    receipts = {}
    for item in items:
        enhanced = dict(item.payload)
        binding = enhanced.get("race_starts_binding")
        snapshot = enhanced.get("race_snapshot")
        if (not isinstance(binding, dict) or not isinstance(snapshot, dict)
                or binding.get("response_sha256") != enhanced.get("starts_original_sha256")
                or binding.get("pointer") != f"/result/{item.race_no}"):
            raise ValueError("LEGACY_ORIGINAL_BINDING_MISSING")
        legacy = {k: v for k, v in enhanced.items() if k not in
                  {"race_starts_binding", "race_snapshot"}}
        legacy_raw = _canonical(legacy)
        digest = hashlib.sha256(legacy_raw).hexdigest()
        row = db.execute("SELECT * FROM provider_payloads WHERE payload_id=?", (digest,)).fetchone()
        expected = ("collector", "COLLECTOR_ARCHIVED_PROGRAM_V1", item.meeting_id,
                    item.race_no, "PROGRAM", item.received_at.isoformat(), item.source_uri,
                    legacy_raw.decode("utf-8"))
        fields = ("provider", "category", "provider_raceday_key", "race_number", "product",
                  "observed_at_utc", "source_uri", "payload_json")
        if row is None or tuple(row[k] for k in fields) != expected:
            raise ValueError("LEGACY_EXACT_PAYLOAD_READBACK_MISMATCH")
        receipt = {"schema": "COLLECTOR_LEGACY_BINDING_REPLAY_V1",
                   "legacy_payload_id": digest, "race_id": enhanced["race_id"],
                   "archive_sha256": enhanced["archive_sha256"],
                   "manifest_sha256": enhanced["manifest_sha256"],
                   "source_uri": item.source_uri, "source_observed_at_utc": expected[5],
                   "race_starts_binding": binding, "race_snapshot": snapshot,
                   "pit_certified": False, "bet_authority": False,
                   "operational_admission": False}
        raw = _canonical(receipt)
        if digest in receipts and receipts[digest] != raw:
            raise ValueError("LEGACY_BINDING_CONFLICT")
        receipts[digest] = raw
        overlay[digest] = dict(row, payload_json=_canonical(enhanced).decode("utf-8"))
    # Validate all inputs before retaining the deterministic derived receipts.
    # No existing database row is changed. Never use a saved sidecar as authority.
    for digest, raw in receipts.items():
        _put_once(receipt_root / f"{digest}.json", raw)
    return overlay


def recover_original_bindings(db, archives, receipt_root: Path):
    """Re-verify exact stored originals every time; no JSON-only admission path."""
    from .cloud_run002_import import prepare_source

    items = []
    for archive, checksum, race_ids in archives:
        if not race_ids:
            raise ValueError("LEGACY_EXPLICIT_SCOPE_REQUIRED")
        _, prepared = prepare_source(archive, checksum, race_ids=race_ids)
        items.extend(prepared)
    if not items:
        raise ValueError("LEGACY_ORIGINALS_REQUIRED")
    return _recover_prepared(db, items, receipt_root)
