"""TDX-only P0 probe entry point.

The production provider remains gated; this module only captures evidence through
the existing bounded easy-tdx benchmark.
"""

from __future__ import annotations

from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo


def probe(source: str, *, output_dir: str | Path | None = None) -> dict:
    if source != "tdx":
        raise ValueError("source must be 'tdx'")
    from sector_rotation.benchmarks.tdx_p0_probe import probe as run_tdx_probe

    target = Path(output_dir) if output_dir is not None else Path(
        "reports", f"tdx-p0-{datetime.now(ZoneInfo('Asia/Shanghai')):%Y%m%d-%H%M%S}"
    )
    result = run_tdx_probe(target, ("HY", "GN"))
    print(f"TDX P0 证据已保存到 {target}")
    return result
