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
from .tdx import TdxLiveProvider


def get_provider(
    source: str, interval: float = 0.0, retries: int = 3
) -> SectorProvider:
    """Build a live provider for the requested source."""
    if source == "tdx":
        return TdxLiveProvider(request_interval=interval, max_retries=retries)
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
    "TdxLiveProvider",
    "UnsupportedCapability",
]
