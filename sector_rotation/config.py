import os
from dataclasses import dataclass
from pathlib import Path

def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    db_path: str = os.getenv('SECTOR_DB_PATH', 'data/sector_rotation.duckdb')
    coverage_threshold: float = float(os.getenv('SECTOR_COVERAGE_THRESHOLD', '0.95'))
    interval: float = float(os.getenv('SECTOR_REQUEST_INTERVAL', '1'))
    retries: int = int(os.getenv('SECTOR_REQUEST_RETRIES', '3'))
    timezone: str = 'Asia/Shanghai'
    benchmark_csv: str | None = os.getenv('SECTOR_BENCHMARK_CSV') or None
    benchmark_name: str = os.getenv('SECTOR_BENCHMARK_NAME', 'configured_benchmark')
    breadth_csv: str | None = os.getenv('SECTOR_BREADTH_CSV') or None
    amount_verified: bool = _env_bool('SECTOR_AMOUNT_VERIFIED', False)
    breadth_coverage_threshold: float = float(os.getenv('SECTOR_BREADTH_COVERAGE_THRESHOLD', '0.90'))
    candidate_min_persistence_count: int = int(os.getenv('SECTOR_CANDIDATE_MIN_PERSISTENCE', '2'))
    candidate_min_rs_score: float = float(os.getenv('SECTOR_CANDIDATE_MIN_RS', '70.0'))
    candidate_require_positive_excess: bool = _env_bool('SECTOR_CANDIDATE_POSITIVE_EXCESS', True)
    candidate_top_n: int = int(os.getenv('SECTOR_CANDIDATE_TOP_N', '20'))
    lifecycle_confirmation_days: int = int(os.getenv('SECTOR_LIFECYCLE_CONFIRM_DAYS', '2'))
    lifecycle_history_days: int = int(os.getenv('SECTOR_LIFECYCLE_HISTORY_DAYS', '20'))
    validation_min_samples: int = int(os.getenv('SECTOR_VALIDATION_MIN_SAMPLES', '20'))

    def prepare(self):
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    def hotspot_parameters(self) -> dict:
        return {
            "coverage_threshold": self.coverage_threshold,
            "breadth_coverage_threshold": self.breadth_coverage_threshold,
            "amount_verified": self.amount_verified,
            "candidate_min_persistence_count": self.candidate_min_persistence_count,
            "candidate_min_rs_score": self.candidate_min_rs_score,
            "candidate_require_positive_excess": self.candidate_require_positive_excess,
            "candidate_top_n": self.candidate_top_n,
            "lifecycle_confirmation_days": self.lifecycle_confirmation_days,
            "lifecycle_history_days": self.lifecycle_history_days,
            "validation_min_samples": self.validation_min_samples,
            "defaults_status": "research_unverified_defaults",
        }
