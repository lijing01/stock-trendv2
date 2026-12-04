"""East Money sector history, realtime listing, and current members."""

from __future__ import annotations

from datetime import date, datetime
import time
from zoneinfo import ZoneInfo
from typing import Any

from .base import DailyBar, Sector, SectorMember, SectorProvider, SectorType, Snapshot, as_float, validate_sector_type

SHANGHAI = ZoneInfo("Asia/Shanghai")


class EastMoneyProvider(SectorProvider):
    source = "em"

    def __init__(self, *, client: Any | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if client is None:
            import akshare as client
        self.client = client
        self._catalog: dict[SectorType, dict[str, Sector]] = {}
        self._snapshot_listing: dict[SectorType, tuple[float, Any]] = {}

    def list_sectors(self, sector_type: SectorType) -> list[Sector]:
        sector_type = validate_sector_type(sector_type)
        frame = self._listing(sector_type)
        sectors = [
            Sector("em", sector_type, str(row["板块代码"]), str(row["板块名称"]), mapping_quality="unverified")
            for _, row in frame.iterrows()
            if row.get("板块代码") is not None and row.get("板块名称") is not None
        ]
        self._catalog[sector_type] = {item.sector_id: item for item in sectors}
        # Snapshot capture calls list_sectors immediately before fetch_snapshot.
        # Reusing this validated response avoids mixing two independently paged
        # realtime listings into one logical batch.
        self._snapshot_listing[sector_type] = (time.monotonic(), frame)
        return sectors

    def fetch_daily(
        self, sector_type: SectorType, sector_id: str, start: date, end: date
    ) -> list[DailyBar]:
        sector_type = validate_sector_type(sector_type)
        sector = self._resolve(sector_type, sector_id)
        function = getattr(self.client, f"stock_board_{sector_type}_hist_em")
        kwargs = dict(symbol=sector.sector_id, start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"), adjust="")
        kwargs["period"] = "daily" if sector_type == "concept" else "日k"
        frame = self._call(f"daily_{sector_type}", function, **kwargs)
        fetched_at = datetime.now(SHANGHAI)
        return [
            DailyBar(
                source="em", sector_type=sector_type, sector_id=sector.sector_id,
                sector_name=sector.sector_name, trade_date=_as_date(row.get("日期")),
                open=as_float(row.get("开盘")), high=as_float(row.get("最高")),
                low=as_float(row.get("最低")), close=as_float(row.get("收盘")),
                pct_change=as_float(row.get("涨跌幅")), pct_method="reported",
                volume=as_float(row.get("成交量")), amount=as_float(row.get("成交额")),
                fetched_at=fetched_at, available_at=fetched_at, status="final",
            )
            for _, row in frame.sort_values("日期").iterrows()
        ]

    def fetch_snapshot(self, sector_type: SectorType) -> list[Snapshot]:
        sector_type = validate_sector_type(sector_type)
        cached = self._snapshot_listing.pop(sector_type, None)
        if cached is not None and time.monotonic() - cached[0] <= 30:
            frame = cached[1]
        else:
            frame = self._listing(sector_type)
        fetched_at = datetime.now(SHANGHAI)
        return [
            Snapshot(
                source="em", sector_type=sector_type, sector_id=str(row["板块代码"]),
                sector_name=str(row["板块名称"]), trade_date=fetched_at.date(), quote_at=None,
                fetched_at=fetched_at, pct_change=as_float(row.get("涨跌幅")), amount=None,
                status="realtime",
            )
            for _, row in frame.iterrows()
            if row.get("板块代码") is not None and row.get("板块名称") is not None
        ]

    def fetch_members(self, sector_type: SectorType, sector_id: str) -> list[SectorMember]:
        sector_type = validate_sector_type(sector_type)
        function = getattr(self.client, f"stock_board_{sector_type}_cons_em")
        frame = self._call(f"members_{sector_type}", function, symbol=sector_id)
        observed_at = datetime.now(SHANGHAI)
        return [
            SectorMember("em", sector_type, sector_id, str(row["代码"]), observed_at)
            for _, row in frame.iterrows() if row.get("代码") is not None
        ]

    def _listing(self, sector_type: SectorType):
        function = getattr(self.client, f"stock_board_{sector_type}_name_em")

        def fetch_validated_listing():
            frame = function()
            required = {"板块代码", "板块名称"}
            if not required.issubset(frame.columns):
                raise ValueError(f"EM {sector_type} 目录缺少必要字段")
            identities = frame.loc[:, ["板块代码", "板块名称"]].dropna()
            duplicate_ids = identities[identities.duplicated("板块代码", keep=False)]
            if not duplicate_ids.empty:
                sample = ", ".join(
                    f"{row['板块代码']}:{row['板块名称']}"
                    for _, row in duplicate_ids.head(6).iterrows()
                )
                raise ValueError(f"EM {sector_type} 分页目录包含重复 ID: {sample}")
            return frame

        return self._call(f"list_{sector_type}", fetch_validated_listing)

    def _resolve(self, sector_type: SectorType, sector_id: str) -> Sector:
        if sector_id not in self._catalog.get(sector_type, {}):
            self.list_sectors(sector_type)
        try:
            return self._catalog[sector_type][sector_id]
        except KeyError as exc:
            raise ValueError(f"unknown EM {sector_type} sector id: {sector_id}") from exc


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])
