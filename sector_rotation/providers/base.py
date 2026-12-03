"""Provider contracts and shared retry/normalization helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime
import random
import time
from typing import Any, Callable, Literal, TypeVar

SectorType = Literal["concept", "industry"]
T = TypeVar("T")


class ProviderError(RuntimeError):
    """A provider request or response could not be processed."""


class UnsupportedCapability(ProviderError):
    """The upstream source does not expose this capability."""


class RateLimited(ProviderError):
    """The upstream rejected the request; the current batch must stop."""

    stop_batch = True


@dataclass(frozen=True)
class Sector:
    source: str
    sector_type: SectorType
    sector_id: str
    sector_name: str
    mapping_quality: Literal["stable_id", "name_only"] = "stable_id"


@dataclass(frozen=True)
class DailyBar:
    source: str
    sector_type: SectorType
    sector_id: str
    sector_name: str
    trade_date: date
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    pct_change: float | None
    pct_method: Literal["reported", "calculated"] | None
    volume: float | None
    amount: float | None
    fetched_at: datetime
    available_at: datetime | None
    status: Literal["final", "incomplete", "quarantined"]


@dataclass(frozen=True)
class Snapshot:
    source: str
    sector_type: SectorType
    sector_id: str
    sector_name: str
    trade_date: date
    quote_at: datetime | None
    fetched_at: datetime
    pct_change: float | None
    amount: float | None
    status: Literal["realtime", "incomplete"]


@dataclass(frozen=True)
class SectorMember:
    source: str
    sector_type: SectorType
    sector_id: str
    stock_code: str
    observed_at: datetime


class SectorProvider(ABC):
    source: str

    def __init__(
        self,
        *,
        request_interval: float = 1.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if request_interval < 0 or max_retries < 1 or backoff_base < 0:
            raise ValueError("invalid retry policy")
        self.request_interval = request_interval
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self._sleep = sleep
        self._last_request_at: float | None = None

    @abstractmethod
    def list_sectors(self, sector_type: SectorType) -> list[Sector]: ...

    @abstractmethod
    def fetch_daily(
        self, sector_type: SectorType, sector_id: str, start: date, end: date
    ) -> list[DailyBar]: ...

    def fetch_snapshot(self, sector_type: SectorType) -> list[Snapshot]:
        raise UnsupportedCapability(f"{self.source} does not provide snapshots")

    def fetch_members(
        self, sector_type: SectorType, sector_id: str
    ) -> list[SectorMember]:
        raise UnsupportedCapability(f"{self.source} does not provide members")

    def _call(self, operation: str, function: Callable[..., T], **kwargs: Any) -> T:
        """Call one upstream operation with serialized requests and bounded retry."""
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            if self._last_request_at is not None:
                remaining = self.request_interval - (time.monotonic() - self._last_request_at)
                if remaining > 0:
                    self._sleep(remaining)
            try:
                result = function(**kwargs)
                self._last_request_at = time.monotonic()
                return result
            except Exception as exc:
                self._last_request_at = time.monotonic()
                if _is_rate_limit(exc):
                    raise RateLimited(f"{self.source}.{operation}: {exc}") from exc
                last_error = exc
                if attempt + 1 < self.max_retries:
                    jitter = random.uniform(0, self.backoff_base * 0.25)
                    self._sleep(self.backoff_base * (2**attempt) + jitter)
        raise ProviderError(f"{self.source}.{operation} failed after {self.max_retries} attempts: {last_error}") from last_error


def _is_rate_limit(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if getattr(response, "status_code", None) == 429:
        return True
    text = str(exc).lower()
    return any(marker in text for marker in ("429", "too many requests", "访问过于频繁", "封禁"))


def as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def validate_sector_type(value: str) -> SectorType:
    if value not in ("concept", "industry"):
        raise ValueError("sector_type must be 'concept' or 'industry'")
    return value  # type: ignore[return-value]
