from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("duckdb")

from sector_rotation.providers.base import Sector, Snapshot
from sector_rotation.services.intraday import (
    capture_snapshot,
    is_trading_time,
    snapshot_is_stale,
)
from sector_rotation.storage.repository import SectorRepository


SHANGHAI = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 12, 4)


class FakeSnapshotProvider:
    source = "fixture"

    def __init__(self, *, missing=(), fail=False, fetched_at=None):
        self.missing = set(missing)
        self.fail = fail
        self.fetched_at = fetched_at

    def list_sectors(self, sector_type):
        return [
            Sector(self.source, sector_type, sector_id, sector_id.upper())
            for sector_id in ("a", "b", "c")
        ]

    def fetch_snapshot(self, sector_type):
        if self.fail:
            raise RuntimeError("network unavailable")
        fetched_at = self.fetched_at or datetime(2026, 12, 4, 10, 0, tzinfo=SHANGHAI)
        return [
            Snapshot(
                self.source,
                sector_type,
                sector_id,
                sector_id.upper(),
                DAY,
                None,
                fetched_at,
                {"a": 1.0, "b": 3.0, "c": -2.0}[sector_id],
                None,
                "realtime",
            )
            for sector_id in ("a", "b", "c")
            if sector_id not in self.missing
        ]


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        ((9, 29), False),
        ((9, 30), True),
        ((11, 30), True),
        ((11, 31), False),
        ((13, 0), True),
        ((15, 0), True),
        ((15, 1), False),
    ],
)
def test_trading_time_respects_sessions(clock, expected):
    current = datetime(2026, 12, 4, *clock, tzinfo=SHANGHAI)
    assert is_trading_time(current, [DAY]) is expected
    assert not is_trading_time(current, [])


def test_snapshot_batches_are_isolated_and_ranked(tmp_path):
    repo = SectorRepository(tmp_path / "snapshot.duckdb")
    now = datetime(2026, 12, 4, 10, 0, tzinfo=SHANGHAI)

    first = capture_snapshot(repo, FakeSnapshotProvider(), "concept", [DAY], now=now)
    second = capture_snapshot(repo, FakeSnapshotProvider(missing={"b"}), "concept", [DAY], now=now)

    assert first["batch_id"] != second["batch_id"]
    assert repo.db.execute("select count(*) from sector_snapshot").fetchone()[0] == 5
    first_rows = repo.snapshot_rank(
        "fixture", "concept", batch_id=first["batch_id"], as_of=now
    )
    second_rows = repo.snapshot_rank(
        "fixture", "concept", batch_id=second["batch_id"], as_of=now
    )
    assert first_rows.sector_id.tolist() == ["b", "a", "c"]
    assert first_rows.batch_id.nunique() == 1
    assert second_rows.sector_id.tolist() == ["a", "c"]
    assert second_rows.batch_status.unique().tolist() == ["incomplete"]
    assert second_rows.coverage.unique().tolist() == pytest.approx([2 / 3])
    assert not first_rows.quote_time_available.any()
    repo.close()


def test_failure_is_recorded_without_snapshot_or_daily_mutation(tmp_path):
    repo = SectorRepository(tmp_path / "failure.duckdb")
    now = datetime(2026, 12, 4, 10, 0, tzinfo=SHANGHAI)

    result = capture_snapshot(
        repo, FakeSnapshotProvider(fail=True), "industry", [DAY], now=now
    )

    assert result["status"] == "failed"
    assert result["valid_count"] == 0
    assert result["failed_count"] == 3
    assert "network unavailable" in result["failures"][0]
    assert repo.db.execute("select count(*) from sector_snapshot").fetchone()[0] == 0
    assert repo.db.execute("select count(*) from sector_daily").fetchone()[0] == 0
    batch = repo.snapshot_batches("fixture", "industry").iloc[0]
    assert batch["status"] == "failed"
    assert "network unavailable" in batch["error_summary"]
    repo.close()


def test_staleness_and_close_transition_do_not_promote_snapshot(tmp_path):
    repo = SectorRepository(tmp_path / "stale.duckdb")
    captured_at = datetime(2026, 12, 4, 14, 30, tzinfo=SHANGHAI)
    result = capture_snapshot(
        repo,
        FakeSnapshotProvider(fetched_at=captured_at),
        "concept",
        [DAY],
        now=captured_at,
    )
    intraday_as_of = datetime(2026, 12, 4, 14, 45, tzinfo=SHANGHAI)

    rows = repo.snapshot_rank(
        "fixture",
        "concept",
        batch_id=result["batch_id"],
        as_of=intraday_as_of,
        stale_after=timedelta(minutes=10),
        trading_days=[DAY],
    )
    assert rows.is_stale.all()
    assert rows.freshness_status.unique().tolist() == ["stale"]
    assert snapshot_is_stale(captured_at, intraday_as_of, timedelta(minutes=10))
    assert repo.db.execute("select count(*) from sector_daily").fetchone()[0] == 0
    after_close = datetime(2026, 12, 4, 15, 5, tzinfo=SHANGHAI)
    after_close_rows = repo.snapshot_rank(
        "fixture",
        "concept",
        batch_id=result["batch_id"],
        as_of=after_close,
        stale_after=timedelta(minutes=10),
        trading_days=[DAY],
    )
    assert not after_close_rows.is_stale.any()
    assert after_close_rows.freshness_status.unique().tolist() == ["closed"]
    with pytest.raises(ValueError, match="交易日交易时段"):
        capture_snapshot(
            repo,
            FakeSnapshotProvider(),
            "concept",
            [DAY],
            now=after_close,
        )
    repo.close()
