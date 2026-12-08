from datetime import datetime
import math
from pathlib import Path

from sector_rotation.services.benchmark_sync import (
    normalize_benchmark_records,
    sync_benchmark_csv,
)
from sector_rotation.services.calendar import SHANGHAI
from sector_rotation.services.hotspots import load_benchmark_csv


class _FakeMacClient:
    def __init__(self, rows):
        self._rows = rows
        self.calls = []
        self.disconnected = False

    def get_stock_kline(self, market, code, *, period=None, count=None, adjust=None):
        self.calls.append((market, code, count))
        return list(self._rows)

    def disconnect(self):
        self.disconnected = True


def test_normalize_benchmark_filters_unconfirmed_today_before_1600():
    records = [
        {"datetime": "2026-12-07", "close": 3994.11},
        {"datetime": "2026-12-08", "close": 4013.84},
    ]
    before_final = datetime(2026, 12, 8, 15, 30, tzinfo=SHANGHAI)
    rows = normalize_benchmark_records(records, now=before_final)
    assert [r["trade_date"] for r in rows] == ["2026-12-07"]
    assert rows[0]["available_at"] == "2026-12-07T16:00:00+08:00"

    after_final = datetime(2026, 12, 8, 16, 5, tzinfo=SHANGHAI)
    rows_after = normalize_benchmark_records(records, now=after_final)
    assert [r["trade_date"] for r in rows_after] == ["2026-12-07", "2026-12-08"]
    assert rows_after[1]["available_at"] == "2026-12-08T16:00:00+08:00"


def test_sync_benchmark_csv_writes_loadable_csv(tmp_path: Path):
    client = _FakeMacClient([
        {"datetime": "2026-12-04", "close": 4005.79},
        {"datetime": "2026-12-07", "close": 3994.11},
        {"datetime": "2026-12-08", "close": 4013.84},
        {"datetime": "2026-12-08", "close": 4013.84},  # duplicate date deduped
    ])
    out = tmp_path / "benchmark_csi300.csv"
    now = datetime(2026, 12, 8, 16, 10, tzinfo=SHANGHAI)
    summary = sync_benchmark_csv(out, code="000300", market=1, bars=120, now=now, client=client)

    assert summary["rows_written"] == 3
    assert summary["first_date"] == "2026-12-04"
    assert summary["last_date"] == "2026-12-08"
    assert client.calls == [(1, "000300", 120)]

    loaded = load_benchmark_csv(out, known_at=now)
    assert len(loaded) == 3
    assert math.isclose(loaded[-1].close, 4013.84, abs_tol=1e-6)


def test_df_to_stock_bars_handles_pandas_na():
    import pandas as pd
    from datetime import date
    from sector_rotation.cli import _df_to_stock_bars

    df = pd.DataFrame([{
        "stock_code": "000001",
        "trade_date": date(2026, 12, 8),
        "open": 10.0,
        "high": 10.5,
        "low": 9.9,
        "close": 10.2,
        "pre_close": pd.NA,
        "volume": 1000.0,
        "amount": 10200.0,
        "pct_change": pd.NA,
        "stock_name": pd.NA,
        "market": pd.NA,
        "is_st": pd.NA,
        "is_suspended": pd.NA,
        "is_limit_up": pd.NA,
        "is_limit_down": pd.NA,
        "list_date": pd.NaT,
    }])
    bars = _df_to_stock_bars(df)
    bar = bars["000001"][0]
    assert bar.pre_close is None
    assert bar.stock_name is None
    assert bar.market is None
    assert bar.is_limit_up is None
    assert bar.list_date is None
