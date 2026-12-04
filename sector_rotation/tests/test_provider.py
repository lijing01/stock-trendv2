from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from sector_rotation.providers.base import (
    ProviderError,
    RateLimited,
    SectorProvider,
    as_float,
    validate_sector_type,
)
from sector_rotation.providers.em import EastMoneyProvider


class StubProvider(SectorProvider):
    source = "stub"

    def list_sectors(self, sector_type):
        return []

    def fetch_daily(self, sector_type, sector_id, start, end):
        return []


def test_retry_policy_retries_transient_failures(monkeypatch) -> None:
    monkeypatch.setattr("sector_rotation.providers.base.random.uniform", lambda *_: 0)
    sleeps: list[float] = []
    provider = StubProvider(
        request_interval=0, max_retries=3, backoff_base=0.5, sleep=sleeps.append
    )
    attempts = 0

    def transient_failure():
        nonlocal attempts
        attempts += 1
        raise TimeoutError("upstream timeout")

    with pytest.raises(ProviderError, match="failed after 3 attempts"):
        provider._call("history", transient_failure)

    assert attempts == 3
    assert sleeps == [0.5, 1.0]


@pytest.mark.parametrize("message", ["HTTP 429", "too many requests", "访问过于频繁", "封禁"])
def test_rate_limit_stops_without_retry(message: str) -> None:
    provider = StubProvider(request_interval=0, max_retries=3, sleep=lambda _: None)
    attempts = 0

    def rate_limited():
        nonlocal attempts
        attempts += 1
        raise RuntimeError(message)

    with pytest.raises(RateLimited) as error:
        provider._call("listing", rate_limited)

    assert error.value.stop_batch is True
    assert attempts == 1


def test_normalization_rejects_invalid_numbers_and_sector_types() -> None:
    assert as_float("1.25") == 1.25
    assert as_float(None) is None
    assert as_float("bad") is None
    assert as_float(float("nan")) is None
    assert as_float(float("inf")) is None
    assert validate_sector_type("concept") == "concept"
    with pytest.raises(ValueError):
        validate_sector_type("theme")


class EmClient:
    def stock_board_concept_name_em(self):
        return pd.DataFrame(
            [
                {"板块代码": "BK001", "板块名称": "板块甲", "涨跌幅": "3.20"},
                {"板块代码": None, "板块名称": "缺代码", "涨跌幅": "9.99"},
            ]
        )

    def stock_board_concept_hist_em(self, **kwargs):
        assert kwargs == {
            "symbol": "BK001",
            "start_date": "20261201",
            "end_date": "20261202",
            "adjust": "",
            "period": "daily",
        }
        return pd.DataFrame(
            [
                {
                    "日期": "2026-12-02",
                    "开盘": "10.0",
                    "最高": "11.0",
                    "最低": "9.5",
                    "收盘": "10.5",
                    "涨跌幅": "5.00",
                    "成交量": "100",
                    "成交额": "1000",
                }
            ]
        )


def test_em_provider_maps_catalog_history_and_snapshot_offline() -> None:
    provider = EastMoneyProvider(client=EmClient(), request_interval=0)

    sectors = provider.list_sectors("concept")
    assert [(item.sector_id, item.sector_name, item.mapping_quality) for item in sectors] == [
        ("BK001", "板块甲", "unverified")
    ]

    bars = provider.fetch_daily("concept", "BK001", date(2026, 12, 1), date(2026, 12, 2))
    assert len(bars) == 1
    assert bars[0].trade_date == date(2026, 12, 2)
    assert bars[0].pct_change == 5.0
    assert bars[0].pct_method == "reported"
    assert bars[0].status == "final"

    snapshots = provider.fetch_snapshot("concept")
    assert [(item.sector_id, item.pct_change, item.status) for item in snapshots] == [
        ("BK001", 3.2, "realtime")
    ]
