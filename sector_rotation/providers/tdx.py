"""Offline easy-tdx normalization; live integration is gated by the P0 probe.

This adapter intentionally accepts only supplied frames.  A current directory is
not a verified historical universe, and intraday daily bars are not confirmed
closing bars.  Neither can be promoted through the regular sync pipeline yet.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Mapping, Any
from zoneinfo import ZoneInfo

from .base import DailyBar, Sector, SectorProvider, SectorType, as_float, validate_sector_type


class TdxFixtureProvider(SectorProvider):
    """Normalize captured or synthetic easy-tdx frames for offline research."""

    source = "tdx"

    def __init__(self, catalog: Mapping[str, Any], history: Mapping[tuple[str, str], Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.catalog = catalog
        self.history = history

    def list_sectors(self, sector_type: SectorType) -> list[Sector]:
        sector_type = validate_sector_type(sector_type)
        frame = self.catalog[sector_type]
        result = []
        seen = set()
        for _, row in frame.iterrows():
            code, name = row.get('code'), row.get('name')
            if code is None or name is None or str(code) in ('', 'nan') or str(name) in ('', 'nan'):
                continue
            code = str(code)
            if code in seen:
                raise ValueError(f'duplicate TDX sector code: {code}')
            seen.add(code)
            result.append(Sector('tdx', sector_type, code, str(name), mapping_quality='unverified'))
        return result

    def fetch_daily(self, sector_type: SectorType, sector_id: str, start: date, end: date) -> list[DailyBar]:
        sector_type = validate_sector_type(sector_type)
        if start > end:
            raise ValueError('start must not be after end')
        sectors = {sector.sector_id: sector for sector in self.list_sectors(sector_type)}
        if sector_id not in sectors:
            raise ValueError(f'unknown TDX sector id: {sector_id}')
        frame = self.history[(sector_type, sector_id)]
        fetched_at = datetime.now(ZoneInfo('Asia/Shanghai'))
        result = []
        seen = set()
        for _, row in frame.iterrows():
            value = row.get('datetime')
            day = value.date() if isinstance(value, datetime) else date.fromisoformat(str(value)[:10])
            if not start <= day <= end:
                continue
            if day in seen:
                raise ValueError(f'duplicate TDX bar date: {day}')
            seen.add(day)
            result.append(DailyBar(
                source='tdx', sector_type=sector_type, sector_id=sector_id,
                sector_name=sectors[sector_id].sector_name, trade_date=day,
                open=as_float(row.get('open')), high=as_float(row.get('high')),
                low=as_float(row.get('low')), close=as_float(row.get('close')),
                pct_change=None, pct_method=None, volume=None, amount=None,
                fetched_at=fetched_at, available_at=None, status='incomplete',
            ))
        return sorted(result, key=lambda bar: bar.trade_date)
