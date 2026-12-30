"""Synthetic software-contract cases only; no real race or betting authority."""
import hashlib
import json
import math
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from hbi import res003
from hbi.probability import normalize_market_odds
from hbi.providers.rikstoto import OriginalBytesFetchResult, RikstotoClient
from hbi.storage import SQLiteStore


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2027, 1, 2, 11, 0, 0, tzinfo=UTC)


class RuleTests(unittest.TestCase):
    def test_trigger_and_whole_vector(self):
        k = {"1": .50, "2": .30, "3": .20}
        odds = {"1": 4, "2": 5, "3": 2}
        result = res003.rank_gate(k, odds)
        self.assertEqual(result["favorite_midrank"], 3)
        self.assertTrue(result["trigger"])
        self.assertEqual(result["H"], normalize_market_odds(odds))
        self.assertEqual(result["K"], k)

    def test_no_trigger_rank_two(self):
        k = {"1": .50, "2": .30, "3": .20}
        result = res003.rank_gate(k, {"1": 4, "2": 2, "3": 5})
        self.assertEqual(result["favorite_midrank"], 2)
        self.assertFalse(result["trigger"])
        self.assertEqual(result["H"], k)

    def test_market_tie_keeps_exact_k(self):
        k = {"1": .51, "2": .30, "3": .19}
        result = res003.rank_gate(k, {"1": 5, "2": 2, "3": 2})
        self.assertIsNone(result["favorite_midrank"])
        self.assertFalse(result["trigger"])
        self.assertEqual(result["H"], k)

    def test_midrank_exact_ties(self):
        k = {"1": .50, "2": .25, "3": .25}
        result = res003.rank_gate(k, {"1": 4, "2": 2, "3": 5})
        self.assertEqual(result["favorite_midrank"], 2.5)
        self.assertTrue(result["trigger"])
        same = res003.rank_gate({"1": .4, "2": .4, "3": .2}, {"1": 4, "2": 2, "3": 5})
        self.assertEqual(same["favorite_midrank"], 1.5)
        self.assertFalse(same["trigger"])

    def test_invalid_model(self):
        for k in ({}, {"1": 1}, {"1": .5, "2": .4}, {"1": math.nan, "2": .5},
                  {"1": 0, "2": 1}, {"1": True, "2": .5}):
            with self.subTest(k=k), self.assertRaisesRegex(ValueError, "DATA_BLOCKED"):
                res003.rank_gate(k, {"1": 2, "2": 3})

    def test_invalid_market_no_fallback(self):
        k = {"1": .5, "2": .5}
        for odds in ({}, {"1": 2}, {"1": 2, "3": 3}, {"1": 1, "2": 4},
                     {"1": math.inf, "2": 3}, {"1": True, "2": 3}):
            with self.subTest(odds=odds), self.assertRaisesRegex(ValueError, "MARKET_BLOCKED"):
                res003.rank_gate(k, odds)


class FreezeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.archive = self.root / "private"
        self.archive.mkdir(mode=0o700)
        self.folder = self.root / "bet-mvp-shadow" / "race-001"
        self.folder.mkdir(parents=True)
        self.db = self.root / "test.sqlite"
        self.parent = self.folder / "shadow.json"
        self.link = self.folder / "collector-research-report.json"
        with sqlite3.connect(self.db) as conn:
            conn.execute("""CREATE TABLE provider_payloads (
                payload_id TEXT PRIMARY KEY, provider TEXT, category TEXT,
                provider_raceday_key TEXT, race_number INTEGER, product TEXT,
                observed_at_utc TEXT, source_uri TEXT, payload_json TEXT)""")
        self.now = FixedClock.now()
        self.cutoff = self.now + timedelta(minutes=5)
        observed = self.now - timedelta(minutes=2)
        asof = self.now - timedelta(minutes=1)
        rid = "RIKSTOTO:FO_NR_2027-01-02:1"
        uri = f"{RikstotoClient.API}/game/FO_NR_2027-01-02/betdistribution/winodds/1"
        self.odds = {"1": 4, "2": 5, "3": 2}
        core = {"1": .50, "2": .30, "3": .20}
        market = normalize_market_odds(self.odds)
        rows = [{"selection_id": sid, "start_number": int(sid), "scratched": False,
                 "champion_p_win": core[sid], "core004_p_win": core[sid],
                 "normalized_market_p": market[sid], "win_odds": odds,
                 "win_odds_observed_at_utc": observed.isoformat(), "win_odds_provider": "rikstoto",
                 "win_odds_source_uri": uri} for sid, odds in self.odds.items()]
        payload = {"success": True, "result": [
            {"startNumber": int(sid), "odds": odds, "lastUpdated": observed.isoformat()}
            for sid, odds in self.odds.items()]}
        body = json.dumps(payload).encode()
        self.fetch = OriginalBytesFetchResult(
            url=uri, payload=payload, success=True, status_code=200, latency_ms=5,
            response_body_sha256=hashlib.sha256(body).hexdigest(),
            response_completed_at=observed, raw_body=body,
        )
        self.model = {
            "schema": "BET_MVP_001_FROZEN_SHADOW_V1",
            "race": {"race_id": rid, "race_no": 1, "country": "NO", "discipline": "trot",
                     "start_time_utc": (self.cutoff + timedelta(minutes=4)).isoformat()},
            "run_kind": "PROSPECTIVE_ATTEMPT", "bet_authority": False,
            "model_status": "MODEL_READY", "market_status": "MARKET_READY",
            "analysis_status": "RESEARCH_READY", "source_blocks": [],
            "source_archive_is_immutable_read_only": True, "source_audit": {},
            "model_versions": {"core004": res003.CORE_ID},
            "source_database_sha256": "a" * 64, "git_sha_of_current_workspace": "b" * 40,
            "as_of_utc": asof.isoformat(), "analysis_started_at_utc": asof.isoformat(),
            "model_calculated_at_utc": (asof + timedelta(seconds=1)).isoformat(),
            "report_created_at_utc": (asof + timedelta(seconds=2)).isoformat(),
            "field_size": 3, "active_runners": 3, "runners": rows,
        }
        self.link_data = {
            "schema": "COLLECTOR_RESEARCH_ONLY_MODEL_REPORT_V1", "race_id": rid,
            "research_model_eligible": True, "bet_authority": False, "pit_certified": False,
            "model_input_approved": False, "independent_identity_attested": False,
            "sqlite_import_receipt": {"source_database_sha256": "a" * 64},
            "collector_original_sources": {
                "collector_starts_sha256": "c" * 64, "collector_program_pdf_sha256": "d" * 64,
                "collector_manifest_sha256": "e" * 64,
                "collector_starts_observed_at_utc": observed.isoformat(),
                "collector_pdf_observed_at_utc": observed.isoformat(),
            },
            "research_identity_evidence": [
                {"start_number": int(sid), "rikstoto": {"raw_sha256": "c" * 64}}
                for sid in self.odds],
            "original_field": [
                {"start_number": int(sid), "scratched": False, "registration_number": "TEST" + sid}
                for sid in self.odds],
            "model": {"model_versions": self.model["model_versions"]},
        }
        self.write_parent()
        res003.retain_win_receipt(SQLiteStore(self.db), self.archive, "SYNTHETIC_TEST",
                                  race_id=rid, fetch=self.fetch, observed_at=observed)

    def write_parent(self):
        self.parent.write_text(json.dumps(self.model))
        self.link_data["model"]["original_shadow_json_sha256"] = hashlib.sha256(
            self.parent.read_bytes()).hexdigest()
        self.link.write_text(json.dumps(self.link_data))

    def attempt(self, root=True, cutoff=None):
        with patch.object(res003, "datetime", FixedClock):
            return res003.attempt(parent=self.parent, link_path=self.link, db=self.db,
                                  win_root=self.archive if root else None,
                                  cutoff=cutoff or self.cutoff)

    def test_frozen_original_and_readback_no_overwrite(self):
        previous = self.parent.read_bytes()
        result = self.attempt()
        self.assertEqual(result["status"], "FROZEN_RESEARCH_ONLY", result)
        original = self.folder / "res003-shadow.json"
        data = json.loads(original.read_bytes())
        self.assertTrue(data["trigger"])
        self.assertEqual(data["H"], normalize_market_odds(self.odds))
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(), result["original_sha256"])
        self.assertEqual(previous, self.parent.read_bytes())
        self.assertEqual(self.attempt()["status"], "DATA_BLOCKED")
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(), result["original_sha256"])

    def test_score_existing_reads_only_stored_original(self):
        result = self.attempt()
        self.assertEqual(result["status"], "FROZEN_RESEARCH_ONLY")
        rid = self.model["race"]["race_id"]
        parent_sha = hashlib.sha256(self.parent.read_bytes()).hexdigest()
        index = {"schema": "BET_MVP_002_FIXED_COHORT_INDEX_V1", "bet_authority": False,
                 "original_cohort": [rid], "processed": [
                     {"race_id": rid, "directory": "bet-mvp-shadow/race-001",
                      "report_sha256": parent_sha}]}
        (self.folder.parent / "cohort-index.json").write_text(json.dumps(index))
        base = self.root / "scorecard.json"
        base.write_text(json.dumps({
            "schema": "DEV009_PROSPECTIVE_OUTCOME_SCORECARD_V1", "bet_authority": False,
            "records": [{"race_id": rid, "source_model_original_sha256": parent_sha,
                         "status": "EVALUABLE_RESEARCH_ONLY", "score": {"core004_log_loss": 1.6},
                         "winner_selection_id": "3"}],
        }))
        before = (self.folder / "res003-shadow.json").read_bytes()
        report = res003.score_existing(self.folder.parent, base, self.root / "readback.json")
        row = report["records"][0]
        self.assertEqual(row["status"], "EVALUABLE_RESEARCH_DIAGNOSTIC_ONLY", row)
        self.assertLess(row["paired_delta_log_loss"], 0)
        self.assertEqual(report["qualified_prospective_races"], 0)
        self.assertEqual((self.folder / "res003-shadow.json").read_bytes(), before)
        (self.folder / "res003-freeze-receipt.json").unlink()
        report = res003.score_existing(self.folder.parent, base, self.root / "missing.json")
        self.assertIsNone(report["records"][0]["score"])

    def test_wrong_input_hash(self):
        self.link_data["collector_original_sources"]["collector_starts_sha256"] = "f" * 64
        self.write_parent()
        self.assertEqual(self.attempt()["status"], "DATA_BLOCKED")

    def test_missing_private_original(self):
        self.assertEqual(self.attempt(root=False)["status"], "MARKET_BLOCKED")
        self.assertFalse((self.folder / "res003-shadow.json").exists())

    def test_tampered_raw(self):
        next(self.archive.glob("*.body")).write_bytes(b"tampered")
        self.assertNotEqual(self.attempt()["status"], "FROZEN_RESEARCH_ONLY")
        self.assertFalse((self.folder / "res003-shadow.json").exists())

    def test_after_cutoff_and_pre_spec_parent(self):
        self.assertEqual(self.attempt(cutoff=self.now)["status"], "DATA_BLOCKED")
        self.model["analysis_started_at_utc"] = res003.SPEC_TIME.isoformat()
        self.write_parent()
        self.assertEqual(self.attempt()["status"], "DATA_BLOCKED")

    def test_parent_roster_mismatch(self):
        self.model["runners"][0]["scratched"] = True
        self.write_parent()
        self.assertEqual(self.attempt()["status"], "DATA_BLOCKED")

    def test_market_changed_after_original(self):
        self.model["runners"][0]["win_odds"] = 8
        self.write_parent()
        self.assertEqual(self.attempt()["status"], "MARKET_BLOCKED")


if __name__ == "__main__":
    unittest.main()
