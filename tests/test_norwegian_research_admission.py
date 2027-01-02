"""Focused research-admission tests. Fixtures are synthetic, never source evidence."""
import copy
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from hbi.norwegian_aggregate_replay import replay
from hbi.norwegian_research_admission import ATG_ONLY, admission

RACE = "RIKSTOTO:JA_NR_2027-01-01:1"
AT = "2027-01-01T17:10:35.957972+00:00"
STAMP = "2027-01-01T16:50:33+00:00"
START = "2027-01-01T17:40:00+00:00"
CUTOFF = "2027-01-01T17:36:00+00:00"
SHA = "9e40c44da7c239d37b2e5c29bb6b9dda66166266"


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "src").mkdir()
        manifest = b'{"requests":[]}'
        (self.root / "src/manifest.json").write_bytes(manifest)
        self.db = self.root / "pilot.sqlite"
        self.origin = {
            "source_repository": "Maremoo2/rikstoto-program-collector",
            "github_run_id": 1, "created_at_utc": STAMP, "event": "schedule",
            "obtained_via_authenticated_gh_cli": True, "conclusion": "success",
            "head_sha": "a" * 40, "workflow_id": 388333234,
            "workflow_path": ".github/workflows/rikstoto-morning.yml",
            "head_branch": "main", "head_repository": "Maremoo2/rikstoto-program-collector",
        }
        self.source = {
            "finished_at_utc": AT, "races_in_fixed_cohort": [RACE],
            "race_readiness_after": [{"race_id": RACE, "canonical_start_utc": START,
                                      "earliest_retained_source_start_utc": START,
                                      "win_market_complete_as_of_t4": True}],
        }
        roster = [{"start_number": i, "horse_name": f"Horse {i}",
                   "registration_number": f"57800102023500{i}", "scratched": i == 3}
                  for i in (1, 2, 3)]
        self.checks = {
            "collector_starts_sha256": "a" * 64,
            "collector_program_pdf_sha256": "b" * 64,
            "collector_manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            "collector_starts_observed_at_utc": STAMP,
            "collector_starts_uri": "https://www.rikstoto.no/test",
        }
        self.handoff = {"as_of_utc": AT, "records": [{
            "race_id": RACE, "blockers": sorted(ATG_ONLY), "source_imported_to_sqlite": True,
            "import_record_verified": True, "model_input_approved": False,
            "research_model_eligible": False, "import_payload_id": "original",
            "runners": roster, "model_input_sources": self.checks,
        }]}
        self.result = {
            "race_id": RACE, "status": "ISOLATED_REPLAY_NOT_ADMITTED",
            "champion_version": "FUNDAMENTAL_CHAMPION_V1_1",
            "core_model_id": "CORE_004_EXPLORATORY_MULTIFACTOR_V0_NOT_FITTED",
            "generated_at_utc": AT, "source_quality": "SAME_PROVIDER_PDF_JSON_CONCORDANT",
            "source_hashes": {"starts": "a" * 64, "program": "b" * 64},
            "roster": [{"selection_id": str(r["start_number"]), "horse_name": r["horse_name"],
                        "registration_observed": r["registration_number"],
                        "scratched": r["scratched"]} for r in roster],
            "champion": {"1": 0.4, "2": 0.6}, "core": {"1": 0.3, "2": 0.7},
            "replay_as_of_utc": STAMP, "scheduled_start_utc": START, "cutoff_utc": CUTOFF,
            "bet_authority": False, "pit_certified": False, "model_input_approved": False,
        }
        with sqlite3.connect(self.db) as conn:
            conn.executescript("""
            CREATE TABLE races(race_id,start_time_utc);
            CREATE TABLE runners(race_id,selection_id,horse_name,scratched);
            CREATE TABLE provider_payloads(payload_id,provider,category,payload_json,
                                            observed_at_utc,source_uri);
            """)
            conn.execute("INSERT INTO races VALUES (?,?)", (RACE, START))
            conn.executemany("INSERT INTO runners VALUES (?,?,?,?)",
                             [(RACE, str(r["start_number"]), r["horse_name"], int(r["scratched"]))
                              for r in roster])
            conn.execute("INSERT INTO provider_payloads VALUES (?,?,?,?,?,?)",
                         ("original", "collector", "ORIGINAL_PROGRAM_ROSTER_V1",
                          json.dumps({"race_id": RACE, "original_field": roster,
                                      "source_checksums": self.checks}),
                          STAMP, self.checks["collector_starts_uri"]))

    def run_admission(self, *, at=AT, replay_at=AT, end=None):
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        times = [datetime.fromisoformat(at), datetime.fromisoformat(end or at)]
        with patch("hbi.norwegian_research_admission._now", side_effect=times), patch(
            "hbi.norwegian_research_admission.replay", return_value=copy.deepcopy(self.result),
        ):
            output = admission(self.db, self.root, self.origin, self.source, self.handoff,
                               source_sha=SHA, replay_as_of=replay_at)
        self.assertEqual(before, hashlib.sha256(self.db.read_bytes()).hexdigest())
        return output["records"][0]

    def test_retrospective_is_never_prospective(self):
        row = self.run_admission()
        self.assertEqual(row["status"], "RETROSPECTIVE_RESEARCH_ADMITTED")
        self.assertIsNone(row["freeze_candidate_at_utc"])
        for flag in ("prospective_prediction", "pit_certified", "model_input_approved",
                     "bet_authority", "ledger_eligible", "res003_eligible",
                     "market_original_certified"):
            self.assertIs(row[flag], False)

    def test_live_candidate_needs_external_artifact(self):
        row = self.run_admission(replay_at=None)
        self.assertEqual(row["status"], "PROSPECTIVE_RESEARCH_FREEZE_CANDIDATE")
        self.assertEqual(row["freeze_candidate_at_utc"], AT)
        self.assertTrue(row["external_pre_cutoff_artifact_required"])
        self.assertFalse(row["prospective_prediction"])

    def test_wrong_blocker_stays_blocked(self):
        self.handoff["records"][0]["blockers"].append("COLLECTOR_LIVE_ROSTER_REVISION_CONFLICT")
        self.assertEqual(self.run_admission()["reason"], "RESEARCH_FALLBACK_NOT_APPLICABLE")

    def test_market_gap_does_not_change_market_free_estimator(self):
        self.source["race_readiness_after"][0]["win_market_complete_as_of_t4"] = False
        row = self.run_admission()
        self.assertEqual(row["status"], "RETROSPECTIVE_RESEARCH_ADMITTED")
        self.assertFalse(row["market_source_ready"])

    def test_bad_original_hash(self):
        self.result["source_hashes"]["starts"] = "c" * 64
        self.assertEqual(self.run_admission()["reason"], "RESEARCH_ORIGINAL_HASH_CONFLICT")

    def test_scratch_revision(self):
        self.result["roster"][0]["scratched"] = True
        self.assertEqual(self.run_admission()["reason"], "RESEARCH_HANDOFF_ROSTER_CONFLICT")

    def test_bad_vector(self):
        self.result["core"]["3"] = 0.01
        self.assertEqual(self.run_admission()["reason"], "RESEARCH_VECTOR_INVALID")

    def test_pdf_only_blocked(self):
        self.result["source_quality"] = "PDF_AGGREGATE_ONLY"
        self.assertEqual(self.run_admission()["reason"], "RESEARCH_PDF_JSON_CONCORDANCE_REQUIRED")

    def test_at_cutoff_blocked(self):
        row = self.run_admission(at=CUTOFF, replay_at=CUTOFF)
        self.assertEqual(row["reason"], "NOT_BEFORE_CONSERVATIVE_T4")

    def test_expired_roster_at_finish_blocked(self):
        row = self.run_admission(replay_at=None, end="2027-01-01T17:21:00+00:00")
        self.assertEqual(row["reason"], "RESEARCH_FREEZE_MISSED_CUTOFF_OR_FRESHNESS")

    def test_missing_origin_blocked(self):
        self.origin["head_branch"] = "other"
        with self.assertRaisesRegex(ValueError, "RESEARCH_COLLECTOR_ORIGIN_UNVERIFIED"):
            self.run_admission()


@unittest.skipUnless(os.environ.get("RIKSTOTO_FIRST_ACCEPTANCE_DIR"), "Optional authentic archive")
class AuthenticArchiveTest(unittest.TestCase):
    def test_jarlsberg_original_and_negative_control(self):
        root = Path(os.environ["RIKSTOTO_FIRST_ACCEPTANCE_DIR"])
        archive = root / "collector-original.zip"
        self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(),
                         "ed959d1cff9040ed7c43aefd9707ff65da8ed5962904135fe92b6884af2557dc")
        def read(name):
            return json.loads((root / name).read_bytes())
        report = admission(root / "core003-pilot.sqlite", archive, read("provenance.json"),
                           read("core003-pilot-report.json"), read("collector-handoff.json"),
                           source_sha=SHA, replay_as_of=AT)
        self.assertEqual(len(report["records"]), 3)
        race = next(r for r in report["records"] if r["race_id"] == RACE)
        self.assertEqual(race["status"], "RETROSPECTIVE_RESEARCH_ADMITTED")
        self.assertEqual(set(race["champion"]), {"1", "2", "4", "5"})
        self.assertAlmostEqual(race["champion"]["4"], 0.3665719940571501)
        self.assertAlmostEqual(race["core"]["4"], 0.37709331795746115)
        self.assertTrue(race["market_source_ready"])
        with self.assertRaisesRegex(ValueError, "PDF_AGGREGATE_FIELD_UNVERIFIED"):
            replay(archive, "RIKSTOTO:JA_NR_2027-01-01:4", source_as_of=AT)
        with self.assertRaisesRegex(ValueError, "COLLECTOR_OBSERVATION_AFTER_ASOF"):
            replay(archive, RACE, source_as_of="2027-01-01T16:00:00+00:00")
