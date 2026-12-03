"""Tonghuashun sector catalog and closed daily history."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo
from typing import Any

from .base import DailyBar, Sector, SectorProvider, SectorType, UnsupportedCapability, as_float, validate_sector_type

SHANGHAI = ZoneInfo("Asia/Shanghai")


class ThsProvider(SectorProvider):
    source = "ths"

    def __init__(self, *, client: Any | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if client is None:
            import akshare as client
        self.client = client
        self._catalog: dict[SectorType, dict[str, Sector]] = {}

    def list_sectors(self, sector_type: SectorType) -> list[Sector]:
        sector_type = validate_sector_type(sector_type)
        function = getattr(self.client, f"stock_board_{sector_type}_name_ths")
        frame = self._call(f"list_{sector_type}", function)
        sectors = [
            Sector("ths", sector_type, str(row["code"]), str(row["name"]), mapping_quality="name_only")
            for _, row in frame.iterrows()
            if row.get("code") is not None and row.get("name") is not None
        ]
        self._catalog[sector_type] = {item.sector_id: item for item in sectors}
        return sectors

    def fetch_daily(
        self, sector_type: SectorType, sector_id: str, start: date, end: date
    ) -> list[DailyBar]:
        sector_type = validate_sector_type(sector_type)
        sector = self._resolve(sector_type, sector_id)
        function = getattr(self.client, f"stock_board_{sector_type}_index_ths")
        frame = self._call(
            f"daily_{sector_type}", function, symbol=sector.sector_name,
            start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d")
        )
        fetched_at = datetime.now(SHANGHAI)
        result: list[DailyBar] = []
        for _, row in frame.sort_values("日期").iterrows():
            close = as_float(row.get("收盘价"))
            result.append(DailyBar(
                source="ths", sector_type=sector_type, sector_id=sector.sector_id,
                sector_name=sector.sector_name, trade_date=_as_date(row.get("日期")),
                open=as_float(row.get("开盘价")), high=as_float(row.get("最高价")),
                low=as_float(row.get("最低价")), close=close, pct_change=None,
                pct_method=None,
                volume=as_float(row.get("成交量")), amount=as_float(row.get("成交额")),
                fetched_at=fetched_at, available_at=fetched_at, status="final",
            ))
        return result

    def fetch_snapshot(self, sector_type: SectorType):
        raise UnsupportedCapability("THS has no verified same-basis all-sector snapshot API")

    def fetch_members(self, sector_type: SectorType, sector_id: str):
        raise UnsupportedCapability("THS member history is outside the verified P0 capability")

    def _resolve(self, sector_type: SectorType, sector_id: str) -> Sector:
        if sector_id not in self._catalog.get(sector_type, {}):
            self.list_sectors(sector_type)
        try:
            return self._catalog[sector_type][sector_id]
        except KeyError as exc:
            raise ValueError(f"unknown THS {sector_type} sector id: {sector_id}") from exc


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])
