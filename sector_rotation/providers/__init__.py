"""Market-data providers for sector rotation."""

from .base import (
    DailyBar,
    ProviderError,
    RateLimited,
    Sector,
    SectorMember,
    SectorProvider,
    Snapshot,
    UnsupportedCapability,
)
def get_provider(
    source: str, interval: float = 1.0, retries: int = 3
) -> SectorProvider:
    """Build a live provider once its P0 data contract has been verified."""
    if source == "tdx":
        raise UnsupportedCapability(
            "TDX 正式数据源尚未通过 P0：稳定 ID、单位和收盘语义验证完成前，"
            "仅支持离线 fixture 与 P0 探测"
        )
    raise ValueError(f"unsupported provider source: {source}")

__all__ = [
    "DailyBar",
    "get_provider",
    "ProviderError",
    "RateLimited",
    "Sector",
    "SectorMember",
    "SectorProvider",
    "Snapshot",
    "UnsupportedCapability",
]
