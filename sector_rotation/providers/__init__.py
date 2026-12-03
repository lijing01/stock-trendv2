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
from .em import EastMoneyProvider
from .ths import ThsProvider


def get_provider(
    source: str, interval: float = 1.0, retries: int = 3
) -> SectorProvider:
    """Build a configured provider from its storage/source identifier."""
    kwargs = {"request_interval": interval, "max_retries": retries}
    if source == "ths":
        return ThsProvider(**kwargs)
    if source == "em":
        return EastMoneyProvider(**kwargs)
    raise ValueError(f"unsupported provider source: {source}")

__all__ = [
    "DailyBar",
    "EastMoneyProvider",
    "get_provider",
    "ProviderError",
    "RateLimited",
    "Sector",
    "SectorMember",
    "SectorProvider",
    "Snapshot",
    "ThsProvider",
    "UnsupportedCapability",
]
