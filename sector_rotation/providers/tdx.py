"""Offline easy-tdx normalization; live integration is gated by the P0 probe.

This adapter intentionally accepts only supplied frames.  A current directory is
not a verified historical universe, and intraday daily bars are not confirmed
closing bars.  Neither can be promoted through the regular sync pipeline yet.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Mapping, Any
from zoneinfo import ZoneInfo

from .base import DailyBar, Sector, SectorProvider, SectorType, Snapshot, as_float, validate_sector_type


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


class TdxExperimentalSnapshotProvider(SectorProvider):
    """Read live TDX rankings for isolated experiments; not a verified provider.

    The caller owns the connected client and must close it. No timestamp or
    amount semantics are inferred from the upstream ranking.
    """

    source = 'tdx'

    def __init__(self, client: Any, *, catalog_count: int = 2000, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if catalog_count < 1:
            raise ValueError('catalog_count must be positive')
        self.client = client
        self.catalog_count = catalog_count
        self._catalog: dict[str, list[Sector]] = {}

    @staticmethod
    def _board_type(sector_type: SectorType) -> Any:
        from easy_tdx import BoardType
        return BoardType.HY if validate_sector_type(sector_type) == 'industry' else BoardType.GN

    def list_sectors(self, sector_type: SectorType) -> list[Sector]:
        sector_type = validate_sector_type(sector_type)
        frame = self._call('board_list', self.client.get_board_list,
                           board_type=self._board_type(sector_type), count=self.catalog_count)
        if len(frame) >= self.catalog_count:
            raise ValueError('TDX catalog may be truncated')
        sectors = TdxFixtureProvider({sector_type: frame}, {}).list_sectors(sector_type)
        if not sectors or len(sectors) != len(frame):
            raise ValueError('TDX catalog is empty or contains invalid entries')
        self._catalog[sector_type] = sectors
        return sectors

    def fetch_snapshot(self, sector_type: SectorType) -> list[Snapshot]:
        sector_type = validate_sector_type(sector_type)
        sectors = self._catalog.get(sector_type)
        if not sectors:
            raise ValueError('fetch catalog before ranking')
        frame = self._call('board_ranking', self.client.get_board_ranking,
                           board_type=self._board_type(sector_type), top_n=len(sectors),
                           sort_by='change_pct')
        fetched_at = datetime.now(ZoneInfo('Asia/Shanghai'))
        catalog = {sector.sector_id: sector for sector in sectors}
        seen: set[str] = set()
        snapshots = []
        for _, row in frame.iterrows():
            code = str(row.get('code', ''))
            if code not in catalog or code in seen:
                raise ValueError(f'unknown or duplicate ranking code: {code}')
            seen.add(code)
            pct = as_float(row.get('change_pct'))
            if pct is None:
                raise ValueError(f'invalid ranking change_pct: {code}')
            snapshots.append(Snapshot(
                source='tdx', sector_type=sector_type, sector_id=code,
                sector_name=catalog[code].sector_name, trade_date=fetched_at.date(),
                quote_at=None, fetched_at=fetched_at, pct_change=pct, amount=None,
                status='incomplete',
            ))
        if seen != set(catalog):
            raise ValueError(f'TDX ranking coverage mismatch: {len(seen)}/{len(catalog)}')
        return snapshots

    def fetch_daily(self, sector_type: SectorType, sector_id: str, start: date, end: date) -> list[DailyBar]:
        from .base import UnsupportedCapability
        raise UnsupportedCapability('experimental snapshot provider does not support history')
