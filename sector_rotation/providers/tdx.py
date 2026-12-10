"""TDX (easy-tdx) adapters: live provider, offline fixtures, and experimental snapshot."""
from __future__ import annotations

from datetime import date, datetime
import math
import time
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from ..services.calendar import SHANGHAI, is_final_date
from .base import (
    DailyBar,
    Sector,
    SectorProvider,
    SectorType,
    Snapshot,
    as_float,
    validate_sector_type,
)


def _is_connection_error(exc: Exception) -> bool:
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    cls_names = {cls.__name__.lower() for cls in type(exc).__mro__}
    if any("connection" in name or "timeout" in name for name in cls_names):
        return True
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in ("disconnect", "connection", "broken pipe", "reset by peer", "timed out", "closed")
    )


def _close_client_quietly(client: Any) -> None:
    if client is None:
        return
    for method in ("close", "disconnect"):
        fn = getattr(client, method, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass
            return


def _records_from_frame(frame: Any) -> list[dict[str, Any]]:
    if frame is None:
        return []
    if hasattr(frame, "to_dict"):
        return [dict(row) for row in frame.to_dict(orient="records")]
    return [dict(row) for row in frame]


def _parse_trade_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _default_mac_client() -> Any:
    from easy_tdx import MacClient

    client = MacClient.from_best_host()
    client.connect()
    return client


class TdxLiveProvider(SectorProvider):
    """Production easy-tdx sector provider for DuckDB sync and live snapshots.

    Lazily connects on first network call so constructing via get_provider('tdx')
    performs zero network I/O. Enforces 16:00 Asia/Shanghai closing finality for
    DailyBar.status / DailyBar.available_at.
    """

    source = "tdx"

    def __init__(
        self,
        *,
        client: Any = None,
        client_factory: Callable[[], Any] | None = None,
        catalog_count: int = 2000,
        listing_cache_ttl: float = 30.0,
        request_interval: float = 0.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        now_fn: Callable[[], datetime] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            request_interval=request_interval,
            max_retries=max_retries,
            backoff_base=backoff_base,
            **kwargs,
        )
        if catalog_count < 1:
            raise ValueError("catalog_count must be positive")
        if listing_cache_ttl < 0:
            raise ValueError("listing_cache_ttl must be non-negative")
        self._client = client
        self._owns_client = client is None
        self._client_factory = client_factory
        self.catalog_count = catalog_count
        self.listing_cache_ttl = listing_cache_ttl
        self._now_fn = now_fn
        self._catalog_meta: dict[str, dict[str, tuple[str, int]]] = {}
        self._listing_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    def _now(self) -> datetime:
        value = self._now_fn() if self._now_fn is not None else datetime.now(SHANGHAI)
        if value.tzinfo is None:
            return value.replace(tzinfo=SHANGHAI)
        return value.astimezone(SHANGHAI)

    def _ensure_client(self) -> Any:
        if self._client is None:
            factory = self._client_factory or _default_mac_client
            self._client = factory()
        return self._client

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            _close_client_quietly(self._client)
            self._client = None

    def __enter__(self) -> TdxLiveProvider:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _call_with_reconnect(
        self,
        operation: str,
        fn_getter: Callable[[Any], Callable[..., Any]],
        **kwargs: Any,
    ) -> Any:
        def invoke(**kw: Any) -> Any:
            client = self._ensure_client()
            try:
                return fn_getter(client)(**kw)
            except Exception as exc:
                if self._owns_client and _is_connection_error(exc):
                    _close_client_quietly(self._client)
                    self._client = None
                raise

        return self._call(operation, invoke, **kwargs)

    @staticmethod
    def _board_type(sector_type: SectorType) -> Any:
        from easy_tdx import BoardType

        return BoardType.HY if validate_sector_type(sector_type) == "industry" else BoardType.GN

    def _fetch_board_records(
        self,
        sector_type: SectorType,
        *,
        use_cache: bool = False,
    ) -> list[dict[str, Any]]:
        sector_type = validate_sector_type(sector_type)
        if use_cache and sector_type in self._listing_cache:
            cached_at, cached_records = self._listing_cache[sector_type]
            if time.monotonic() - cached_at <= self.listing_cache_ttl:
                return cached_records

        frame = self._call_with_reconnect(
            "board_list",
            lambda c: c.get_board_list,
            board_type=self._board_type(sector_type),
            count=self.catalog_count,
        )
        records = _records_from_frame(frame)
        if not records:
            raise ValueError(f"TDX {sector_type} catalog is empty")
        if len(records) >= self.catalog_count:
            raise ValueError(f"TDX {sector_type} catalog may be truncated (>= {self.catalog_count})")

        meta: dict[str, tuple[str, int]] = {}
        cleaned: list[dict[str, Any]] = []
        for row in records:
            raw_code = row.get("code")
            raw_name = row.get("name")
            code = "" if raw_code is None else str(raw_code).strip()
            name = "" if raw_name is None else str(raw_name).strip()
            if not code or not name or code.lower() == "nan" or name.lower() == "nan":
                raise ValueError(f"TDX {sector_type} catalog contains invalid entry: {row}")
            if code in meta:
                raise ValueError(f"duplicate TDX sector code: {code}")
            raw_market = row.get("market")
            market = int(raw_market) if raw_market is not None and str(raw_market) != "nan" else 1
            meta[code] = (name, market)
            cleaned.append(row)

        self._catalog_meta[sector_type] = meta
        self._listing_cache[sector_type] = (time.monotonic(), cleaned)
        return cleaned

    def list_sectors(self, sector_type: SectorType) -> list[Sector]:
        sector_type = validate_sector_type(sector_type)
        self._fetch_board_records(sector_type, use_cache=False)
        meta = self._catalog_meta[sector_type]
        return [
            Sector(
                source="tdx",
                sector_type=sector_type,
                sector_id=code,
                sector_name=name,
                mapping_quality="stable_id",
            )
            for code, (name, _) in meta.items()
        ]

    def fetch_daily(
        self,
        sector_type: SectorType,
        sector_id: str,
        start: date,
        end: date,
    ) -> list[DailyBar]:
        sector_type = validate_sector_type(sector_type)
        if start > end:
            raise ValueError("start must not be after end")
        meta = self._catalog_meta.get(sector_type)
        if not meta or sector_id not in meta:
            self.list_sectors(sector_type)
            meta = self._catalog_meta.get(sector_type, {})
        if sector_id not in meta:
            raise ValueError(f"unknown TDX sector id: {sector_id}")

        sector_name, market = meta[sector_id]
        fetched_at = self._now()
        cal_days = max(1, (max(fetched_at.date(), end) - start).days + 1)
        count = max(5, min(800, cal_days + 5))

        from easy_tdx import Adjust, Period

        frame = self._call_with_reconnect(
            "stock_kline",
            lambda c: c.get_stock_kline,
            market=market,
            code=sector_id,
            period=Period.DAILY,
            count=count,
            adjust=Adjust.NONE,
        )
        records = _records_from_frame(frame)
        result: list[DailyBar] = []
        seen: set[date] = set()
        for row in records:
            raw_dt = row.get("datetime")
            if raw_dt is None:
                continue
            day = _parse_trade_date(raw_dt)
            if not start <= day <= end:
                continue
            if day in seen:
                raise ValueError(f"duplicate TDX bar date: {day}")
            seen.add(day)
            final = is_final_date(day, fetched_at)
            available_at = (
                datetime(day.year, day.month, day.day, 16, 0, tzinfo=SHANGHAI)
                if final
                else None
            )
            result.append(
                DailyBar(
                    source="tdx",
                    sector_type=sector_type,
                    sector_id=sector_id,
                    sector_name=sector_name,
                    trade_date=day,
                    open=as_float(row.get("open")),
                    high=as_float(row.get("high")),
                    low=as_float(row.get("low")),
                    close=as_float(row.get("close")),
                    pct_change=None,
                    pct_method=None,
                    volume=as_float(row.get("vol")),
                    amount=as_float(row.get("amount")),
                    fetched_at=fetched_at,
                    available_at=available_at,
                    status="final" if final else "incomplete",
                )
            )
        return sorted(result, key=lambda bar: bar.trade_date)

    def fetch_snapshot(self, sector_type: SectorType) -> list[Snapshot]:
        sector_type = validate_sector_type(sector_type)
        records = self._fetch_board_records(sector_type, use_cache=True)
        fetched_at = self._now()
        snapshots: list[Snapshot] = []
        for row in records:
            code = str(row.get("code", "")).strip()
            name = str(row.get("name", "")).strip()
            price = as_float(row.get("price"))
            pre_close = as_float(row.get("pre_close"))
            if price is not None and pre_close is not None and pre_close > 0:
                pct: float | None = 100.0 * (price / pre_close - 1.0)
            else:
                pct = as_float(row.get("change_pct"))
            snapshots.append(
                Snapshot(
                    source="tdx",
                    sector_type=sector_type,
                    sector_id=code,
                    sector_name=name,
                    trade_date=fetched_at.date(),
                    quote_at=fetched_at,
                    fetched_at=fetched_at,
                    pct_change=pct,
                    amount=as_float(row.get("amount")),
                    status="realtime",
                )
            )
        return snapshots

    def fetch_intraday_bars(
        self,
        sector_type: SectorType,
        *,
        target_date: date,
        count: int = 2,
    ) -> tuple[dict[str, str], dict[str, dict[date, dict[str, Any]]], dict[str, Any]]:
        """Fetch minimal in-progress bars (default count=2) for in-memory intraday overlay.

        Never writes to DuckDB or disk. Returns (catalog_map, bars_by_code, stats).
        """
        sector_type = validate_sector_type(sector_type)
        if count < 1:
            raise ValueError("count must be positive")
        records = self._fetch_board_records(sector_type, use_cache=False)
        meta = self._catalog_meta[sector_type]
        catalog_map = {code: name for code, (name, _) in meta.items()}
        pre_close_by_code: dict[str, float | None] = {}
        for row in records:
            code = str(row.get("code", "")).strip()
            pre_val = as_float(row.get("pre_close"))
            pre_close_by_code[code] = pre_val if pre_val is not None and pre_val > 0 else None

        from easy_tdx import Adjust, Period

        bars_by_code: dict[str, dict[date, dict[str, Any]]] = {}
        successful = 0
        failed = 0
        duplicate_date_sectors = 0
        invalid_ohlc_sectors = 0
        missing_price_sectors = 0
        failures: list[str] = []

        for code, (name, market) in meta.items():
            try:
                frame = self._call_with_reconnect(
                    "stock_kline",
                    lambda c: c.get_stock_kline,
                    market=market,
                    code=code,
                    period=Period.DAILY,
                    count=count,
                    adjust=Adjust.NONE,
                )
                bar_rows = _records_from_frame(frame)
                by_day: dict[date, dict[str, Any]] = {}
                has_dup = False
                has_invalid = False
                has_missing = False
                for row in bar_rows:
                    raw_dt = row.get("datetime")
                    if raw_dt is None:
                        continue
                    day = _parse_trade_date(raw_dt)
                    if day in by_day:
                        has_dup = True
                        continue
                    o = as_float(row.get("open"))
                    h = as_float(row.get("high"))
                    l = as_float(row.get("low"))
                    c = as_float(row.get("close"))
                    if any(v is None for v in (o, h, l, c)):
                        has_missing = True
                    elif (
                        any(v <= 0 for v in (o, h, l, c))
                        or h < l
                        or not (l <= o <= h)
                        or not (l <= c <= h)
                    ):
                        has_invalid = True
                    vol = as_float(row.get("vol"))
                    amt = as_float(row.get("amount"))
                    by_day[day] = {
                        "datetime": day.isoformat(),
                        "open": o,
                        "high": h,
                        "low": l,
                        "close": c,
                        "vol": vol,
                        "amount": amt if amt is not None and math.isfinite(amt) and amt >= 0 else None,
                        "pre_close": pre_close_by_code.get(code),
                    }
                if has_dup:
                    duplicate_date_sectors += 1
                if has_invalid:
                    invalid_ohlc_sectors += 1
                if has_missing:
                    missing_price_sectors += 1
                bars_by_code[code] = by_day
                successful += 1
            except Exception as exc:
                failed += 1
                failures.append(f"{code}({name}): {type(exc).__name__}: {exc}")

        expected = len(meta)
        stats = {
            "catalog_count": expected,
            "duplicate_codes": [],
            "requested": expected,
            "successful": successful,
            "failed": failed,
            "coverage": (successful / expected) if expected else 0.0,
            "bars_with_duplicate_dates": duplicate_date_sectors,
            "bars_with_invalid_ohlc": invalid_ohlc_sectors,
            "bars_with_missing_prices": missing_price_sectors,
            "failures": failures[:10],
            "target_date": target_date.isoformat(),
            "pre_close_by_code": pre_close_by_code,
        }
        return catalog_map, bars_by_code, stats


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
