"""Test only the exact-state acceptance guard, not a new settlement engine."""
import copy
import importlib.util
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "scripts" / "p0_settlement_exact_state_replay.py"
SPEC = importlib.util.spec_from_file_location("p0_settlement_exact_state_replay", PATH)
assert SPEC and SPEC.loader
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)
number_set, physical_gate, scratch_set = module.number_set, module.physical_gate, module.scratch_set


def fixture():
    return {
        "ticket": {"race_id": "RIKSTOTO:BJ_NR_2026-11-03:8",
                   "provider_raceday_key": "BJ_NR_2026-11-03",
                   "selections_json": '["2"]'},
        "race": {"race_no": 8, "race_date": "2026-11-03"},
        "listed": {"2": "Fixture A", "4": "Fixture B", "5": "Fixture C"},
        "frozen": {"2", "4"},
        "cached": "4",
        "bodies": {
            "starts": {"8": [
                {"startNumber": 2, "horseName": "Fixture A", "isScratched": False},
                {"startNumber": 4, "horseName": "Fixture B", "isScratched": False},
                {"startNumber": 5, "horseName": "Fixture C", "isScratched": True},
            ]},
            "scratched": {"8": [5]},
            "complete": {"isComplete": True, "results": [
                {"startNumber": 2, "place": 0, "kmTime": "Dsk", "odds": 2.57},
                {"startNumber": 4, "place": 1},
            ]},
            "day": {"finalOdds": {"winOdds": {"8": {
                "4": {"payoutStatus": "Dividends", "odds": 4.4},
            }}}},
        },
    }


def test_explicit_source_and_negative_mutations():
    data = fixture()
    assert physical_gate(**data) == []
    negative = copy.deepcopy(data)
    negative["bodies"]["scratched"] = {}
    assert "SCRATCH_SOURCE_UNKNOWN_OR_CONFLICT" in physical_gate(**negative)
    negative = copy.deepcopy(data)
    negative["bodies"]["complete"]["results"].append(
        negative["bodies"]["complete"]["results"][0]
    )
    assert "COMPLETE_RESULT_FIELD_MISMATCH" in physical_gate(**negative)
    negative = copy.deepcopy(data)
    negative["cached"] = "2"
    assert "OFFICIAL_WINNER_MISMATCH_OR_AMBIGUOUS" in physical_gate(**negative)
    negative = copy.deepcopy(data)
    negative["bodies"]["day"]["finalOdds"]["winOdds"]["8"]["4"]["odds"] = 0
    assert "WINNING_DIVIDEND_UNVERIFIED" in physical_gate(**negative)
    negative = copy.deepcopy(data)
    negative["bodies"]["complete"] = None
    assert "ORIGINAL_SOURCE_UNAVAILABLE" in physical_gate(**negative)


def test_sparse_and_duplicate_inputs_never_assert_zero_scratches():
    assert scratch_set({}, 8) is None
    assert scratch_set({"8": []}, 8) == set()
    assert scratch_set({"8": [5, 5]}, 8) is None
    assert number_set([{"startNumber": 2}, {"startNumber": 2}]) is None
