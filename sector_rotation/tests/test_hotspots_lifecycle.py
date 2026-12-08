import csv
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sector_rotation.config import Config
from sector_rotation.services.hotspot_validation import run_rolling_validation
from sector_rotation.services.hotspots import (
    build_hotspot_report,
    compare_close_consistency,
    load_tdx_probe_series,
    preserve_close_hotspots_for_intraday,
)
from sector_rotation.services.lifecycle import (
    SectorLifecycle,
    StageObservation,
    confirm_lifecycle,
    summarize_lifecycle_stats,
)
from sector_rotation.services.rotation_report import load_rankings, render_report
from sector_rotation.services.scoring import BenchmarkDaily


TZ = ZoneInfo("Asia/Shanghai")


def _make_calendar(count: int, start: date = date(2026, 9, 1)) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _create_probe_batch(
    raw_dir: Path,
    calendar: list[date],
    *,
    gn_count: int = 25,
    hy_count: int = 22,
    omit_gn_dates: dict[str, set[date]] | None = None,
    price_overrides: dict[tuple[str, str, date], float] | None = None,
    pre_close_date: date | None = None,
) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    omit_gn_dates = omit_gn_dates or {}
    price_overrides = price_overrides or {}

    for kind, count in (("GN", gn_count), ("HY", hy_count)):
        catalog = []
        for idx in range(count):
            code = f"{kind}{idx:03d}"
            name = f"{kind}板块{idx:03d}"
            bars = []
            # Make first 3 sectors consistently strong winners; remaining moderate/flat
            daily_rate = 0.018 - idx * 0.0007
            price = 100.0
            closes_by_day: dict[date, float] = {}
            for day_idx, day in enumerate(calendar):
                if day_idx > 0:
                    # Slight oscillation on non-top sectors so rankings stay crisp
                    step = daily_rate + (0.004 if idx == 0 else 0.0)
                    price = round(price * (1.0 + step), 4)
                override = price_overrides.get((kind, code, day))
                bar_close = override if override is not None else price
                closes_by_day[day] = bar_close
                if kind == "GN" and day in omit_gn_dates.get(code, set()):
                    continue
                bars.append({
                    "datetime": f"{day.isoformat()}T00:00:00",
                    "open": bar_close,
                    "high": bar_close * 1.01,
                    "low": bar_close * 0.99,
                    "close": bar_close,
                    "vol": 10000.0 + idx * 100,
                    "amount": (200000.0 if day_idx >= 30 else 100000.0) * (1 + idx * 0.02),
                })
            (raw_dir / f"bars_{kind}_{code}.json").write_text(
                json.dumps(bars, ensure_ascii=False), encoding="utf-8"
            )
            pre_val = closes_by_day.get(pre_close_date) if pre_close_date else None
            catalog.append({
                "code": code,
                "name": name,
                "pre_close": pre_val if pre_val is not None else closes_by_day[calendar[-1]],
                "price": closes_by_day[calendar[-1]],
            })
        (raw_dir / f"catalog_{kind}.json").write_text(
            json.dumps(catalog, ensure_ascii=False), encoding="utf-8"
        )


def _write_benchmark(
    path: Path,
    calendar: list[date],
    *,
    daily_growth: float = 0.001,
    future_available_after: date | None = None,
) -> list[BenchmarkDaily]:
    rows = []
    bars = []
    close = 3000.0
    for idx, day in enumerate(calendar):
        if idx > 0:
            close = round(close * (1.0 + daily_growth), 4)
        avail_day = day if (future_available_after is None or day <= future_available_after) else (day + timedelta(days=5))
        avail = datetime.combine(avail_day, datetime.min.time(), tzinfo=TZ).replace(hour=16)
        rows.append({
            "trade_date": day.isoformat(),
            "close": close,
            "available_at": avail.isoformat(),
        })
        bars.append(BenchmarkDaily(day, close))
    _write_csv(path, ["trade_date", "close", "available_at"], rows)
    return bars


def _write_breadth(path: Path, calendar: list[date], codes: list[str], *, coverage: float = 0.96) -> None:
    rows = []
    for day in calendar:
        avail = datetime.combine(day, datetime.min.time(), tzinfo=TZ).replace(hour=16)
        for code in codes:
            rows.append({
                "trade_date": day.isoformat(),
                "sector_id": code,
                "rising_member_ratio": 0.85,
                "above_ma10_member_ratio": 0.80,
                "breadth_coverage": coverage,
                "available_at": avail.isoformat(),
            })
    _write_csv(
        path,
        [
            "trade_date",
            "sector_id",
            "rising_member_ratio",
            "above_ma10_member_ratio",
            "breadth_coverage",
            "available_at",
        ],
        rows,
    )


def test_lifecycle_full_transitions_single_day_noise_unknown_and_first_day_active():
    days = _make_calendar(16)
    # 启动 -> 发酵 -> (单日分歧噪声) -> 分歧 -> 重新发酵 -> (未知打断) -> 退潮
    signals = [
        ("普通", True),   # d0
        ("启动", True),   # d1: same-day observation
        ("发酵", True),   # d2: pending 1/2
        ("发酵", True),   # d3: confirmed 发酵 (start d2, dur 2)
        ("分歧", True),   # d4: single-day reverse fluctuation (stays 发酵)
        ("发酵", True),   # d5: stays 发酵, pending cleared
        ("分歧", True),   # d6: pending 1/2
        ("分歧", True),   # d7: confirmed 分歧 (start d6, dur 2)
        ("发酵", True),   # d8: pending 1/2
        ("发酵", True),   # d9: confirmed 重新发酵 (start d8, dur 2)
        ("退潮", True),   # d10: pending 退潮 1/2
        ("未知", False),  # d11: missing/unknown interrupts pending & preserves d10 confirmed 发酵
        ("退潮", True),   # d12: restarted pending 退潮 1/2 (NOT confirmed yet!)
        ("退潮", True),   # d13: confirmed 退潮 (start d12, dur 2)
        ("退潮", True),   # d14: stays 退潮 (dur 3)
        ("未知", True),   # d15: today unknown, shows last confirmed 退潮(d14)
    ]
    observations = [
        StageObservation(day, sig, (f"ev-{idx}",), data_available=avail)
        for idx, (day, (sig, avail)) in enumerate(zip(days, signals))
    ]
    history = confirm_lifecycle(observations, confirmation_days=2)

    assert history[1].confirmed_stage == "启动"
    assert history[1].stage_start_date == days[1]
    assert history[1].duration_trading_days == 1

    assert history[2].confirmed_stage == "启动"  # not yet 2 days
    assert history[3].confirmed_stage == "发酵"
    assert history[3].stage_start_date == days[2]
    assert history[3].duration_trading_days == 2

    # Single-day reverse fluctuation rejected
    assert history[4].confirmed_stage == "发酵"
    assert history[5].confirmed_stage == "发酵"
    assert history[5].duration_trading_days == 4

    # 分歧 confirmed
    assert history[7].confirmed_stage == "分歧"
    assert history[7].stage_start_date == days[6]
    assert history[7].duration_trading_days == 2

    # Re-fermentation after 分歧
    assert history[9].confirmed_stage == "发酵"
    assert history[9].is_refermentation is True
    assert "重新发酵" in history[9].change_reason

    # Unknown interrupts pending 退潮 and preserves last confirmed date
    assert history[11].is_today_unknown is True
    assert history[11].confirmed_stage == "发酵"
    assert history[11].last_confirmed_stage == "发酵"
    assert history[11].last_confirmed_date == days[10]
    assert history[12].confirmed_stage == "发酵"  # restarted from 1/2!
    assert history[13].confirmed_stage == "退潮"
    assert history[13].stage_start_date == days[12]
    assert history[13].duration_trading_days == 2

    assert history[15].is_today_unknown is True
    assert history[15].last_confirmed_stage == "退潮"
    assert history[15].last_confirmed_date == days[14]

    # First day already active marks start unknown (left-censored)
    active_first = confirm_lifecycle(
        [
            StageObservation(days[0], "发酵"),
            StageObservation(days[1], "发酵"),
            StageObservation(days[2], "分歧"),
            StageObservation(days[3], "分歧"),
        ],
        confirmation_days=2,
    )
    assert active_first[0].stage_start_unknown is True
    assert active_first[1].confirmed_stage == "发酵"
    assert active_first[1].stage_start_unknown is True
    assert active_first[1].stage_start_date is None
    assert active_first[1].duration_trading_days is None
    assert active_first[3].confirmed_stage == "分歧"
    assert active_first[3].stage_start_unknown is False
    assert active_first[3].stage_start_date == days[2]
    assert active_first[3].duration_trading_days == 2

    stats = summarize_lifecycle_stats(
        [SectorLifecycle("tdx", "concept", "s1", "样例", tuple(history))]
    )
    assert stats["refermentation_count"] == 1
    assert stats["divergence_recovery"]["recovered_count"] == 1
    assert stats["divergence_recovery"]["recovery_rate"] == 1.0
    assert stats["stage_durations"]["发酵"]["completed_spells"] >= 1


def test_quality_gates_benchmark_gating_and_model_separation(tmp_path):
    calendar = _make_calendar(35)
    raw_dir = tmp_path / "batch_close" / "raw"
    # Omit 3 GN sectors on latest day -> coverage = 22/25 = 88% < 95%, while HY stays 100%
    omit = {f"GN{i:03d}": {calendar[-1]} for i in range(3)}
    _create_probe_batch(raw_dir, calendar, omit_gn_dates=omit)
    bench_csv = tmp_path / "benchmark.csv"
    _write_benchmark(bench_csv, calendar, daily_growth=0.001)
    known_at = datetime.combine(calendar[-1], datetime.min.time(), tzinfo=TZ).replace(hour=17)

    # 1. Missing benchmark -> basic_observation, 0 confirmed candidates, no light/full scores
    basic_report = build_hotspot_report(
        raw_dir, calendar, as_of=calendar[-1], report_status="close", known_at=known_at
    )
    assert basic_report["groups"]["GN"]["mode"] == "insufficient_data"
    assert basic_report["groups"]["GN"]["quality_gate"]["expected_count"] == 25
    assert basic_report["groups"]["GN"]["quality_gate"]["valid_count"] == 22
    assert basic_report["groups"]["HY"]["mode"] == "basic_observation"
    assert basic_report["groups"]["HY"]["confirmed_candidate_count"] == 0
    assert basic_report["groups"]["HY"]["models"]["light_v1"]["enabled"] is False
    assert basic_report["groups"]["HY"]["models"]["full_v1"]["enabled"] is False
    assert basic_report["groups"]["HY"]["basic_observation"]["rows"]

    # 2. With benchmark, no breadth -> light_v1 enabled, full_v1 disabled
    raw_full = tmp_path / "batch_complete" / "raw"
    _create_probe_batch(raw_full, calendar)
    scored_report = build_hotspot_report(
        raw_full,
        calendar,
        as_of=calendar[-1],
        report_status="close",
        benchmark_path=bench_csv,
        benchmark_name="CSI-TEST",
        known_at=known_at,
    )
    assert scored_report["replay_label"] == "当前目录回放"
    assert scored_report["research_status"] == "研究观察"
    gn_light = scored_report["groups"]["GN"]["models"]["light_v1"]
    assert gn_light["enabled"] is True
    assert gn_light["confirmed_count"] > 0
    assert scored_report["groups"]["GN"]["models"]["full_v1"]["enabled"] is False

    # 3. Positive excess return is an independent filter even when RS >= 70
    strong_bench_csv = tmp_path / "strong_benchmark.csv"
    _write_benchmark(strong_bench_csv, calendar, daily_growth=0.05)  # beats every sector
    neg_excess_report = build_hotspot_report(
        raw_full,
        calendar,
        as_of=calendar[-1],
        report_status="close",
        benchmark_path=strong_bench_csv,
        benchmark_name="SUPER-BENCH",
        known_at=known_at,
    )
    assert neg_excess_report["groups"]["GN"]["models"]["light_v1"]["confirmed_count"] == 0

    # 4. Enable full_v1 separately when breadth + amount_verified=True
    breadth_csv = tmp_path / "breadth.csv"
    all_codes = [f"GN{i:03d}" for i in range(25)] + [f"HY{i:03d}" for i in range(22)]
    _write_breadth(breadth_csv, calendar, all_codes)
    cfg = Config(amount_verified=True)
    both_models = build_hotspot_report(
        raw_full,
        calendar,
        as_of=calendar[-1],
        report_status="close",
        config=cfg,
        benchmark_path=bench_csv,
        benchmark_name="CSI-TEST",
        breadth_path=breadth_csv,
        known_at=known_at,
    )
    assert both_models["groups"]["GN"]["models"]["light_v1"]["enabled"] is True
    assert both_models["groups"]["GN"]["models"]["full_v1"]["enabled"] is True
    assert all(
        row["model_version"] == "full_v1"
        for row in both_models["groups"]["GN"]["models"]["full_v1"]["confirmed_candidates"]
    )

    # 5. Unconfirmed close (known_at before 16:00 on as_of) marks insufficient_data
    early_known = datetime.combine(calendar[-1], datetime.min.time(), tzinfo=TZ).replace(hour=14, minute=30)
    unconfirmed = build_hotspot_report(
        raw_full, calendar, as_of=calendar[-1], report_status="close", known_at=early_known
    )
    assert unconfirmed["groups"]["GN"]["mode"] == "insufficient_data"
    assert any("收盘口径" in msg for msg in unconfirmed["groups"]["GN"]["quality_gate"]["issues"])


def test_cutoff_no_lookahead_and_determinism(tmp_path):
    calendar = _make_calendar(42)
    cutoff = calendar[34]
    raw_early = tmp_path / "early" / "raw"
    raw_extended = tmp_path / "extended" / "raw"

    _create_probe_batch(raw_early, calendar[:35])
    # Mutate prices strictly AFTER cutoff in raw_extended
    overrides = {
        ("GN", "GN000", day): 9999.0 for day in calendar[35:]
    }
    _create_probe_batch(raw_extended, calendar, price_overrides=overrides)

    bench_early = tmp_path / "bench_early.csv"
    bench_extended = tmp_path / "bench_extended.csv"
    _write_benchmark(bench_early, calendar[:35])
    _write_benchmark(bench_extended, calendar, future_available_after=cutoff)

    known_at = datetime.combine(cutoff, datetime.min.time(), tzinfo=TZ).replace(hour=17)
    breadth_early = tmp_path / "breadth_early.csv"
    breadth_extended = tmp_path / "breadth_extended.csv"
    all_codes = [f"GN{i:03d}" for i in range(25)] + [f"HY{i:03d}" for i in range(22)]
    _write_breadth(breadth_early, calendar[:35], all_codes)
    # Append future breadth rows (dates after cutoff + late-arriving revision on cutoff after known_at)
    early_rows = list(csv.DictReader(breadth_early.open(encoding="utf-8")))
    extended_rows = list(early_rows)
    for future_day in calendar[35:]:
        avail = datetime.combine(future_day, datetime.min.time(), tzinfo=TZ).replace(hour=16).isoformat()
        for code in all_codes:
            extended_rows.append({
                "trade_date": future_day.isoformat(),
                "sector_id": code,
                "rising_member_ratio": 0.1,
                "above_ma10_member_ratio": 0.1,
                "breadth_coverage": 0.99,
                "available_at": avail,
            })
    _write_csv(
        breadth_extended,
        [
            "trade_date",
            "sector_id",
            "rising_member_ratio",
            "above_ma10_member_ratio",
            "breadth_coverage",
            "available_at",
        ],
        extended_rows,
    )

    cfg = Config(amount_verified=True)
    r1 = build_hotspot_report(
        raw_early, calendar[:35], as_of=cutoff, config=cfg,
        benchmark_path=bench_early, breadth_path=breadth_early, known_at=known_at,
    )
    r2 = build_hotspot_report(
        raw_extended, calendar, as_of=cutoff, config=cfg,
        benchmark_path=bench_extended, breadth_path=breadth_extended, known_at=known_at,
    )
    r3 = build_hotspot_report(
        raw_early, calendar[:35], as_of=cutoff, config=cfg,
        benchmark_path=bench_early, breadth_path=breadth_early, known_at=known_at,
    )

    # Exact reproducibility and zero lookahead for bars, benchmark, and breadth
    assert r1["groups"] == r2["groups"]
    assert r1["groups"] == r3["groups"]
    assert r1["catalog_fingerprint"] == r2["catalog_fingerprint"]


def test_same_source_check_and_intraday_isolation(tmp_path):
    calendar = _make_calendar(36)
    close_day = calendar[-2]
    intraday_day = calendar[-1]
    raw_close = tmp_path / "close_batch" / "raw"
    raw_intraday = tmp_path / "intraday_batch" / "raw"
    _create_probe_batch(raw_close, calendar[:-1])
    _create_probe_batch(raw_intraday, calendar, pre_close_date=close_day)

    check = compare_close_consistency(raw_close, raw_intraday, close_day)
    assert check["check_type"] == "same_source_check"
    assert "同源检查" in check["disclosure"]
    assert check["groups"]["GN"]["vs_next_historical_bar"]["mismatched"] == 0
    assert check["groups"]["GN"]["vs_next_catalog_pre_close"]["mismatched"] == 0

    bench_csv = tmp_path / "bench.csv"
    _write_benchmark(bench_csv, calendar)
    close_known = datetime.combine(close_day, datetime.min.time(), tzinfo=TZ).replace(hour=17)
    close_payload = build_hotspot_report(
        raw_close, calendar[:-1], as_of=close_day, report_status="close",
        benchmark_path=bench_csv, known_at=close_known,
    )
    intraday_payload = preserve_close_hotspots_for_intraday(
        close_payload,
        intraday_date=intraday_day,
        intraday_raw_dir=raw_intraday,
        same_source_check=check,
    )
    assert intraday_payload["report_status"] == "intraday"
    assert intraday_payload["trade_date"] == close_day.isoformat()
    assert intraday_payload["intraday_date"] == intraday_day.isoformat()
    assert intraday_payload["groups"] == close_payload["groups"]
    assert intraday_payload["same_source_check"]["check_type"] == "same_source_check"


def test_rolling_validation_matched_comparison_and_research_gate(tmp_path):
    calendar = _make_calendar(55)
    raw_dir = tmp_path / "val_batch" / "raw"
    _create_probe_batch(raw_dir, calendar)
    bench_csv = tmp_path / "bench.csv"
    bench = _write_benchmark(bench_csv, calendar, daily_growth=0.001)

    cal, _, series_by_type, _ = load_tdx_probe_series(raw_dir, calendar, as_of=calendar[-1])
    result = run_rolling_validation(
        series_by_type,
        bench,
        cal,
        config=Config(validation_min_samples=5),
        model_version="light_v1",
        is_point_in_time_catalog=False,
    )

    assert result["replay_label"] == "当前目录回放"
    gn = result["groups"]["GN"]
    assert gn["calibration"]["candidates"]["sample_count"] == gn["calibration"]["same_day_top_baseline"]["sample_count"]
    assert gn["validation"]["candidates"]["sample_count"] == gn["validation"]["same_day_top_baseline"]["sample_count"]
    assert gn["validation"]["candidates"]["sample_count"] > 0
    for h in ("3d", "5d", "10d"):
        assert h in gn["validation"]["candidates"]["horizons"]
    # Current catalog replay must stay research_only even if metrics look good
    assert gn["promotion"]["status"] == "research_only"
    assert gn["promotion"]["label"] == "研究观察"
    assert "stage_durations" in gn["stage_stats"]
    assert "divergence_recovery" in gn["stage_stats"]


def test_real_tdx_batches_close_and_intraday_consistency():
    repo_root = Path(__file__).resolve().parents[2]
    close_raw = repo_root / "reports" / "tdx-report-20261207-close" / "raw"
    intraday_raw = repo_root / "reports" / "tdx-report-20261208-102739-844564" / "raw"
    if not close_raw.is_dir() or not intraday_raw.is_dir():
        pytest.skip("real TDX batches not present in workspace")

    sample_bars = json.loads((intraday_raw / "bars_HY_881364.json").read_text(encoding="utf-8"))
    close_bars = json.loads((close_raw / "bars_HY_881364.json").read_text(encoding="utf-8"))
    trading_days = sorted({
        date.fromisoformat(bar["datetime"][:10])
        for bar in (*close_bars, *sample_bars)
    })
    close_day = date(2026, 12, 7)
    intraday_day = date(2026, 12, 8)

    same_source = compare_close_consistency(close_raw, intraday_raw, close_day)
    assert same_source["check_type"] == "same_source_check"
    assert same_source["groups"]["GN"]["expected_count"] == 269
    assert same_source["groups"]["HY"]["expected_count"] == 128

    # 1. Close batch reproducible check (benchmark-free basic observation)
    close_a = build_hotspot_report(
        close_raw, trading_days, as_of=close_day, report_status="close",
        same_source_check=same_source,
    )
    close_b = build_hotspot_report(
        close_raw, trading_days, as_of=close_day, report_status="close",
        same_source_check=same_source,
    )
    assert close_a == close_b
    assert close_a["trade_date"] == "2026-12-07"
    assert close_a["groups"]["GN"]["quality_gate"]["passed"] is True
    assert close_a["groups"]["HY"]["quality_gate"]["passed"] is True
    assert close_a["groups"]["GN"]["mode"] == "basic_observation"
    assert close_a["groups"]["GN"]["confirmed_candidate_count"] == 0

    # 2. Intraday batch isolation check (2026-12-08 excluded from close analysis)
    intraday_direct = build_hotspot_report(
        intraday_raw, trading_days, as_of=intraday_day, report_status="intraday",
        same_source_check=same_source,
    )
    assert intraday_direct["trade_date"] == "2026-12-07"
    assert intraday_direct["intraday_date"] == "2026-12-08"
    assert "2026-12-08" not in intraday_direct["groups"]["GN"]["lifecycle_dates"]

    # 3. HTML & JSON consistency on both batches
    dates, rankings, coverage = load_rankings(
        close_raw, trading_days, as_of=close_day, include_as_of=True
    )
    html_close = render_report(
        dates, rankings, coverage,
        generated_at=datetime(2026, 12, 7, 17, 10, tzinfo=TZ),
        source_note=str(close_raw),
        report_status="close",
        hotspots=close_a,
    )
    assert "收盘热点与生命周期" in html_close
    assert html_close.count('class="hs-table"') == 2
    assert "基础观察" in html_close
    assert "同源检查" in html_close
    assert close_a["catalog_fingerprint"][:12] in html_close
    gn_unified = close_a["groups"]["GN"]["unified_rows"]
    assert len(gn_unified) == len({row["sector_id"] for row in gn_unified})
    first_gn = gn_unified[0]
    assert first_gn["sector_id"] in html_close and first_gn["sector_name"] in html_close
