from __future__ import annotations

from datetime import date

from sector_rotation.services.stock_selector import StockDailyBar


def make_path_c_series(
    code: str,
    days: list[date],
    *,
    surge_days: int = 16,
    pullback_days: int = 4,
    surge_return: float = 0.20,
    pullback_closes: list[float] | None = None,
    base_volume: float = 1_000_000.0,
    surge_volume: float = 1_800_000.0,
    pullback_volume: float = 720_000.0,
) -> list[StockDailyBar]:
    """Build a deterministic pure-C series reusable by watch/resonance tests."""
    t_idx = len(days) - 1
    peak_idx = t_idx - pullback_days
    base_idx = peak_idx - surge_days
    base_price = 10.0
    peak_price = base_price * (1.0 + surge_return)
    closes = pullback_closes or [11.70, 11.72, 11.74, 11.80]
    if len(closes) != pullback_days:
        raise ValueError("pullback_closes length must equal pullback_days")

    bars: list[StockDailyBar] = []
    previous = 10.25
    for idx, day in enumerate(days):
        if idx < base_idx:
            close = 10.25
            volume = base_volume
        elif idx == base_idx:
            close = base_price
            volume = base_volume
        elif idx <= peak_idx:
            step = idx - base_idx
            close = base_price + (peak_price - base_price) * step / surge_days
            volume = 2_000_000.0 if idx == peak_idx else surge_volume
        else:
            close = closes[idx - peak_idx - 1]
            volume = pullback_volume
        open_price = previous
        high = max(open_price, close) * 1.005
        low = min(open_price, close) * 0.995
        average_price = (open_price + high + low + close) / 4.0
        bars.append(
            StockDailyBar(
                stock_code=code,
                trade_date=day,
                open=open_price,
                high=high,
                low=low,
                close=close,
                pre_close=previous,
                volume=volume,
                amount=volume * average_price,
                pct_change=close / previous - 1.0,
                stock_name=f"测试{code}",
                market=0,
                is_st=False,
                is_suspended=False,
                qfq_open=open_price,
                qfq_high=high,
                qfq_low=low,
                qfq_close=close,
                adj_factor=1.0,
            )
        )
        previous = close
    return bars
