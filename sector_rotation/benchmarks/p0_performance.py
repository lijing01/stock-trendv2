"""P0 offline benchmark: isolated synthetic DuckDB, no network or browser."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import platform
import statistics
import tempfile
import time

from sector_rotation.storage.repository import SectorRepository
from sector_rotation.ui import prepare_rotation_grid


def main():
    with tempfile.TemporaryDirectory(prefix="sector-rotation-benchmark-") as directory:
        repo = SectorRepository(Path(directory) / "benchmark.duckdb")
        try:
            day = date(2024, 1, 1)
            dates = []
            while len(dates) < 250:
                if day.weekday() < 5:
                    dates.append(day)
                day += timedelta(days=1)
            now = datetime.now(timezone.utc)
            rows = [("synthetic", "concept", f"S{i:03}", d, f"板块{i}", 10., 10., 10., 10.,
                     float((i * 17 + j) % 201 - 100) / 10, "reported", 1., 1., now, now, "final")
                    for j, d in enumerate(dates) for i in range(300)]
            repo.db.executemany("INSERT INTO sector_daily VALUES (" + ",".join(["?"] * 16) + ")", rows)
            samples = []
            for _ in range(21):
                start = time.perf_counter()
                result = repo.rank("synthetic", "concept", dates[0], dates[-1], 20)
                prepare_rotation_grid(result, 20)
                samples.append(time.perf_counter() - start)
            # First iteration is cold; report it separately and use the next 20 as warm samples.
            warm = sorted(samples[1:])
            p95 = warm[18]  # nearest-rank p95, n=20
            print(f"machine={platform.platform()} processor={platform.processor()} python={platform.python_version()}")
            print(f"300 sectors x 250 dates; cold={samples[0]:.3f}s; warm n=20 median={statistics.median(warm):.3f}s p95={p95:.3f}s")
            if p95 > 2:
                raise SystemExit("P95 exceeds 2 seconds")
        finally:
            repo.close()


if __name__ == "__main__":
    main()
