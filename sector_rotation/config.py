import os
from dataclasses import dataclass
from pathlib import Path

@dataclass(frozen=True)
class Config:
    db_path: str = os.getenv('SECTOR_DB_PATH', 'data/sector_rotation.duckdb')
    coverage_threshold: float = float(os.getenv('SECTOR_COVERAGE_THRESHOLD', '0.95'))
    interval: float = float(os.getenv('SECTOR_REQUEST_INTERVAL', '1'))
    retries: int = int(os.getenv('SECTOR_REQUEST_RETRIES', '3'))
    timezone: str = 'Asia/Shanghai'

    def prepare(self):
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
