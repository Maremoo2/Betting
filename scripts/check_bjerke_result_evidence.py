"""Check the recorded source review against the pinned Collector field."""

import argparse
import json
from collections import Counter
from pathlib import Path

from prewatch_dnt_bjerke_replay import RACE, collector_field


def start_key(row):
    return row["date"], row["track_code"], row["race_number"], row["collector_row_sha256"]


def verify(archive, checksum, evidence):
    collector, runners = collector_field(archive, checksum)
    ledger = json.loads(evidence.read_bytes())
    if (ledger["race_id"], ledger["collector"], ledger["authority"]) != (
        RACE, collector, "retrospective_source_review_only",
    ):
        raise ValueError("Evidence scope or Collector receipt mismatch")

    reviewed = {row["registration"]: row for row in ledger["runners"]}
    if len(ledger["runners"]) != 11 or set(reviewed) != {row["registration"] for row in runners}:
        raise ValueError("Evidence field mismatch")

    sources = Counter()
    for runner in runners:
        registration = runner["registration"]
        row = reviewed[registration]
        expected = sorted(map(start_key, runner["starts"]), reverse=True)
        if row["horse"] != runner["horse"] or list(map(start_key, row["starts"])) != expected:
            raise ValueError(f"Evidence identity or chronology mismatch for {registration}")
        for start in row["starts"]:
            provider = start["provider"]
            sources[provider, start["track_code"] if provider == "ATG" else ""] += 1
            if start["receipt"]["http"] != 200:
                raise ValueError(f"Missing result receipt for {registration}")
    if sources != {("DNT", ""): 48, ("ATG", "ÅR"): 4, ("ATG", "FÆ"): 1,
                   ("ATG", "RO"): 1, ("ATG", "BE"): 1}:
        raise ValueError(f"Unexpected result source coverage {sources}")
    print("Pinned Collector field agrees with all 55 reviewed starts for 11 horses.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("checksum", type=Path)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    verify(args.archive, args.checksum, args.evidence)
