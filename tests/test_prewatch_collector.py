from datetime import UTC, datetime

import pytest

from hbi.prewatch_collector import MISSING, STALE, stage


def test_waits_for_new_completed_run_without_redownloading_stale(monkeypatch, tmp_path):
    attempts = iter([1, 1, 2])
    downloads = []
    pauses = []
    monkeypatch.setattr(
        "hbi.prewatch_collector.select_collector_run", lambda runs, dates, now: {"id": runs}
    )

    def verify(root, day, *, clock):
        assert day == "2026-12-08"
        return root / "archive", root / "checksum", {"reason": STALE if root.name == "1" else None}

    monkeypatch.setattr("hbi.prewatch_collector.verify_publication", verify)
    _, _, report = stage(
        tmp_path, list_runs=lambda: next(attempts),
        download=lambda run, root: downloads.append(run),
        clock=lambda: datetime(2026, 12, 8, 15, 3, tzinfo=UTC), elapsed=lambda: sum(pauses),
        pause=pauses.append,
    )
    assert downloads == [1, 2]
    assert pauses == [30, 30]
    assert report["collector_github_run_id"] == 2


def test_missing_publication_fails_at_deadline(tmp_path):
    pauses = []

    def unexpected_download(*args):
        pytest.fail("an unqualified run was downloaded")

    with pytest.raises(ValueError, match=MISSING):
        stage(
            tmp_path, list_runs=list, download=unexpected_download,
            clock=lambda: datetime(2026, 12, 8, 15, 3, tzinfo=UTC),
            elapsed=lambda: sum(pauses), pause=pauses.append,
        )
    assert sum(pauses) == 600


def test_invalid_publication_does_not_fall_back(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "hbi.prewatch_collector.select_collector_run", lambda runs, dates, now: {"id": 42}
    )
    with pytest.raises(ValueError, match="ARCHIVE_MISSING_OR_AMBIGUOUS"):
        stage(
            tmp_path, list_runs=list, download=lambda run, root: None,
            clock=lambda: datetime(2026, 12, 8, 15, 3, tzinfo=UTC),
            elapsed=lambda: 0, pause=lambda _: pytest.fail("retried invalid publication"),
        )
