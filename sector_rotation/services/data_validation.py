"""Automatic per-run data health validation (pass / warn / block) for sector & stock pipelines."""

from __future__ import annotations

from datetime import date, datetime
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..config import Config
from .breadth import SectorBreadth, StockDailyBar, enrich_stock_bar
from .calendar import SHANGHAI
from .scoring import SectorSeries


STATUS_SEVERITY = {"pass": 0, "warn": 1, "block": 2}
TYPE_LABELS = {"GN": "概念板块", "HY": "行业板块"}


def _merge_status(*statuses: str) -> str:
    best = "pass"
    for st in statuses:
        if STATUS_SEVERITY.get(st, 0) > STATUS_SEVERITY[best]:
            best = st
    return best


def _finite(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _pearson_corr(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    if n < 2 or n != len(ys):
        return None
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    var_x = sum((x - mean_x) ** 2 for x in xs)
    var_y = sum((y - mean_y) ** 2 for y in ys)
    if var_x <= 1e-18 or var_y <= 1e-18:
        return None
    return cov / math.sqrt(var_x * var_y)


def _load_catalog_map(raw_dir: Path, type_name: str) -> dict[str, str] | None:
    path = raw_dir / f"catalog_{type_name}.json"
    if not path.is_file():
        return None
    records = json.loads(path.read_text(encoding="utf-8"))
    result: dict[str, str] = {}
    for row in records:
        code = str(row.get("code", "")).strip()
        name = str(row.get("name", "")).strip()
        if code:
            result[code] = name or code
    return result


def validate_members_sync_result(
    summary: Mapping[str, Any],
    breadth_by_type: Mapping[str, Sequence[SectorBreadth]] | None = None,
    *,
    config: Config | None = None,
) -> dict[str, Any]:
    """Validate PIT members & constituent stock sync completeness before writing DuckDB."""
    cfg = config or Config()
    warnings: list[str] = []
    errors: list[str] = []
    status = "pass"

    types_info = summary.get("types") or {}
    per_type_metrics: dict[str, dict[str, Any]] = {}
    if not types_info:
        status = _merge_status(status, "block")
        errors.append("members-sync 缺少板块成分股抓取汇总（types 为空）")
    else:
        for sector_type, info in types_info.items():
            catalog_count = int(info.get("catalog_count") or 0)
            non_empty = int(
                info.get("sectors_non_empty")
                if info.get("sectors_non_empty") is not None
                else (info.get("sectors_succeeded") or 0)
            )
            failed = int(info.get("sectors_failed") or 0)
            rate = (non_empty / catalog_count) if catalog_count > 0 else 0.0
            per_type_metrics[sector_type] = {
                "catalog_count": catalog_count,
                "sectors_non_empty": non_empty,
                "sectors_failed": failed,
                "sector_success_rate": round(rate, 4),
            }
            if catalog_count == 0 or rate < cfg.validation_min_member_sector_rate:
                status = _merge_status(status, "block")
                errors.append(
                    f"{sector_type} 有效非空成分股板块占比 {non_empty}/{catalog_count} ({rate:.1%}) "
                    f"低于阻断阈值 {cfg.validation_min_member_sector_rate:.0%}"
                )
            elif rate < 1.0 or failed > 0:
                status = _merge_status(status, "warn")
                warnings.append(
                    f"{sector_type} 存在 {catalog_count - non_empty} 个板块成分股缺失或失败（成功率 {rate:.1%}）"
                )

    stocks_req = int(summary.get("stocks_requested") or 0)
    stocks_ok = int(summary.get("stocks_succeeded") or 0)
    stocks_failed = int(summary.get("stocks_failed") or 0)
    stock_rate = (stocks_ok / stocks_req) if stocks_req > 0 else 0.0
    if stocks_req <= 0 or stock_rate < cfg.validation_min_stock_sync_rate:
        status = _merge_status(status, "block")
        errors.append(
            f"成分股日线拉取成功率 {stocks_ok}/{stocks_req} ({stock_rate:.1%}) "
            f"低于阻断阈值 {cfg.validation_min_stock_sync_rate:.0%}"
        )
    elif stock_rate < 1.0 or stocks_failed > 0:
        status = _merge_status(status, "warn")
        warnings.append(
            f"成分股日线有 {stocks_req - stocks_ok} 只拉取失败（成功率 {stock_rate:.1%}）"
        )

    total_breadth = 0
    valid_breadth = 0
    if breadth_by_type is not None:
        for items in breadth_by_type.values():
            for item in items:
                total_breadth += 1
                cov = (
                    item.breadth_coverage
                    if isinstance(item, SectorBreadth)
                    else _finite(item.get("breadth_coverage"))
                )
                if cov is not None and cov >= cfg.breadth_coverage_threshold:
                    valid_breadth += 1
        breadth_valid_rate = (valid_breadth / total_breadth) if total_breadth > 0 else 0.0
        if total_breadth == 0 or breadth_valid_rate < cfg.validation_min_breadth_valid_rate:
            status = _merge_status(status, "block")
            errors.append(
                f"有效广度板块占比 {valid_breadth}/{total_breadth} ({breadth_valid_rate:.1%}) "
                f"低于阻断阈值 {cfg.validation_min_breadth_valid_rate:.0%}"
            )
        elif breadth_valid_rate < 1.0:
            status = _merge_status(status, "warn")
            warnings.append(
                f"有 {total_breadth - valid_breadth} 个板块广度覆盖率低于 {cfg.breadth_coverage_threshold:.0%}"
            )
    else:
        breadth_valid_rate = None

    failure_samples = list((summary.get("failures") or [])[:10])
    return {
        "name": "members_sync",
        "label": "成分股与个股日线采集",
        "status": status,
        "metrics": {
            "types": per_type_metrics,
            "stocks_requested": stocks_req,
            "stocks_succeeded": stocks_ok,
            "stocks_failed": stocks_failed,
            "stock_sync_rate": round(stock_rate, 4),
            "breadth_total": total_breadth,
            "breadth_valid": valid_breadth,
            "breadth_valid_rate": round(breadth_valid_rate, 4) if breadth_valid_rate is not None else None,
            "failure_samples": failure_samples,
        },
        "warnings": warnings,
        "errors": errors,
    }


def validate_catalog_drift_from_maps(
    curr_maps: Mapping[str, Mapping[str, str] | None],
    prev_maps: Mapping[str, Mapping[str, str] | None] | None = None,
    *,
    config: Config | None = None,
    enforce_min_floor: bool = True,
) -> dict[str, Any]:
    """Check sector catalog safety floors and single-day drift from in-memory catalog maps."""
    cfg = config or Config()
    warnings: list[str] = []
    errors: list[str] = []
    status = "pass"

    normalized_curr: dict[str, dict[str, str]] = {}
    for type_name in TYPE_LABELS:
        loaded = curr_maps.get(type_name)
        if loaded is None:
            if not enforce_min_floor:
                return {
                    "name": "catalog_drift",
                    "label": "板块目录一致性",
                    "status": "pass",
                    "skipped": True,
                    "metrics": {"gn_count": 0, "hy_count": 0, "total_count": 0, "per_type": {}},
                    "warnings": [],
                    "errors": [],
                }
            status = _merge_status(status, "block")
            errors.append(f"当前批次缺少 {TYPE_LABELS[type_name]} 目录文件 catalog_{type_name}.json")
            normalized_curr[type_name] = {}
        else:
            normalized_curr[type_name] = {str(k): str(v) for k, v in loaded.items()}

    floors = {"GN": cfg.validation_min_gn_catalog, "HY": cfg.validation_min_hy_catalog}
    per_type: dict[str, dict[str, Any]] = {}

    for type_name, label in TYPE_LABELS.items():
        curr = normalized_curr[type_name]
        curr_count = len(curr)
        floor = floors[type_name]
        if enforce_min_floor and curr_count < floor:
            status = _merge_status(status, "block")
            errors.append(f"{label}目录数量 {curr_count} 低于安全下限 {floor}")

        prev_raw = prev_maps.get(type_name) if prev_maps is not None else None
        prev = {str(k): str(v) for k, v in prev_raw.items()} if prev_raw is not None else None
        if prev is not None and len(prev) > 0:
            prev_codes = set(prev)
            curr_codes = set(curr)
            added = [{"sector_id": c, "sector_name": curr[c]} for c in sorted(curr_codes - prev_codes)]
            removed = [{"sector_id": c, "sector_name": prev[c]} for c in sorted(prev_codes - curr_codes)]
            renamed = [
                {"sector_id": c, "old_name": prev[c], "new_name": curr[c]}
                for c in sorted(curr_codes & prev_codes)
                if prev[c] != curr[c]
            ]
            drop_ratio = max(0.0, (len(prev) - curr_count) / len(prev))
            if drop_ratio > cfg.validation_max_catalog_drop_ratio:
                status = _merge_status(status, "block")
                errors.append(
                    f"{label}目录较上日骤降 {len(prev)}→{curr_count}（降幅 {drop_ratio:.1%} > 阈值 {cfg.validation_max_catalog_drop_ratio:.0%}）"
                )
            elif added or removed or renamed:
                status = _merge_status(status, "warn")
                parts = []
                if added:
                    parts.append(f"新增{len(added)}个(" + "、".join(x["sector_name"] for x in added[:4]) + ")")
                if removed:
                    parts.append(f"移除{len(removed)}个(" + "、".join(x["sector_name"] for x in removed[:4]) + ")")
                if renamed:
                    parts.append(
                        f"改名{len(renamed)}个("
                        + "、".join(f"{x['old_name']}→{x['new_name']}" for x in renamed[:3])
                        + ")"
                    )
                warnings.append(f"{label}目录发生变动：" + "，".join(parts))
            per_type[type_name] = {
                "current_count": curr_count,
                "previous_count": len(prev),
                "drop_ratio": round(drop_ratio, 4),
                "added": added[:10],
                "removed": removed[:10],
                "renamed": renamed[:10],
            }
        else:
            per_type[type_name] = {
                "current_count": curr_count,
                "previous_count": None,
                "drop_ratio": None,
                "added": [],
                "removed": [],
                "renamed": [],
            }

    gn_count = len(normalized_curr["GN"])
    hy_count = len(normalized_curr["HY"])
    return {
        "name": "catalog_drift",
        "label": "板块目录一致性",
        "status": status,
        "skipped": False,
        "metrics": {
            "gn_count": gn_count,
            "hy_count": hy_count,
            "total_count": gn_count + hy_count,
            "per_type": per_type,
        },
        "warnings": warnings,
        "errors": errors,
    }


def validate_catalog_drift(
    current_raw_dir: Path,
    prev_close_raw_dir: Path | None = None,
    *,
    config: Config | None = None,
    enforce_min_floor: bool = True,
) -> dict[str, Any]:
    """Check sector catalog safety floors and single-day drift vs previous close catalog."""
    curr_maps = {type_name: _load_catalog_map(current_raw_dir, type_name) for type_name in TYPE_LABELS}
    prev_maps = (
        {type_name: _load_catalog_map(prev_close_raw_dir, type_name) for type_name in TYPE_LABELS}
        if prev_close_raw_dir is not None
        else None
    )
    return validate_catalog_drift_from_maps(
        curr_maps,
        prev_maps,
        config=config,
        enforce_min_floor=enforce_min_floor,
    )


def _sector_day_return(series: SectorSeries, as_of: date) -> float | None:
    bars = sorted(series.daily, key=lambda b: b.trade_date)
    for idx, bar in enumerate(bars):
        if bar.trade_date != as_of:
            continue
        pct = _finite(bar.pct_change)
        if pct is not None:
            return pct / 100.0
        if idx > 0:
            curr = _finite(bar.close)
            prev = _finite(bars[idx - 1].close)
            if curr is not None and prev is not None and curr > 0 and prev > 0:
                return curr / prev - 1.0
        return None
    return None


def validate_index_constituent_consistency(
    concept_series: Sequence[SectorSeries],
    industry_series: Sequence[SectorSeries],
    concept_members: Mapping[str, Sequence[str]],
    industry_members: Mapping[str, Sequence[str]],
    stock_bars_by_code: Mapping[str, Sequence[StockDailyBar]],
    *,
    as_of: date,
    report_status: str = "close",
    config: Config | None = None,
    min_corr_sectors: int = 10,
) -> dict[str, Any]:
    """Cross-check sector index daily returns against equal-weight constituent stock returns."""
    cfg = config or Config()
    if (not concept_members and not industry_members) or not stock_bars_by_code:
        return {
            "name": "index_constituent_consistency",
            "label": "指股涨跌幅交叉验算",
            "status": "pass",
            "skipped": True,
            "metrics": {
                "paired_sectors": 0,
                "pearson_corr": None,
                "divergent_count": 0,
                "divergent_ratio": None,
                "max_spread_threshold": (
                    cfg.validation_max_spread_intraday
                    if report_status == "intraday"
                    else cfg.validation_max_spread_close
                ),
                "quote_coverage": None,
                "top_divergent": [],
            },
            "warnings": [],
            "errors": [],
        }

    warnings: list[str] = []
    errors: list[str] = []
    status = "pass"

    # Build as_of stock return lookup (decimal return) and member quote coverage
    stock_ret_map: dict[str, float] = {}
    quoted_or_known_codes: set[str] = set()
    for code, bars in stock_bars_by_code.items():
        day_bar: StockDailyBar | None = None
        for bar in bars:
            if bar.trade_date == as_of:
                day_bar = bar
                break
        if day_bar is None:
            continue
        enriched = enrich_stock_bar(day_bar)
        close_v = _finite(enriched.close)
        if not enriched.is_suspended and close_v is not None and close_v > 0:
            quoted_or_known_codes.add(str(code))
            pct = _finite(enriched.pct_change)
            if pct is None:
                pre_v = _finite(enriched.pre_close)
                if pre_v is not None and pre_v > 0:
                    pct = close_v / pre_v - 1.0
            if pct is not None:
                stock_ret_map[str(code)] = pct

    all_member_codes: set[str] = set()
    for members in concept_members.values():
        all_member_codes.update(str(c) for c in members)
    for members in industry_members.values():
        all_member_codes.update(str(c) for c in members)

    quote_coverage = (
        len(all_member_codes & quoted_or_known_codes) / len(all_member_codes)
        if all_member_codes
        else None
    )
    if quote_coverage is not None and quote_coverage < cfg.validation_min_live_quote_coverage:
        status = _merge_status(status, "block")
        errors.append(
            f"当日有效个股行情覆盖率 {quote_coverage:.1%} 低于阻断阈值 {cfg.validation_min_live_quote_coverage:.0%}"
        )

    max_spread = (
        cfg.validation_max_spread_intraday
        if report_status == "intraday"
        else cfg.validation_max_spread_close
    )

    paired: list[dict[str, Any]] = []
    for series_list, members_map in (
        (concept_series, concept_members),
        (industry_series, industry_members),
    ):
        for series in series_list:
            m_codes = members_map.get(series.sector_id)
            if not m_codes:
                continue
            idx_ret = _sector_day_return(series, as_of)
            if idx_ret is None:
                continue
            mem_rets = [stock_ret_map[str(c)] for c in m_codes if str(c) in stock_ret_map]
            if not mem_rets:
                continue
            mem_mean = sum(mem_rets) / len(mem_rets)
            spread = abs(idx_ret - mem_mean)
            paired.append({
                "sector_type": series.sector_type,
                "sector_id": series.sector_id,
                "sector_name": series.sector_name,
                "index_pct": round(idx_ret, 5),
                "member_mean_pct": round(mem_mean, 5),
                "spread": round(spread, 5),
                "valid_members": len(mem_rets),
                "total_members": len(m_codes),
            })

    corr = (
        _pearson_corr([p["index_pct"] for p in paired], [p["member_mean_pct"] for p in paired])
        if len(paired) >= 2
        else None
    )
    divergent = sorted(
        (p for p in paired if p["spread"] > max_spread),
        key=lambda p: -p["spread"],
    )
    divergent_ratio = (len(divergent) / len(paired)) if paired else 0.0

    if len(paired) >= min_corr_sectors and corr is not None and corr < cfg.validation_min_index_member_corr:
        status = _merge_status(status, "block")
        errors.append(
            f"全板块指数与成分股等权涨幅截面相关性 {corr:.3f} 低于阻断阈值 {cfg.validation_min_index_member_corr:.2f}"
            "（疑似指数与个股行情日期错位或数据污染）"
        )
    if paired and divergent_ratio > cfg.validation_max_divergent_sector_ratio:
        status = _merge_status(status, "block")
        errors.append(
            f"指股偏离超 {max_spread * 100:.1f}% 的板块占比 {len(divergent)}/{len(paired)} ({divergent_ratio:.1%}) "
            f"高于阻断阈值 {cfg.validation_max_divergent_sector_ratio:.0%}"
        )
    elif divergent:
        status = _merge_status(status, "warn")
        top_txt = "、".join(
            f"{p['sector_name']}(指{p['index_pct'] * 100:+.2f}%/股{p['member_mean_pct'] * 100:+.2f}%)"
            for p in divergent[:3]
        )
        warnings.append(
            f"有 {len(divergent)} 个板块指数与成分均幅偏离超 {max_spread * 100:.1f}%：{top_txt}"
        )

    return {
        "name": "index_constituent_consistency",
        "label": "指股涨跌幅交叉验算",
        "status": status,
        "skipped": False,
        "metrics": {
            "paired_sectors": len(paired),
            "pearson_corr": round(corr, 4) if corr is not None else None,
            "divergent_count": len(divergent),
            "divergent_ratio": round(divergent_ratio, 4) if paired else None,
            "max_spread_threshold": max_spread,
            "quote_coverage": round(quote_coverage, 4) if quote_coverage is not None else None,
            "top_divergent": divergent[:5],
        },
        "warnings": warnings,
        "errors": errors,
    }


def validate_date_alignment(
    *,
    target_date: date,
    report_status: str,
    benchmark_latest_date: date | None,
    sector_latest_date: date | None,
    stock_latest_date: date | None = None,
    intraday_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify multi-source latest dates align on close runs, and surface intraday fallbacks."""
    warnings: list[str] = []
    errors: list[str] = []
    status = "pass"

    if report_status == "close":
        if sector_latest_date is not None and sector_latest_date != target_date:
            status = _merge_status(status, "block")
            errors.append(
                f"板块日线最新日期 {sector_latest_date.isoformat()} 与收盘目标日 {target_date.isoformat()} 不一致"
            )
        if benchmark_latest_date is not None and benchmark_latest_date != target_date:
            status = _merge_status(status, "block")
            errors.append(
                f"宽基基准最新日期 {benchmark_latest_date.isoformat()} 落后于收盘目标日 {target_date.isoformat()}"
            )
        if stock_latest_date is not None and stock_latest_date != target_date:
            status = _merge_status(status, "block")
            errors.append(
                f"DuckDB 个股日线最新日期 {stock_latest_date.isoformat()} 与收盘目标日 {target_date.isoformat()} 不一致"
            )
    else:
        if sector_latest_date is not None and sector_latest_date != target_date:
            status = _merge_status(status, "warn")
            warnings.append(
                f"盘中板块日线最新日期为 {sector_latest_date.isoformat()}，缺少今日 {target_date.isoformat()} 盘中栏"
            )
        meta = intraday_meta or {}
        if meta.get("benchmark_fallback_to_prev_close"):
            status = _merge_status(status, "warn")
            warnings.append("盘中宽基指数实时价格拉取失败，已回退至上一收盘基准价")
        if meta.get("quote_fetch_error"):
            status = _merge_status(status, "warn")
            warnings.append(f"盘中全A实时报价拉取失败，已降级为纯指数模式（{meta['quote_fetch_error']}）")

    return {
        "name": "date_alignment",
        "label": "多表日期对齐",
        "status": status,
        "skipped": False,
        "metrics": {
            "target_date": target_date.isoformat(),
            "report_status": report_status,
            "sector_latest_date": sector_latest_date.isoformat() if sector_latest_date else None,
            "benchmark_latest_date": benchmark_latest_date.isoformat() if benchmark_latest_date else None,
            "stock_latest_date": stock_latest_date.isoformat() if stock_latest_date else None,
        },
        "warnings": warnings,
        "errors": errors,
    }


CORE_MARKET_INDEX_CODES: tuple[str, ...] = (
    "000001",
    "000300",
    "399001",
    "399106",
    "880003",
)


def validate_market_regime_data(
    *,
    target_date: date,
    report_status: str,
    core_index_latest_dates: Mapping[str, date | None],
    index_all_a_amount: float | None = None,
    stock_sum_amount: float | None = None,
    capital_snapshot_date: date | None = None,
    capital_coverage_ratio: float | None = None,
    capital_present: bool = False,
    config: Config | None = None,
) -> dict[str, Any]:
    """Validate core index date alignment, full-A turnover cross-check, and capital snapshot freshness."""
    cfg = config or Config()
    warnings: list[str] = []
    errors: list[str] = []
    status = "pass"

    lagging: list[str] = []
    missing_intraday: list[str] = []
    for code in CORE_MARKET_INDEX_CODES:
        latest = core_index_latest_dates.get(code)
        if report_status == "close":
            if latest is None or latest != target_date:
                lagging.append(f"{code}({latest.isoformat() if latest else '缺失'})")
        else:
            if latest is None:
                missing_intraday.append(code)

    if lagging:
        status = _merge_status(status, "block")
        errors.append(
            f"核心指数收盘日期未对齐目标日 {target_date.isoformat()}：" + "、".join(lagging)
        )
    if missing_intraday:
        status = _merge_status(status, "warn")
        warnings.append(
            "盘中核心指数缺少实时/历史K线：" + "、".join(missing_intraday)
        )

    idx_amt = _finite(index_all_a_amount)
    stk_amt = _finite(stock_sum_amount)
    rel_diff: float | None = None
    if idx_amt is not None and idx_amt > 0 and stk_amt is not None and stk_amt > 0:
        rel_diff = abs(idx_amt - stk_amt) / max(idx_amt, stk_amt)
        if rel_diff > cfg.validation_max_market_amount_block_diff:
            status = _merge_status(status, "block")
            errors.append(
                f"全A成交额交叉核验失败：通达信全A(880003) {idx_amt / 1e8:.1f}亿 vs "
                f"个股汇总 {stk_amt / 1e8:.1f}亿（偏差 {rel_diff:.1%} > 阻断阈值 "
                f"{cfg.validation_max_market_amount_block_diff:.0%}）"
            )
        elif rel_diff > cfg.validation_max_market_amount_warn_diff:
            status = _merge_status(status, "warn")
            warnings.append(
                f"全A成交额交叉核验偏离：通达信全A(880003) {idx_amt / 1e8:.1f}亿 vs "
                f"个股汇总 {stk_amt / 1e8:.1f}亿（偏差 {rel_diff:.1%} > 告警阈值 "
                f"{cfg.validation_max_market_amount_warn_diff:.0%}）"
            )

    capital_valid = bool(capital_present)
    cov_val = _finite(capital_coverage_ratio)
    if capital_snapshot_date is not None and capital_snapshot_date != target_date:
        capital_valid = False
        status = _merge_status(status, "warn")
        warnings.append(
            f"主力资金快照日期({capital_snapshot_date.isoformat()})与目标日({target_date.isoformat()})不一致，"
            "已降级为四因子轻量模型(market_regime_light_v1)"
        )
    if cov_val is not None and cov_val < cfg.regime_capital_min_coverage:
        capital_valid = False
        status = _merge_status(status, "warn")
        warnings.append(
            f"主力资金非零覆盖率 {cov_val:.1%} 低于阈值 {cfg.regime_capital_min_coverage:.0%}，"
            "已降级为四因子轻量模型(market_regime_light_v1)"
        )

    return {
        "name": "market_regime_data",
        "label": "市场环境指数与资金核验",
        "status": status,
        "skipped": False,
        "metrics": {
            "target_date": target_date.isoformat(),
            "report_status": report_status,
            "core_index_latest_dates": {
                code: (
                    core_index_latest_dates[code].isoformat()
                    if core_index_latest_dates.get(code) is not None
                    else None
                )
                for code in CORE_MARKET_INDEX_CODES
            },
            "index_all_a_amount": idx_amt,
            "stock_sum_amount": stk_amt,
            "market_amount_diff_ratio": round(rel_diff, 4) if rel_diff is not None else None,
            "capital_snapshot_date": capital_snapshot_date.isoformat() if capital_snapshot_date else None,
            "capital_coverage_ratio": round(cov_val, 4) if cov_val is not None else None,
            "capital_valid": capital_valid,
        },
        "warnings": warnings,
        "errors": errors,
    }


def build_run_validation_report(
    checks: Sequence[Mapping[str, Any]],
    *,
    target_date: date,
    report_status: str,
    checked_at: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate individual health checks into a unified pass/warn/block validation payload."""
    ts = (checked_at or datetime.now(SHANGHAI)).astimezone(SHANGHAI).isoformat()
    overall = "pass"
    all_warnings: list[str] = []
    all_errors: list[str] = []
    by_name: dict[str, dict[str, Any]] = {}

    for chk in checks:
        name = str(chk.get("name") or "unknown")
        st = str(chk.get("status") or "pass")
        overall = _merge_status(overall, st)
        all_warnings.extend(str(w) for w in (chk.get("warnings") or []))
        all_errors.extend(str(e) for e in (chk.get("errors") or []))
        by_name[name] = dict(chk)

    cat_metrics = (by_name.get("catalog_drift") or {}).get("metrics") or {}
    ic_metrics = (by_name.get("index_constituent_consistency") or {}).get("metrics") or {}
    ms_metrics = (by_name.get("members_sync") or {}).get("metrics") or {}
    mr_metrics = (by_name.get("market_regime_data") or {}).get("metrics") or {}

    status_labels = {"pass": "通过", "warn": "告警", "block": "阻断"}
    summary = {
        "status": overall,
        "status_label": status_labels.get(overall, overall),
        "catalog_total": cat_metrics.get("total_count"),
        "gn_count": cat_metrics.get("gn_count"),
        "hy_count": cat_metrics.get("hy_count"),
        "quote_coverage": ic_metrics.get("quote_coverage"),
        "pearson_corr": ic_metrics.get("pearson_corr"),
        "divergent_count": ic_metrics.get("divergent_count"),
        "stock_sync_rate": ms_metrics.get("stock_sync_rate"),
        "market_amount_diff_ratio": mr_metrics.get("market_amount_diff_ratio"),
        "warning_count": len(all_warnings),
        "error_count": len(all_errors),
    }

    return {
        "schema_version": 1,
        "target_date": target_date.isoformat(),
        "report_status": report_status,
        "checked_at": ts,
        "status": overall,
        "status_label": status_labels.get(overall, overall),
        "summary": summary,
        "checks": by_name,
        "warnings": all_warnings,
        "errors": all_errors,
    }
