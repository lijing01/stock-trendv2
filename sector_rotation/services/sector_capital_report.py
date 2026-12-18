"""M4-3 sector capital report payload builder and self-contained HTML renderer.

Renders inside the existing rotation HTML report (and optionally standalone):
- Data time, session phase, market benchmark, PIT member status, and explicit anomaly banners.
- Strictly separated Concept (GN) and Industry (HY) panes (never summing overlapping concept flows).
- Real-time dual boards: 实时发酵 (fermenting) & 升温潜伏 (warming), plus independent 资金先行 (capital_leading),
  with explicit `历史不足` / `快照未变化` disclosure whenever short-term history is unavailable.
- Five role cards (主线 / 轮动接力 / 修复试错 / 退潮中 / 退潮杀跌) + 中性观察 filter,
  displaying gain, main net inflow, net inflow ratio, breadth, three leaders (gain/capital/turnover core),
  data timestamp, evolution tags, conflict resolution notes, overlap hints, and rule evidence.
- Lazy-rendered collapsible constituent stock tables supporting 4-way sorting
  (涨幅, 成交额, 主力净额, 共振评分) with missing values always placed at the bottom (never zero-filled).
"""

from __future__ import annotations

from datetime import date, datetime
from html import escape
import json
import math
from typing import Any, Mapping, Sequence

from .calendar import SHANGHAI
from .sector_capital import (
    SECTOR_TYPES,
    SectorCapitalBatch,
    StockQuoteNormalized,
    classify_board,
    load_pit_members_and_names,
    load_prev_close_fallback,
    normalize_full_a_quotes,
)
from .sector_capital_judge import (
    ALL_ROLES,
    EVOLUTION_TAG_LABELS,
    ROLE_EBBING,
    ROLE_EBBING_CRASH,
    ROLE_LABELS,
    ROLE_MAINLINE,
    ROLE_NEUTRAL_WATCH,
    ROLE_PRIORITY,
    ROLE_REPAIR_TRIAL,
    ROLE_ROTATION_RELAY,
    SIGNAL_CAPITAL_LEADING,
    SIGNAL_FERMENTING,
    SIGNAL_LABELS,
    SIGNAL_WARMING,
    SectorCapitalJudgment,
    SectorCapitalJudgmentBatch,
)


SECTOR_TYPE_DISPLAY: tuple[tuple[str, str, str], ...] = (
    ("concept", "GN", "概念板块"),
    ("industry", "HY", "行业板块"),
)

ROLE_DISPLAY_ORDER: tuple[str, ...] = (
    ROLE_MAINLINE,
    ROLE_ROTATION_RELAY,
    ROLE_REPAIR_TRIAL,
    ROLE_EBBING,
    ROLE_EBBING_CRASH,
)

ROLE_CSS_MAP: dict[str, str] = {
    ROLE_MAINLINE: "cap-role-mainline",
    ROLE_ROTATION_RELAY: "cap-role-relay",
    ROLE_REPAIR_TRIAL: "cap-role-repair",
    ROLE_EBBING: "cap-role-ebbing",
    ROLE_EBBING_CRASH: "cap-role-crash",
    ROLE_NEUTRAL_WATCH: "cap-role-neutral",
}

SESSION_PHASE_LABELS: dict[str, str] = {
    "pre_open": "盘前",
    "trading_am": "上午交易",
    "lunch_break": "午间休市",
    "trading_pm": "下午交易",
    "close_confirm": "收盘待确认",
    "post_close": "盘后已收盘",
}

PIT_STATUS_LABELS: dict[str, str] = {
    "pit_exact": "当日点时成分",
    "prior_close_pit_members": "沿用最近收盘点时成分",
    "partial_pit_members": "部分类型缺成分股",
    "missing_pit_members": "缺成分股快照",
}

DEFAULT_MAX_CARDS_PER_ROLE = 12
DEFAULT_MAX_NEUTRAL_CARDS = 10
DEFAULT_MAX_BOARD_ITEMS = 15


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safe for embedding inside <script type='application/json'>."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return raw.replace("</", "<\\/").replace("<!--", "<\\!--")


def _fmt_time_short(value: str | None) -> str:
    if not value:
        return "—"
    text = str(value).strip()
    if "T" in text:
        parts = text.split("T", 1)
        return f"{parts[0]} {parts[1][:8]}"
    return text[:19]


def _fmt_pct_points(value: float | None, *, signed: bool = True) -> str:
    v = _finite(value)
    if v is None:
        return "—"
    return f"{v:+.2f}%" if signed else f"{v:.2f}%"


def _fmt_ratio_pct(value: float | None, *, signed: bool = False) -> str:
    v = _finite(value)
    if v is None:
        return "—"
    pct = v * 100.0
    return f"{pct:+.2f}%" if signed else f"{pct:.1f}%"


def _fmt_yi(value_yi: float | None, *, signed: bool = True) -> str:
    v = _finite(value_yi)
    if v is None:
        return "—"
    if abs(v) < 0.01 and abs(v) > 0:
        wan = v * 10000.0
        return f"{wan:+.0f}万" if signed else f"{wan:.0f}万"
    return f"{v:+.2f}亿" if signed else f"{v:.2f}亿"


def _pct_color_cls(value: float | None) -> str:
    v = _finite(value)
    if v is None or abs(v) < 1e-12:
        return "flat-txt"
    return "up-txt" if v > 0 else "down-txt"


def extract_resonance_scores(
    *,
    selection: Mapping[str, Any] | None = None,
    snapshot_capture: Mapping[str, Any] | None = None,
    repo: Any | None = None,
    trade_date: date | None = None,
    source: str = "tdx",
) -> dict[str, float]:
    """Extract per-stock dual-sector resonance composite scores (higher = stronger).

    Priority: snapshot_capture (full market) > selection.candidate_stocks > DuckDB selection_snapshot.
    Missing scores remain absent (never zero-filled).
    """
    scores: dict[str, float] = {}

    if repo is not None and trade_date is not None and hasattr(repo, "db"):
        try:
            row = repo.db.execute(
                """
                SELECT run_id FROM selection_run
                WHERE source = ? AND trade_date = ?
                ORDER BY is_primary DESC, published_at DESC NULLS LAST, known_at DESC NULLS LAST
                LIMIT 1
                """,
                [source, trade_date],
            ).fetchone()
            if row and row[0]:
                snap_rows = repo.db.execute(
                    """
                    SELECT stock_code, composite_score FROM selection_snapshot
                    WHERE run_id = ? AND composite_score IS NOT NULL
                    """,
                    [row[0]],
                ).fetchall()
                for code, score in snap_rows:
                    val = _finite(score)
                    if code and val is not None:
                        scores[str(code)] = round(val, 2)
        except Exception:
            pass

    if isinstance(selection, Mapping):
        for item in selection.get("candidate_stocks") or ():
            if not isinstance(item, Mapping):
                continue
            code = str(item.get("stock_code") or "").strip()
            val = _finite(item.get("composite_score"))
            if code and val is not None:
                scores[code] = round(val, 2)

    if isinstance(snapshot_capture, Mapping):
        for item in snapshot_capture.get("rows") or ():
            if not isinstance(item, Mapping):
                continue
            code = str(item.get("stock_code") or "").strip()
            val = _finite(item.get("composite_score"))
            if code and val is not None:
                scores[code] = round(val, 2)

    return scores


def _leader_overlay_map(
    judgment_batch: SectorCapitalJudgmentBatch,
) -> dict[str, dict[str, Any]]:
    """Collect persisted leader capital/turnover details for offline close fallback."""
    overlay: dict[str, dict[str, Any]] = {}
    for stype in SECTOR_TYPES:
        for item in judgment_batch.by_type.get(stype) or ():
            for leader in (
                item.point.gain_leader,
                item.point.capital_leader,
                item.point.turnover_core,
            ):
                if leader is None:
                    continue
                code = str(leader.stock_code).strip()
                if not code:
                    continue
                existing = overlay.get(code)
                if existing is None or (
                    existing.get("main_net_amount") is None and leader.main_net_amount is not None
                ):
                    overlay[code] = leader.to_dict()
    return overlay


def _build_compact_stock_from_normalized(
    quote: StockQuoteNormalized,
    *,
    resonance_score: float | None,
) -> dict[str, Any]:
    return {
        "c": quote.stock_code,
        "n": quote.stock_name,
        "b": quote.board,
        "p": round(quote.pct_change * 100.0, 2) if quote.pct_change is not None else None,
        "a": round(quote.amount, 2) if quote.amount is not None else None,
        "m": round(quote.main_net_amount, 2) if quote.main_net_amount is not None else None,
        "nr": round(quote.net_inflow_ratio, 5) if quote.net_inflow_ratio is not None else None,
        "tr": round(quote.turnover, 2) if quote.turnover is not None else None,
        "rs": round(resonance_score, 2) if resonance_score is not None else None,
        "ca": bool(quote.capital_available),
        "cr": quote.capital_unavailable_reason,
        "st": bool(quote.is_st),
        "sp": bool(quote.is_suspended),
        "lu": bool(quote.is_limit_up),
        "ld": bool(quote.is_limit_down),
    }


def _load_compact_stocks_from_db(
    repo: Any,
    *,
    source: str,
    trade_date: date,
    stock_codes: Sequence[str],
    as_of: datetime | None,
    leader_overlay: Mapping[str, Mapping[str, Any]],
    resonance_scores: Mapping[str, float],
) -> dict[str, dict[str, Any]]:
    """Build compact constituent dicts from DuckDB stock_daily + persisted leader capital."""
    result: dict[str, dict[str, Any]] = {}
    unique_codes = sorted({str(c).strip() for c in stock_codes if str(c).strip()})
    if not unique_codes:
        return result

    daily_by_code: dict[str, dict[str, Any]] = {}
    if repo is not None and hasattr(repo, "stock_daily_history"):
        try:
            df = repo.stock_daily_history(
                source,
                [trade_date],
                stock_codes=unique_codes,
                as_of=as_of,
            )
            if df is not None and not df.empty:
                for rec in df.to_dict(orient="records"):
                    code = str(rec.get("stock_code") or "").strip()
                    if code:
                        daily_by_code[code] = rec
        except Exception:
            pass

    for code in unique_codes:
        rec = daily_by_code.get(code)
        ldr = leader_overlay.get(code)
        res_score = _finite(resonance_scores.get(code))
        if rec is None and ldr is None:
            result[code] = {
                "c": code,
                "n": code,
                "b": classify_board(code, None),
                "p": None,
                "a": None,
                "m": None,
                "nr": None,
                "tr": None,
                "rs": round(res_score, 2) if res_score is not None else None,
                "ca": False,
                "cr": "missing_quote",
                "st": False,
                "sp": True,
                "lu": False,
                "ld": False,
            }
            continue

        market = int(rec["market"]) if (rec and rec.get("market") is not None and not math.isnan(float(rec["market"]))) else None
        board = classify_board(code, market)
        name = str((rec or {}).get("stock_name") or (ldr or {}).get("stock_name") or code)
        pct_raw = _finite((rec or {}).get("pct_change"))
        pct_points = round(pct_raw * 100.0, 2) if pct_raw is not None else _finite((ldr or {}).get("pct_change"))
        amount = _finite((rec or {}).get("amount"))
        if amount is None:
            amount = _finite((ldr or {}).get("amount"))
        is_suspended = bool((rec or {}).get("is_suspended")) if rec is not None else False
        is_st = bool((rec or {}).get("is_st")) if rec is not None else False
        is_limit_up = bool((rec or {}).get("is_limit_up")) if rec is not None else bool((ldr or {}).get("is_limit_up"))
        is_limit_down = bool((rec or {}).get("is_limit_down")) if rec is not None else False

        main_net = _finite((ldr or {}).get("main_net_amount"))
        turnover = _finite((ldr or {}).get("turnover"))
        cap_avail = main_net is not None
        if cap_avail:
            cap_reason = None
        elif board == "BSE":
            cap_reason = "bse_unsupported"
        elif is_suspended:
            cap_reason = "suspended"
        else:
            cap_reason = "close_daily_no_stock_capital"

        net_ratio = (
            round(main_net / amount, 5)
            if (main_net is not None and amount is not None and amount > 0)
            else None
        )
        result[code] = {
            "c": code,
            "n": name,
            "b": board,
            "p": round(pct_points, 2) if pct_points is not None else None,
            "a": round(amount, 2) if amount is not None else None,
            "m": round(main_net, 2) if main_net is not None else None,
            "nr": net_ratio,
            "tr": round(turnover, 2) if turnover is not None else None,
            "rs": round(res_score, 2) if res_score is not None else None,
            "ca": cap_avail,
            "cr": cap_reason,
            "st": is_st,
            "sp": is_suspended,
            "lu": is_limit_up,
            "ld": is_limit_down,
        }
    return result


def _detect_capital_anomalies(
    judgment_batch: SectorCapitalJudgmentBatch,
    *,
    constituent_capital_source: str,
    server_update_date: str | None,
) -> list[dict[str, str]]:
    """Collect explicit data-quality, coverage, and history-sufficiency anomalies."""
    anomalies: list[dict[str, str]] = []
    mode = judgment_batch.mode
    trade_date_str = judgment_batch.trade_date.isoformat()

    if server_update_date and server_update_date != trade_date_str:
        anomalies.append({
            "level": "warn",
            "code": "server_date_mismatch",
            "title": "行情日期与目标交易日不一致",
            "message": (
                f"行情服务器返回更新日期为 {server_update_date}，与目标交易日 {trade_date_str} 不一致，"
                "请核对当前是否休市或行情延迟。"
            ),
        })

    pit_status = judgment_batch.pit_status or "pit_exact"
    if pit_status == "missing_pit_members":
        anomalies.append({
            "level": "warn",
            "code": "missing_pit_members",
            "title": "缺失点时成分股快照",
            "message": "未找到有效板块成分股快照，部分板块聚合与成分股展开不可用。",
        })
    elif pit_status == "prior_close_pit_members":
        pit_dt = judgment_batch.pit_members_date.isoformat() if judgment_batch.pit_members_date else "最近收盘日"
        anomalies.append({
            "level": "info",
            "code": "prior_close_pit_members",
            "title": "盘中沿用最近收盘点时成分股",
            "message": f"盘中聚合严格使用 {pit_dt} 已确认收盘成分股底座，不引入盘中未确认目录漂移。",
        })

    all_items: list[SectorCapitalJudgment] = []
    for stype in SECTOR_TYPES:
        all_items.extend(judgment_batch.by_type.get(stype) or ())

    stale_cnt = sum(1 for j in all_items if j.point.delta_status == "stale_unchanged")
    ok_delta_cnt = sum(1 for j in all_items if j.point.delta_status == "ok")
    if stale_cnt > 0:
        anomalies.append({
            "level": "warn",
            "code": "stale_unchanged_snapshot",
            "title": "盘中快照行情未变化（stale_unchanged）",
            "message": (
                f"检测到 {stale_cnt} 个板块相对上一快照资金与成交额无变化（可能处于午休、休市或行情未刷新），"
                "短时资金增量与升温潜伏判定已标注无效。"
            ),
        })
    elif mode == "intraday" and ok_delta_cnt == 0 and all_items:
        anomalies.append({
            "level": "info",
            "code": "short_term_history_insufficient",
            "title": "短时连续快照历史不足",
            "message": (
                "当日尚未积累至少两次行情有变化的连续盘中快照，升温潜伏榜及盘中资金先行短时增量指标均标注「历史不足」。"
            ),
        })

    hist_win = max((j.history_window_days for j in all_items), default=5)
    hist_max = max((j.history_days for j in all_items), default=0)
    if all_items and hist_max < hist_win:
        anomalies.append({
            "level": "info",
            "code": "history_window_insufficient",
            "title": f"近{hist_win}日收盘资金历史不足（当前 {hist_max}/{hist_win} 日）",
            "message": (
                f"本地已积累 {hist_max}/{hist_win} 个交易日收盘板块资金历史；"
                "依赖近五日历史的退潮中、修复试错及演化标签（新启动/延续/再度走强/弱转强）对缺历史板块明确标注历史不足。"
            ),
        })

    low_quote = [j for j in all_items if j.point.quote_coverage is not None and j.point.quote_coverage < 0.90]
    low_cap = [
        j for j in all_items
        if j.point.capital_coverage is not None and j.point.capital_coverage < 0.80
    ]
    missing_cap = [j for j in all_items if j.point.main_net_amount is None]
    if low_quote or low_cap or missing_cap:
        parts: list[str] = []
        if low_quote:
            sample = "、".join(j.sector_name for j in low_quote[:4])
            parts.append(f"行情覆盖<90%: {len(low_quote)}个（如 {sample}）")
        if low_cap:
            sample = "、".join(j.sector_name for j in low_cap[:4])
            parts.append(f"资金覆盖<80%: {len(low_cap)}个（如 {sample}）")
        if missing_cap:
            parts.append(f"主力资金缺失: {len(missing_cap)}个（保持缺失不补零）")
        anomalies.append({
            "level": "warn",
            "code": "coverage_anomaly",
            "title": "板块覆盖率或资金字段存在异常",
            "message": "；".join(parts) + "。",
        })

    bench = judgment_batch.market_benchmark or {}
    bse_cnt = int(bench.get("bse_unavailable_stocks") or 0)
    if bse_cnt > 0:
        anomalies.append({
            "level": "info",
            "code": "bse_capital_isolated",
            "title": f"北交所资金隔离（{bse_cnt} 只）",
            "message": f"全市场 {bse_cnt} 只北交所股票无 TDX 主力资金字段，已按缺失隔离（不按零处理、不计入资金净占比分母）。",
        })

    if constituent_capital_source == "stock_daily_leaders_only":
        anomalies.append({
            "level": "info",
            "code": "close_daily_no_stock_capital",
            "title": "收盘离线回放成分股资金口径说明",
            "message": (
                "当前收盘报告由 DuckDB 历史表离线生成，成分股明细中主力净额与换手率仅展示已落盘龙头字段，"
                "其余成分股严格保持缺失（—）不补零；盘中实时或收盘现算批次将展示全部非北交所成分股资金。"
            ),
        })

    return anomalies


def build_sector_capital_report_payload(
    judgment_batch: SectorCapitalJudgmentBatch,
    *,
    members_by_type: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
    normalized_quotes: Mapping[str, StockQuoteNormalized] | None = None,
    quote_records: Sequence[Mapping[str, Any]] | None = None,
    resonance_scores: Mapping[str, float] | None = None,
    repo: Any | None = None,
    as_of: datetime | None = None,
    close_baseline: dict[str, Any] | None = None,
    max_cards_per_role: int = DEFAULT_MAX_CARDS_PER_ROLE,
    max_neutral_cards: int = DEFAULT_MAX_NEUTRAL_CARDS,
    max_board_items: int = DEFAULT_MAX_BOARD_ITEMS,
) -> dict[str, Any]:
    """Assemble a self-contained, deduplicated M4-3 report payload ready for HTML rendering & JSON export."""
    eff_as_of = as_of or judgment_batch.captured_at
    eff_source = judgment_batch.source

    # 1. Resolve PIT member lists per sector
    resolved_members: dict[str, dict[str, list[str]]] = {"concept": {}, "industry": {}}
    if members_by_type is not None:
        for stype in SECTOR_TYPES:
            for sid, codes in (members_by_type.get(stype) or {}).items():
                resolved_members[stype][str(sid)] = [str(c).strip() for c in codes if str(c).strip()]
    elif repo is not None:
        loaded_members, _, _, _ = load_pit_members_and_names(
            repo,
            source=eff_source,
            trade_date=judgment_batch.pit_members_date or judgment_batch.trade_date,
            as_of=eff_as_of,
            allow_latest_prior=True,
        )
        for stype in SECTOR_TYPES:
            resolved_members[stype] = loaded_members.get(stype) or {}

    # 2. Resolve normalized quotes if raw quote_records were provided
    eff_norm_quotes = normalized_quotes
    if eff_norm_quotes is None and quote_records:
        prev_close = (
            load_prev_close_fallback(
                repo,
                source=eff_source,
                before_date=judgment_batch.trade_date,
                as_of=eff_as_of,
            )
            if repo is not None
            else None
        )
        eff_norm_quotes, _, _ = normalize_full_a_quotes(
            quote_records,
            trade_date=judgment_batch.trade_date,
            prev_close_fallback=prev_close,
            treat_bse_zero_capital_as_missing=True,
        )

    if eff_norm_quotes is not None:
        constituent_capital_source = (
            "live_quotes" if judgment_batch.mode == "intraday" else "close_quotes"
        )
    elif repo is not None:
        constituent_capital_source = "stock_daily_leaders_only"
    else:
        constituent_capital_source = "unavailable"

    # 3. Build judged dict with full lists, then select displayed sectors for cards & boards
    full_judged = judgment_batch.to_dict(top_n=None)
    types_out: dict[str, Any] = {}
    displayed_sector_keys: set[tuple[str, str]] = set()
    server_dates: list[str] = []
    server_times: list[str] = []

    for stype in SECTOR_TYPES:
        t_raw = (full_judged.get("types") or {}).get(stype) or {}
        by_role_raw = t_raw.get("by_role") or {}
        rt_raw = t_raw.get("realtime_boards") or {}

        by_role_sliced: dict[str, list[dict[str, Any]]] = {}
        for role in ALL_ROLES:
            limit = max_neutral_cards if role == ROLE_NEUTRAL_WATCH else max_cards_per_role
            items = list(by_role_raw.get(role) or [])[:limit]
            by_role_sliced[role] = items
            for item in items:
                displayed_sector_keys.add((stype, str(item["sector_id"])))

        rt_sliced: dict[str, Any] = {
            "short_term_history_available": bool(rt_raw.get("short_term_history_available")),
        }
        for sig in (SIGNAL_FERMENTING, SIGNAL_WARMING, SIGNAL_CAPITAL_LEADING):
            items = list(rt_raw.get(sig) or [])[:max_board_items]
            rt_sliced[sig] = items
            for item in items:
                displayed_sector_keys.add((stype, str(item["sector_id"])))

        for s in t_raw.get("sectors") or ():
            if s.get("server_update_date"):
                server_dates.append(str(s["server_update_date"]))
            if s.get("server_update_time"):
                server_times.append(str(s["server_update_time"]))

        # Count coverage anomalies per type
        all_s = list(t_raw.get("sectors") or [])
        stale_count = sum(
            1 for s in all_s if (s.get("metrics") or {}).get("delta_status") == "stale_unchanged"
        )
        types_out[stype] = {
            "sector_count": int(t_raw.get("sector_count") or 0),
            "valid_capital_sectors": int(t_raw.get("valid_capital_sectors") or 0),
            "history_days_max": int(t_raw.get("history_days_max") or 0),
            "history_status_counts": dict(t_raw.get("history_status_counts") or {}),
            "conflict_count": int(t_raw.get("conflict_count") or 0),
            "stale_delta_count": stale_count,
            "role_counts": dict(t_raw.get("role_counts") or {}),
            "signal_counts": dict(t_raw.get("signal_counts") or {}),
            "by_role": by_role_sliced,
            "realtime_boards": rt_sliced,
        }

    # 4. Collect deduplicated constituent stock records only for displayed sectors
    sector_members_out: dict[str, list[str]] = {}
    needed_codes: set[str] = set()
    for stype, sid in sorted(displayed_sector_keys):
        key = f"{stype}:{sid}"
        codes = list(resolved_members.get(stype, {}).get(sid) or [])
        # Ensure persisted leaders are included even if PIT members are partially absent
        if not codes:
            for j in judgment_batch.by_type.get(stype) or ():
                if j.sector_id == sid:
                    for ldr in (j.point.gain_leader, j.point.capital_leader, j.point.turnover_core):
                        if ldr is not None and ldr.stock_code not in codes:
                            codes.append(ldr.stock_code)
                    break
        sector_members_out[key] = codes
        needed_codes.update(codes)

    res_map = dict(resonance_scores or {})
    stocks_out: dict[str, dict[str, Any]] = {}
    if eff_norm_quotes is not None:
        for code in sorted(needed_codes):
            q = eff_norm_quotes.get(code)
            r_score = _finite(res_map.get(code))
            if q is not None:
                stocks_out[code] = _build_compact_stock_from_normalized(q, resonance_score=r_score)
            else:
                stocks_out[code] = {
                    "c": code,
                    "n": code,
                    "b": classify_board(code, None),
                    "p": None,
                    "a": None,
                    "m": None,
                    "nr": None,
                    "tr": None,
                    "rs": round(r_score, 2) if r_score is not None else None,
                    "ca": False,
                    "cr": "missing_quote",
                    "st": False,
                    "sp": True,
                    "lu": False,
                    "ld": False,
                }
    elif needed_codes:
        leader_overlay = _leader_overlay_map(judgment_batch)
        stocks_out = _load_compact_stocks_from_db(
            repo,
            source=eff_source,
            trade_date=judgment_batch.trade_date,
            stock_codes=sorted(needed_codes),
            as_of=eff_as_of,
            leader_overlay=leader_overlay,
            resonance_scores=res_map,
        )

    # Server dominant update date/time
    bench = dict(judgment_batch.market_benchmark) if judgment_batch.market_benchmark else {}
    server_update_date = bench.get("dominant_update_date") or (max(server_dates) if server_dates else None)
    server_update_time = bench.get("max_update_time") or bench.get("dominant_update_time") or (
        max(server_times) if server_times else None
    )

    anomalies = _detect_capital_anomalies(
        judgment_batch,
        constituent_capital_source=constituent_capital_source,
        server_update_date=server_update_date,
    )

    default_sort = (
        "main_net_amount"
        if constituent_capital_source in ("live_quotes", "close_quotes")
        else "pct_change"
    )

    payload: dict[str, Any] = {
        "schema_version": 1,
        "report_status": judgment_batch.mode,
        "source": judgment_batch.source,
        "trade_date": judgment_batch.trade_date.isoformat(),
        "mode": judgment_batch.mode,
        "model_version": judgment_batch.model_version,
        "captured_at": judgment_batch.captured_at.isoformat(),
        "snapshot_id": judgment_batch.snapshot_id,
        "session_phase": judgment_batch.session_phase,
        "session_phase_label": SESSION_PHASE_LABELS.get(
            str(judgment_batch.session_phase or ""), str(judgment_batch.session_phase or "—")
        ),
        "server_update_date": server_update_date,
        "server_update_time": server_update_time,
        "pit_members_date": (
            judgment_batch.pit_members_date.isoformat() if judgment_batch.pit_members_date else None
        ),
        "pit_status": judgment_batch.pit_status,
        "pit_status_label": PIT_STATUS_LABELS.get(
            str(judgment_batch.pit_status or ""), str(judgment_batch.pit_status or "—")
        ),
        "constituent_capital_source": constituent_capital_source,
        "default_member_sort": default_sort,
        "role_priority": list(ROLE_PRIORITY),
        "role_labels": dict(ROLE_LABELS),
        "signal_labels": dict(SIGNAL_LABELS),
        "evolution_tag_labels": dict(EVOLUTION_TAG_LABELS),
        "parameters": dict(judgment_batch.parameters),
        "market_benchmark": bench or None,
        "overlap_summary": dict(judgment_batch.overlap_summary) if judgment_batch.overlap_summary else None,
        "anomalies": anomalies,
        "research_status": "盘中实时观察" if judgment_batch.mode == "intraday" else "研究观察",
        "research_note": (
            "行业与概念严格分表聚合，重叠概念主力净额不可相加为全市场总额；"
            "五类角色与实时发酵/升温/资金先行阈值均为待验证研究假设（research_unverified_defaults），"
            "缺失数据严格保持缺失不补零，不构成投资建议。"
        ),
        "types": types_out,
        "sector_members": sector_members_out,
        "stocks": stocks_out,
    }
    if close_baseline is not None and isinstance(close_baseline, Mapping):
        payload["close_baseline"] = dict(close_baseline)
    return payload


def _render_leader_chip(prefix: str, leader: Mapping[str, Any] | None, *, metric: str) -> str:
    if not isinstance(leader, Mapping) or not leader.get("stock_name"):
        return f'<span class="cap-leader"><em>{escape(prefix)}</em> —</span>'
    name = escape(str(leader["stock_name"]))
    code = escape(str(leader.get("stock_code") or ""))
    zt = '<i class="cap-zt">涨停</i>' if leader.get("is_limit_up") else ""
    if metric == "pct":
        val = _fmt_pct_points(_finite(leader.get("pct_change")))
        cls = _pct_color_cls(_finite(leader.get("pct_change")))
    elif metric == "net":
        val = _fmt_yi(_finite(leader.get("main_net_yi")))
        cls = _pct_color_cls(_finite(leader.get("main_net_yi")))
    else:
        val = _fmt_yi(_finite(leader.get("amount_yi")), signed=False)
        cls = ""
    if code:
        return (
            f'<span class="cap-leader">'
            f'<button type="button" class="cap-leader-btn" data-stock-code="{code}" '
            f'data-stock-name="{name}" title="点击查看 {name} ({code}) K线图">'
            f'<em>{escape(prefix)}</em> <b>{name}</b>{zt} <span class="{cls}">{escape(val)}</span>'
            f"</button></span>"
        )
    return (
        f'<span class="cap-leader" title="{name} ({code})">'
        f'<em>{escape(prefix)}</em> <b>{name}</b>{zt} <span class="{cls}">{escape(val)}</span></span>'
    )


def _render_evidence_details(item: Mapping[str, Any]) -> str:
    role = str(item.get("role") or ROLE_NEUTRAL_WATCH)
    role_ev_map = item.get("role_evidence") or {}
    sig_ev_map = item.get("signal_evidence") or {}
    blocks: list[str] = []

    def _fmt_checks(title: str, ev: Mapping[str, Any]) -> str:
        checks = ev.get("checks") or []
        lis = []
        for ch in checks:
            st = str(ch.get("status") or "fail")
            st_cls = (
                "ev-pass"
                if st == "pass"
                else "ev-miss"
                if st in ("missing", "insufficient_history")
                else "ev-fail"
            )
            st_txt = {
                "pass": "通过",
                "fail": "未达",
                "missing": "缺失",
                "insufficient_history": "历史不足",
            }.get(st, st)
            detail = str(ch.get("detail") or ch.get("label") or ch.get("name") or "")
            lis.append(
                f'<li><span class="ev-tag {st_cls}">{escape(st_txt)}</span> {escape(detail)}</li>'
            )
        return (
            f'<div class="cap-ev-group"><b>{escape(title)}</b>'
            f'<ul>{"".join(lis) or "<li>无明细</li>"}</ul></div>'
        )

    if role in role_ev_map and isinstance(role_ev_map[role], Mapping):
        blocks.append(_fmt_checks(f"主角色 · {item.get('role_label', role)}", role_ev_map[role]))
    elif role == ROLE_NEUTRAL_WATCH:
        blocks.append(
            '<div class="cap-ev-group"><b>中性观察说明</b><ul>'
            "<li>当前不满足主线、轮动接力、修复试错、退潮中或退潮杀跌的完整首版条件。</li></ul></div>"
        )

    if item.get("conflict_resolved"):
        note = str(item.get("conflict_note") or "")
        if note:
            blocks.append(f'<div class="cap-ev-note"><b>冲突裁决：</b>{escape(note)}</div>')
        for sec_role in item.get("secondary_roles") or ():
            ev = role_ev_map.get(sec_role)
            if isinstance(ev, Mapping):
                blocks.append(
                    _fmt_checks(f"次要命中 · {ROLE_LABELS.get(sec_role, sec_role)}", ev)
                )

    for sig_key in (SIGNAL_FERMENTING, SIGNAL_WARMING, SIGNAL_CAPITAL_LEADING):
        ev = sig_ev_map.get(sig_key)
        if isinstance(ev, Mapping) and (
            ev.get("passed") or ev.get("status") == "insufficient_history"
        ):
            blocks.append(_fmt_checks(f"实时信号 · {SIGNAL_LABELS.get(sig_key, sig_key)}", ev))

    overlap = item.get("overlap_info") or {}
    peers = overlap.get("overlap_peers") or []
    shared_l = overlap.get("shared_leader_peers") or []
    if peers or shared_l:
        parts = []
        if peers:
            parts.append(
                "高重合板块："
                + "、".join(
                    f"{p.get('sector_name', p.get('sector_id'))}({float(p.get('jaccard') or 0) * 100:.0f}%)"
                    for p in peers[:4]
                )
            )
        if shared_l:
            parts.append(
                "共用龙头："
                + "、".join(
                    f"{p.get('sector_name', p.get('sector_id'))}"
                    for p in shared_l[:4]
                )
            )
        blocks.append(
            f'<div class="cap-ev-note"><b>概念重叠提示：</b>{escape("；".join(parts))}</div>'
        )

    hist_note = str(item.get("history_note") or "")
    if hist_note:
        blocks.append(f'<div class="cap-ev-note"><b>历史状态：</b>{escape(hist_note)}</div>')

    return (
        '<details class="cap-evidence"><summary>触发证据与明细</summary>'
        f'<div class="cap-ev-body">{"".join(blocks)}</div></details>'
    )


def _render_sector_card(
    item: Mapping[str, Any],
    *,
    stype: str,
    view_key: str,
    member_count_map: Mapping[str, int],
    compact: bool = False,
    card_context: str = "role",
) -> str:
    sid = str(item.get("sector_id") or "")
    sname = str(item.get("sector_name") or sid)
    sector_key = f"{stype}:{sid}"
    role = str(item.get("role") or ROLE_NEUTRAL_WATCH)
    role_label = str(item.get("role_label") or ROLE_LABELS.get(role, role))
    role_cls = ROLE_CSS_MAP.get(role, "cap-role-neutral")

    m = item.get("metrics") or {}
    eq_pct = _finite(m.get("equal_weight_pct"))
    rs_pct = _finite(m.get("relative_strength_pct"))
    net_yi = _finite(m.get("main_net_amount_yi"))
    net_ratio = _finite(m.get("net_inflow_ratio"))
    up_ratio = _finite(m.get("up_ratio"))
    zt_cnt = int(m.get("limit_up_count") or 0)
    zt_density = _finite(m.get("limit_up_density"))
    inflow_brd = _finite(m.get("capital_inflow_breadth"))
    top3_conc = _finite(m.get("top3_positive_concentration"))
    delta_yi = _finite(m.get("delta_main_net_yi"))
    delta_rs = _finite(m.get("delta_relative_strength_pct"))
    delta_status = str(m.get("delta_status") or "insufficient_history")
    q_cov = _finite(m.get("quote_coverage"))
    c_cov = _finite(m.get("capital_coverage"))
    total_members = int(m.get("member_count") or member_count_map.get(sector_key, 0))
    listed_members = member_count_map.get(sector_key, total_members)

    # Badges: primary role, conflict secondary, signals, evolution tags, history status, overlap
    badges: list[str] = [f'<span class="cap-badge {role_cls}">{escape(role_label)}</span>']
    if item.get("conflict_resolved"):
        sec_labels = "/".join(item.get("secondary_role_labels") or ())
        badges.append(
            f'<span class="cap-tag cap-tag-conflict" title="{escape(str(item.get("conflict_note") or ""))}">'
            f"兼:{escape(sec_labels)}</span>"
        )
    if item.get("fermenting") and card_context != "fermenting":
        badges.append('<span class="cap-tag cap-tag-ferment">发酵</span>')
    if item.get("warming") and card_context != "warming":
        badges.append('<span class="cap-tag cap-tag-warm">升温</span>')
    if item.get("capital_leading") and card_context != "capital_leading":
        badges.append('<span class="cap-tag cap-tag-lead">资金先行</span>')
    for tag_lbl in item.get("evolution_tag_labels") or ():
        badges.append(f'<span class="cap-tag cap-tag-evo">{escape(str(tag_lbl))}</span>')
    hist_status = str(item.get("history_status") or "")
    hist_days = int(item.get("history_days") or 0)
    hist_win = int(item.get("history_window_days") or 5)
    if hist_status != "sufficient":
        badges.append(
            f'<span class="cap-tag cap-tag-muted" title="{escape(str(item.get("history_note") or ""))}">'
            f"历史{hist_days}/{hist_win}日</span>"
        )
    overlap = item.get("overlap_info") or {}
    if overlap.get("overlap_peers") or overlap.get("shared_leader_peers"):
        peer_cnt = len(overlap.get("overlap_peers") or []) + len(overlap.get("shared_leader_peers") or [])
        badges.append(
            f'<span class="cap-tag cap-tag-overlap" title="与其他概念存在成分或龙头重叠，资金不可简单相加">'
            f"重叠×{peer_cnt}</span>"
        )

    # Data time string
    upd_date = item.get("server_update_date") or item.get("trade_date") or ""
    upd_time = item.get("server_update_time") or ""
    data_time_str = f"{upd_date} {upd_time}".strip() or "—"
    cov_parts = []
    if q_cov is not None:
        cov_parts.append(f"行情{q_cov * 100:.0f}%")
    if c_cov is not None:
        cov_parts.append(f"资金{c_cov * 100:.0f}%")
    else:
        cov_parts.append("资金缺失")
    cov_str = " · ".join(cov_parts)

    # Delta display
    if delta_status == "ok" and delta_yi is not None:
        delta_sub = f'短时Δ {_fmt_yi(delta_yi)}'
        if delta_rs is not None:
            delta_sub += f" / RS{delta_rs:+.2f}%"
    elif delta_status == "stale_unchanged":
        delta_sub = "短时: 快照未变"
    else:
        delta_sub = "短时: 历史不足"

    # Strength rank sub
    inflow_rank = item.get("capital_strength_rank")
    inflow_top = _finite(item.get("capital_strength_top_pct"))
    rank_sub = (
        f"强度#{inflow_rank} (前{inflow_top * 100:.0f}%)"
        if inflow_rank is not None and inflow_top is not None
        else "资金排名缺失"
    )

    # Leaders
    leaders = item.get("leaders") or {}
    leaders_html = (
        _render_leader_chip("涨龙", leaders.get("gain_leader"), metric="pct")
        + _render_leader_chip("资龙", leaders.get("capital_leader"), metric="net")
        + _render_leader_chip("中军", leaders.get("turnover_core"), metric="amount")
    )

    # Quality warnings
    warnings_list = [str(w) for w in (item.get("data_quality_warnings") or ()) if str(w)]
    warn_html = (
        f'<div class="cap-card-warns">⚠ {escape(" · ".join(warnings_list[:3]))}</div>'
        if warnings_list
        else ""
    )

    expand_id = f"cap-m-{view_key}-{card_context}-{stype}-{sid}"
    card_cls = f"cap-card {role_cls}-accent" + (" cap-card-compact" if compact else "")
    return (
        f'<article class="{card_cls}" data-role="{escape(role)}" '
        f'data-sector-key="{escape(sector_key)}" data-view-key="{escape(view_key)}">'
        '<div class="cap-card-head">'
        f'<div class="cap-card-title"><strong>{escape(sname)}</strong>'
        f'<span class="cap-code">{escape(sid)}</span></div>'
        f'<div class="cap-badges">{"".join(badges)}</div>'
        "</div>"
        '<div class="cap-kpi-grid">'
        '<div class="cap-kpi"><span>涨幅</span>'
        f'<b class="{_pct_color_cls(eq_pct)}">{escape(_fmt_pct_points(eq_pct))}</b>'
        f'<small>相对 {_fmt_pct_points(rs_pct)}</small></div>'
        '<div class="cap-kpi"><span>主力净额</span>'
        f'<b class="{_pct_color_cls(net_yi)}">{escape(_fmt_yi(net_yi))}</b>'
        f'<small>{escape(delta_sub)}</small></div>'
        '<div class="cap-kpi"><span>净占比</span>'
        f'<b class="{_pct_color_cls(net_ratio)}">{escape(_fmt_ratio_pct(net_ratio, signed=True))}</b>'
        f'<small>{escape(rank_sub)}</small></div>'
        '<div class="cap-kpi"><span>广度 / 涨停</span>'
        f'<b>{escape(_fmt_ratio_pct(up_ratio))} · {zt_cnt}涨停</b>'
        f'<small>流入广度 {escape(_fmt_ratio_pct(inflow_brd))} · Top3 {escape(_fmt_ratio_pct(top3_conc))}'
        + (f" · 密{zt_density * 100:.1f}%" if zt_density is not None and zt_cnt > 0 else "")
        + "</small></div>"
        '<div class="cap-kpi cap-kpi-time"><span>数据时间</span>'
        f'<b>{escape(data_time_str)}</b>'
        f'<small>{escape(cov_str)}</small></div>'
        "</div>"
        f'<div class="cap-leaders-row">{leaders_html}</div>'
        f"{warn_html}"
        '<div class="cap-card-actions">'
        f'<button type="button" class="cap-expand-btn" aria-expanded="false" '
        f'aria-controls="{escape(expand_id)}" data-view-key="{escape(view_key)}" '
        f'data-sector-key="{escape(sector_key)}" data-target-id="{escape(expand_id)}">'
        f"展开成分股 ({listed_members})</button>"
        f"{_render_evidence_details(item)}"
        "</div>"
        f'<div class="cap-members-box" id="{escape(expand_id)}" hidden></div>'
        "</article>"
    )


def _render_type_pane(
    payload: Mapping[str, Any],
    *,
    stype: str,
    type_code: str,
    type_label: str,
    view_key: str,
    active: bool,
) -> str:
    t_info = (payload.get("types") or {}).get(stype) or {}
    rt = t_info.get("realtime_boards") or {}
    by_role = t_info.get("by_role") or {}
    role_counts = t_info.get("role_counts") or {}
    sig_counts = t_info.get("signal_counts") or {}
    params = payload.get("parameters") or {}
    sector_members = payload.get("sector_members") or {}
    member_count_map = {k: len(v) for k, v in sector_members.items() if isinstance(v, list)}

    ferment_items = list(rt.get(SIGNAL_FERMENTING) or [])
    warming_items = list(rt.get(SIGNAL_WARMING) or [])
    lead_items = list(rt.get(SIGNAL_CAPITAL_LEADING) or [])
    short_ok = bool(rt.get("short_term_history_available"))
    stale_cnt = int(t_info.get("stale_delta_count") or 0)
    warming_insuff = int(sig_counts.get("warming_insufficient_history") or 0)
    lead_insuff = int(sig_counts.get("capital_leading_insufficient_history") or 0)

    # 1. Dual boards: 实时发酵 + 升温潜伏
    ferm_body = (
        "".join(
            _render_sector_card(
                item,
                stype=stype,
                view_key=view_key,
                member_count_map=member_count_map,
                compact=True,
                card_context="fermenting",
            )
            for item in ferment_items
        )
        if ferment_items
        else '<div class="cap-empty">当前无触发「实时发酵」的板块。</div>'
    )

    if not short_ok:
        warm_status_badge = (
            '<span class="cap-tag cap-tag-conflict">快照未变化</span>'
            if stale_cnt > 0
            else '<span class="cap-tag cap-tag-muted">历史不足</span>'
        )
    else:
        warm_status_badge = '<span class="cap-tag cap-tag-ok">短时增量可用</span>'

    if warming_items:
        warm_body = "".join(
            _render_sector_card(
                item,
                stype=stype,
                view_key=view_key,
                member_count_map=member_count_map,
                compact=True,
                card_context="warming",
            )
            for item in warming_items
        )
    elif not short_ok:
        reason = (
            "当前连续盘中快照资金与成交额未变化（stale_unchanged），短时增量暂不可用。"
            if stale_cnt > 0
            else "短时增量依赖连续有效盘中快照（至少 2 次有变化快照），当前历史不足，无法触发升温潜伏。"
        )
        warm_body = f'<div class="cap-empty cap-empty-warn">{escape(reason)}</div>'
    else:
        warm_body = '<div class="cap-empty">当前无触发「升温潜伏」的板块。</div>'

    # 2. Independent observation: 资金先行
    lead_status_badge = (
        '<span class="cap-tag cap-tag-muted">部分/全部历史不足</span>'
        if lead_insuff > 0 and not lead_items
        else ""
    )
    if lead_items:
        lead_body = '<div class="cap-card-grid">' + "".join(
            _render_sector_card(
                item,
                stype=stype,
                view_key=view_key,
                member_count_map=member_count_map,
                compact=True,
                card_context="capital_leading",
            )
            for item in lead_items
        ) + "</div>"
    elif lead_insuff > 0:
        lead_body = (
            '<div class="cap-empty">资金先行需连续流入历史（收盘连续净流入或盘中短时正增量），'
            f"当前 {lead_insuff} 个板块历史不足。</div>"
        )
    else:
        lead_body = '<div class="cap-empty">当前无触发「资金先行」的板块。</div>'

    dual_boards_html = (
        '<div class="cap-dual-boards">'
        '<div class="cap-board cap-board-ferment">'
        '<div class="cap-board-head">'
        f'<div><h3>实时发酵榜 <span class="cap-count">{len(ferment_items)}</span></h3>'
        f'<small class="sub">涨幅≥{params.get("signal_ferment_min_gain_pct", 2.0)}% · '
        f'上涨比≥{float(params.get("signal_ferment_min_up_ratio", 0.70)) * 100:.0f}% · '
        "主力净流入&gt;0 · 涨停或强势领涨股</small></div>"
        "</div>"
        f'<div class="cap-board-list">{ferm_body}</div>'
        "</div>"
        '<div class="cap-board cap-board-warm">'
        '<div class="cap-board-head">'
        f'<div><h3>升温潜伏榜 <span class="cap-count">{len(warming_items)}</span> {warm_status_badge}</h3>'
        f'<small class="sub">涨幅{params.get("signal_warming_min_gain_pct", 0.6)}%~{params.get("signal_warming_max_gain_pct", 2.0)}% · '
        f'上涨比≥{float(params.get("signal_warming_min_up_ratio", 0.55)) * 100:.0f}% · '
        "净流入&gt;0 · 短时资金与相对强度改善</small></div>"
        "</div>"
        f'<div class="cap-board-list">{warm_body}</div>'
        "</div>"
        "</div>"
        '<div class="cap-lead-strip">'
        '<div class="cap-board-head">'
        f'<div><h3>资金先行（独立观察） <span class="cap-count">{len(lead_items)}</span> {lead_status_badge}</h3>'
        f'<small class="sub">涨幅{params.get("signal_capital_lead_min_gain_pct", -0.5)}%~{params.get("signal_capital_lead_max_gain_pct", 0.6)}% · '
        f'资金强度前{float(params.get("signal_capital_lead_top_pct", 0.25)) * 100:.0f}% · '
        f'连续流入 · Top3集中度≤{float(params.get("signal_capital_lead_max_top3_conc", 0.75)) * 100:.0f}%</small></div>'
        "</div>"
        f"{lead_body}"
        "</div>"
    )

    # 3. Five Role Cards + Neutral Watch filter
    active_five_total = sum(int(role_counts.get(r) or 0) for r in ROLE_DISPLAY_ORDER)
    neutral_total = int(role_counts.get(ROLE_NEUTRAL_WATCH) or 0)
    filter_buttons = [
        f'<button type="button" class="pill active" data-cap-role-filter="active5">'
        f"全部五类 ({active_five_total})</button>"
    ]
    for r in ROLE_DISPLAY_ORDER:
        cnt = int(role_counts.get(r) or 0)
        filter_buttons.append(
            f'<button type="button" class="pill" data-cap-role-filter="{r}">'
            f'<i class="cap-dot {ROLE_CSS_MAP[r]}"></i>{escape(ROLE_LABELS[r])} ({cnt})</button>'
        )
    filter_buttons.append(
        f'<button type="button" class="pill" data-cap-role-filter="{ROLE_NEUTRAL_WATCH}">'
        f'<i class="cap-dot {ROLE_CSS_MAP[ROLE_NEUTRAL_WATCH]}"></i>中性观察 ({neutral_total})</button>'
    )

    role_groups_html: list[str] = []
    for r in ROLE_DISPLAY_ORDER + (ROLE_NEUTRAL_WATCH,):
        items = list(by_role.get(r) or [])
        total_cnt = int(role_counts.get(r) or 0)
        is_neutral = r == ROLE_NEUTRAL_WATCH
        shown_note = (
            f"展示前 {len(items)} / 共 {total_cnt} 个"
            if total_cnt > len(items)
            else f"共 {total_cnt} 个"
        )
        cards_html = (
            '<div class="cap-card-grid">'
            + "".join(
                _render_sector_card(
                    item,
                    stype=stype,
                    view_key=view_key,
                    member_count_map=member_count_map,
                    compact=False,
                    card_context="role",
                )
                for item in items
            )
            + "</div>"
            if items
            else f'<div class="cap-empty">当前无判定为「{escape(ROLE_LABELS[r])}」的{escape(type_label)}。</div>'
        )
        group_cls = "cap-role-group" + (" hidden" if is_neutral else "")
        role_groups_html.append(
            f'<div class="{group_cls}" data-role-group="{escape(r)}">'
            f'<div class="cap-role-group-head">'
            f'<span class="cap-badge {ROLE_CSS_MAP[r]}">{escape(ROLE_LABELS[r])}</span>'
            f'<span class="sub">{escape(shown_note)}</span>'
            "</div>"
            f"{cards_html}"
            "</div>"
        )

    roles_section_html = (
        '<div class="cap-roles-section">'
        '<div class="cap-roles-head">'
        f'<h3>五类资金角色卡片（{escape(type_label)} · {escape(type_code)}）</h3>'
        '<small class="sub">冲突优先级：退潮杀跌 &gt; 主线 &gt; 修复试错 &gt; 退潮中 &gt; 轮动接力（保留次要触发证据）</small>'
        "</div>"
        f'<div class="cap-role-filter">{"".join(filter_buttons)}</div>'
        f'<div class="cap-role-groups">{"".join(role_groups_html)}</div>'
        "</div>"
    )

    pane_cls = "cap-type-pane" + (" active" if active else "")
    return (
        f'<div class="{pane_cls}" data-cap-type="{escape(stype)}">'
        f"{dual_boards_html}"
        f"{roles_section_html}"
        "</div>"
    )


def _render_single_capital_view(
    payload: Mapping[str, Any],
    *,
    view_key: str,
    outer_report_status: str,
) -> str:
    mode = str(payload.get("mode") or payload.get("report_status") or "close")
    trade_date = str(payload.get("trade_date") or "—")
    captured_str = _fmt_time_short(payload.get("captured_at"))
    srv_date = str(payload.get("server_update_date") or "")
    srv_time = str(payload.get("server_update_time") or "")
    srv_str = f"{srv_date} {srv_time}".strip() or "—"
    phase_lbl = str(payload.get("session_phase_label") or payload.get("session_phase") or "—")
    pit_date = str(payload.get("pit_members_date") or trade_date)
    pit_lbl = str(payload.get("pit_status_label") or payload.get("pit_status") or "—")
    bench = payload.get("market_benchmark") or {}
    types_map = payload.get("types") or {}
    hist_max = max(
        (int((types_map.get(st) or {}).get("history_days_max") or 0) for st in SECTOR_TYPES),
        default=0,
    )
    hist_win = int((payload.get("parameters") or {}).get("role_history_window_days") or 5)

    meta_items = [
        f'<span><b>{"盘中日期" if mode == "intraday" else "收盘基准"}</b> {escape(trade_date)} ({escape(phase_lbl)})</span>',
        f'<span><b>抓取时间</b> {escape(captured_str)}</span>',
        f'<span><b>行情时间</b> {escape(srv_str)}</span>',
        f'<span><b>成分底座</b> {escape(pit_date)} · {escape(pit_lbl)}</span>',
        f'<span><b>五日历史</b> {hist_max}/{hist_win} 日</span>',
    ]
    if bench:
        full_net = _finite(bench.get("full_a_main_net_yi"))
        full_amt = _finite(bench.get("full_a_amount_yi"))
        eq_pct = _finite(bench.get("active_equal_weight_pct"))
        cap_cov = _finite(bench.get("non_bse_active_capital_coverage"))
        meta_items.append(
            f'<span><b>全A参考</b> 主力 <b class="{_pct_color_cls(full_net)}">{escape(_fmt_yi(full_net))}</b>'
            f' · 成交 {escape(_fmt_yi(full_amt, signed=False))}'
            f' · 均涨 <b class="{_pct_color_cls(eq_pct)}">{escape(_fmt_pct_points(eq_pct))}</b>'
            f' · {int(bench.get("up_count") or 0)}涨/{int(bench.get("down_count") or 0)}跌'
            + (f" · 非北交资金覆盖 {cap_cov * 100:.1f}%" if cap_cov is not None else "")
            + "</span>"
        )

    # Anomalies & notices
    anomalies_html_parts: list[str] = []
    if mode == "close" and outer_report_status == "intraday":
        anomalies_html_parts.append(
            f'<div class="notice"><b>盘中隔离（昨收确认快照）</b>'
            f"以下板块资金与角色严格保持 {escape(trade_date)} 已确认收盘数据，不受今日盘中波动影响。</div>"
        )
    for item in payload.get("anomalies") or ():
        if not isinstance(item, Mapping):
            continue
        lvl = str(item.get("level") or "info")
        cls = "warn-box" if lvl == "warn" else "notice"
        anomalies_html_parts.append(
            f'<div class="{cls}"><b>{escape(str(item.get("title") or "数据提示"))}</b>'
            f'{escape(str(item.get("message") or ""))}</div>'
        )

    # Board type switch (Concept vs Industry strictly separate)
    type_buttons: list[str] = []
    type_panes: list[str] = []
    for idx, (stype, tcode, tlabel) in enumerate(SECTOR_TYPE_DISPLAY):
        t_info = types_map.get(stype) or {}
        cnt = int(t_info.get("sector_count") or 0)
        is_active = idx == 0
        type_buttons.append(
            f'<button type="button" class="pill{" active" if is_active else ""}" '
            f'data-cap-type-target="{stype}">{escape(tlabel)} {escape(tcode)} ({cnt})</button>'
        )
        type_panes.append(
            _render_type_pane(
                payload,
                stype=stype,
                type_code=tcode,
                type_label=tlabel,
                view_key=view_key,
                active=is_active,
            )
        )

    research_note = str(
        payload.get("research_note")
        or "行业与概念严格分表聚合，重叠概念资金不可相加为全市场总额；全部阈值为研究假设默认值。"
    )

    return (
        f'<div class="cap-view-inner" data-cap-view="{escape(view_key)}">'
        f'<div class="hs-summary cap-meta-bar">{"".join(meta_items)}</div>'
        f'<div class="cap-anomalies">{"".join(anomalies_html_parts)}</div>'
        f'<div class="cap-type-bar"><div class="cap-type-switch">{"".join(type_buttons)}</div>'
        f'<span class="sub">行业与概念严格分表，重叠概念资金不可加总</span></div>'
        f'{"".join(type_panes)}'
        f'<p class="research-note">{escape(research_note)}</p>'
        "</div>"
    )


def render_sector_capital_section(
    sector_capital: Mapping[str, Any],
    *,
    report_status: str = "close",
    stock_charts: Mapping[str, Any] | None = None,
) -> str:
    """Render the complete M4-3/M4-4 Sector Capital Monitor section + JSON data blocks."""
    cap_status = str(sector_capital.get("mode") or sector_capital.get("report_status") or report_status)
    close_baseline = sector_capital.get("close_baseline")
    has_dual = (
        cap_status == "intraday"
        and isinstance(close_baseline, Mapping)
        and str(close_baseline.get("mode") or close_baseline.get("report_status") or "") == "close"
    )

    # Deduplicated client-side dataset for lazy constituent rendering & sorting
    client_views: dict[str, Any] = {}

    def _pack_client_view(p: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "default_sort": str(p.get("default_member_sort") or "main_net_amount"),
            "constituent_capital_source": str(p.get("constituent_capital_source") or "unavailable"),
            "sector_members": p.get("sector_members") or {},
            "stocks": p.get("stocks") or {},
        }

    if cap_status == "intraday":
        live_key = "cap-intraday"
        client_views[live_key] = _pack_client_view(sector_capital)
        pills_html = ""
        views_html = (
            f'<div class="model-view active" data-model-view="{live_key}">'
            + _render_single_capital_view(
                sector_capital, view_key=live_key, outer_report_status=report_status
            )
            + "</div>"
        )
        if has_dual:
            assert isinstance(close_baseline, Mapping)
            close_key = "cap-close"
            client_views[close_key] = _pack_client_view(close_baseline)
            close_dt = str(close_baseline.get("trade_date") or "昨收")
            pills_html = (
                '<div class="model-switch">'
                f'<button type="button" class="pill active" data-model-target="{live_key}">盘中实时</button>'
                f'<button type="button" class="pill" data-model-target="{close_key}">'
                f"昨收确认 · {escape(close_dt)}</button>"
                "</div>"
            )
            views_html += (
                f'<div class="model-view" data-model-view="{close_key}">'
                + _render_single_capital_view(
                    close_baseline, view_key=close_key, outer_report_status="intraday"
                )
                + "</div>"
            )
    else:
        close_key = "cap-close"
        client_views[close_key] = _pack_client_view(sector_capital)
        pills_html = ""
        views_html = _render_single_capital_view(
            sector_capital, view_key=close_key, outer_report_status=report_status
        )

    data_script = (
        '<script type="application/json" id="sector-capital-payload">'
        + _safe_json_for_script({"views": client_views})
        + "</script>"
    )

    effective_charts = stock_charts if stock_charts is not None else sector_capital.get("stock_charts")
    chart_drawer_html = ""
    if isinstance(effective_charts, Mapping):
        from .stock_chart import render_stock_chart_drawer

        chart_drawer_html = render_stock_chart_drawer(effective_charts)

    return (
        '<section class="hotspots-block capital-block" id="sector-capital-monitor">'
        '<div class="hs-head"><h2>板块资金轮动与角色监控（M4-3 · 研究观察）</h2>'
        f"{pills_html}</div>"
        f"{views_html}"
        f"{data_script}"
        f"{chart_drawer_html}"
        "</section>"
    )


SECTOR_CAPITAL_CSS = """
.capital-block{margin-top:26px;padding-top:18px;border-top:2px solid var(--line)}
.cap-meta-bar{gap:6px 14px}
.cap-anomalies .notice,.cap-anomalies .warn-box{margin-bottom:8px;padding:9px 12px;font-size:12px}
.cap-anomalies .notice b,.cap-anomalies .warn-box b{display:inline;margin-right:6px}
.cap-type-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;margin:10px 0 12px}
.cap-type-switch{display:flex;flex-wrap:wrap;gap:6px}
.cap-type-pane{display:none} .cap-type-pane.active{display:block}
.cap-dual-boards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-bottom:14px}
.cap-board{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px;display:flex;flex-direction:column;gap:10px}
.cap-board-ferment{border-top:3px solid #d43d3d} .cap-board-warm{border-top:3px solid #d97706}
.cap-lead-strip{background:var(--card);border:1px solid var(--line);border-top:3px solid #2563eb;border-radius:12px;padding:12px 14px;margin-bottom:16px}
.cap-board-head{display:flex;flex-wrap:wrap;align-items:flex-start;justify-content:space-between;gap:6px;margin-bottom:6px}
.cap-board-head h3{margin:0;font-size:15px;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.cap-count{display:inline-flex;align-items:center;justify-content:center;min-width:22px;height:20px;padding:0 6px;border-radius:999px;background:#eef2f7;color:#334155;font-size:12px;font-weight:700}
.cap-board-list{display:flex;flex-direction:column;gap:10px}
.cap-roles-section{margin-top:8px}
.cap-roles-head{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:8px}
.cap-roles-head h3{margin:0;font-size:16px}
.cap-role-filter{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px}
.cap-dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px;vertical-align:middle}
.cap-role-group{margin-bottom:16px} .cap-role-group.hidden{display:none}
.cap-role-group-head{display:flex;align-items:center;gap:8px;margin-bottom:8px}
.cap-card-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.cap-card{background:var(--card);border:1px solid var(--line);border-left:4px solid #94a3b8;border-radius:11px;padding:11px 13px;display:flex;flex-direction:column;gap:8px}
.cap-card-compact{background:#fafbfd}
.cap-role-mainline-accent{border-left-color:#d43d3d} .cap-role-relay-accent{border-left-color:#2563eb}
.cap-role-repair-accent{border-left-color:#d97706} .cap-role-ebbing-accent{border-left-color:#0d9488}
.cap-role-crash-accent{border-left-color:#15803d} .cap-role-neutral-accent{border-left-color:#94a3b8}
.cap-card-head{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px}
.cap-card-title{display:flex;align-items:baseline;gap:6px;flex-wrap:wrap}
.cap-card-title strong{font-size:15px} .cap-code{color:var(--muted);font-size:12px;font-variant-numeric:tabular-nums}
.cap-badges{display:flex;flex-wrap:wrap;gap:4px;align-items:center}
.cap-badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;white-space:nowrap}
.cap-role-mainline{background:#fee2e2;color:#b91c1c} .cap-dot.cap-role-mainline{background:#d43d3d}
.cap-role-relay{background:#dbeafe;color:#1d4ed8} .cap-dot.cap-role-relay{background:#2563eb}
.cap-role-repair{background:#fef3c7;color:#b45309} .cap-dot.cap-role-repair{background:#d97706}
.cap-role-ebbing{background:#ccfbf1;color:#0f766e} .cap-dot.cap-role-ebbing{background:#0d9488}
.cap-role-crash{background:#dcfce7;color:#15803d} .cap-dot.cap-role-crash{background:#15803d}
.cap-role-neutral{background:#f1f5f9;color:#475569} .cap-dot.cap-role-neutral{background:#94a3b8}
.cap-tag{display:inline-block;padding:1px 6px;border-radius:5px;font-size:11px;font-weight:600;white-space:nowrap}
.cap-tag-ferment{background:#ffe4e6;color:#be123c} .cap-tag-warm{background:#fef3c7;color:#b45309}
.cap-tag-lead{background:#e0e7ff;color:#3730a3} .cap-tag-evo{background:#e0f2fe;color:#0369a1}
.cap-tag-conflict{background:#fce7f3;color:#9d174d} .cap-tag-overlap{background:#f3e8ff;color:#7e22ce}
.cap-tag-ok{background:#dcfce7;color:#15803d} .cap-tag-muted{background:#f1f5f9;color:#64748b}
.cap-kpi-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:6px}
.cap-kpi{background:#f8fafc;border:1px solid #eef0f5;border-radius:8px;padding:6px 8px;display:flex;flex-direction:column;gap:1px}
.cap-kpi span{font-size:11px;color:var(--muted)} .cap-kpi b{font-size:13px;font-variant-numeric:tabular-nums}
.cap-kpi small{font-size:11px;color:var(--muted);font-variant-numeric:tabular-nums;word-break:break-word}
.cap-leaders-row{display:flex;flex-wrap:wrap;gap:6px 12px;font-size:12px;padding:5px 8px;background:#f8fafc;border-radius:7px}
.cap-leader em{font-style:normal;color:var(--muted);margin-right:2px}
.cap-zt{display:inline-block;margin-left:3px;padding:0 4px;border-radius:4px;background:#fee2e2;color:#b91c1c;font-style:normal;font-size:10px;font-weight:700}
.cap-card-warns{font-size:11px;color:#b45309;background:#fffbeb;border:1px solid #fde68a;border-radius:6px;padding:4px 8px}
.cap-card-actions{display:flex;flex-wrap:wrap;align-items:flex-start;justify-content:space-between;gap:8px}
.cap-expand-btn{border:1px solid #cbd5e1;background:#fff;border-radius:7px;padding:4px 10px;font-size:12px;font-weight:600;cursor:pointer;color:var(--ink)}
.cap-expand-btn:hover{background:#f1f5f9} .cap-expand-btn[aria-expanded="true"]{background:#172033;border-color:#172033;color:#fff}
.cap-evidence{flex:1;min-width:180px;font-size:12px;color:var(--muted)}
.cap-evidence summary{cursor:pointer;color:#334155;font-weight:500;text-align:right}
.cap-ev-body{margin-top:6px;padding:8px 10px;background:#f8fafc;border:1px solid var(--line);border-radius:8px;text-align:left}
.cap-ev-group{margin-bottom:6px} .cap-ev-group:last-child{margin-bottom:0}
.cap-ev-group ul{margin:4px 0 0;padding-left:16px} .cap-ev-group li{margin:2px 0;color:#334155}
.cap-ev-note{margin-top:5px;color:#475569;font-size:11px}
.ev-tag{display:inline-block;padding:0 5px;border-radius:4px;font-size:10px;font-weight:700;margin-right:4px}
.ev-pass{background:#dcfce7;color:#15803d} .ev-fail{background:#fee2e2;color:#b91c1c} .ev-miss{background:#fef3c7;color:#b45309}
.cap-members-box{border-top:1px dashed var(--line);padding-top:8px;margin-top:2px}
.cap-sort-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px;font-size:12px}
.cap-sort-btns{display:flex;flex-wrap:wrap;align-items:center;gap:5px}
.cap-sort-btn{border:1px solid var(--line);background:#fff;border-radius:6px;padding:3px 8px;font-size:11px;cursor:pointer;color:var(--ink)}
.cap-sort-btn.active{background:#172033;border-color:#172033;color:#fff}
.cap-members-wrap{overflow:auto;max-height:360px;border:1px solid var(--line);border-radius:8px;background:#fff}
.cap-members-table{width:100%;min-width:560px;border-collapse:collapse;font-size:12px}
.cap-members-table th,.cap-members-table td{padding:5px 7px;border-bottom:1px solid #eef0f5;text-align:right;font-variant-numeric:tabular-nums}
.cap-members-table th{position:sticky;top:0;background:#f1f3f7;z-index:1;font-weight:600;color:#334155}
.cap-members-table th:first-child,.cap-members-table td:first-child{position:static;width:30px;text-align:center}
.cap-members-table th.left,.cap-members-table td.left{text-align:left}
.cap-members-table tbody tr.cap-stock-row{cursor:pointer}
.cap-members-table tbody tr.cap-stock-row:hover{background:#f8fafc}
.cap-members-table tbody tr.cap-stock-row.selected{background:#eff6ff}
.cap-sflag{display:inline-block;margin-left:3px;padding:0 4px;border-radius:3px;font-size:10px;background:#f1f5f9;color:#475569}
.cap-sflag-lu{background:#fee2e2;color:#b91c1c} .cap-sflag-ld{background:#dcfce7;color:#15803d} .cap-sflag-sp{background:#fef3c7;color:#b45309}
.cap-empty{padding:14px;text-align:center;color:var(--muted);font-size:13px;background:#f8fafc;border:1px dashed var(--line);border-radius:9px}
.cap-empty-warn{background:#fffbeb;border-color:#fde68a;color:#92400e}
@media(max-width:1100px){.cap-dual-boards,.cap-card-grid{grid-template-columns:1fr}.cap-kpi-grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:700px){.cap-kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
"""


SECTOR_CAPITAL_JS = """
(function(){
  const payloadEl = document.getElementById('sector-capital-payload');
  const root = document.getElementById('sector-capital-monitor');
  if (!payloadEl || !root) return;
  let DATA = { views: {} };
  try { DATA = JSON.parse(payloadEl.textContent || '{}'); } catch (e) { return; }

  const SORT_FIELDS = [
    { key: 'pct_change', prop: 'p', label: '涨幅' },
    { key: 'amount', prop: 'a', label: '成交额' },
    { key: 'main_net_amount', prop: 'm', label: '主力净额' },
    { key: 'resonance_score', prop: 'rs', label: '共振评分' },
  ];
  const REASON_LABELS = {
    bse_unsupported: '北交所无TDX主力资金字段（保持缺失）',
    suspended: '停牌（无资金字段）',
    missing_field: '行情缺资金字段（保持缺失）',
    missing_quote: '缺行情快照',
    close_daily_no_stock_capital: '收盘日线表未落盘非龙头个股资金（保持缺失）',
  };

  function escHtml(v) {
    return String(v == null ? '' : v)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }
  function isNum(v) { return typeof v === 'number' && Number.isFinite(v); }
  function colorCls(v) { return !isNum(v) || Math.abs(v) < 1e-12 ? 'flat-txt' : (v > 0 ? 'up-txt' : 'down-txt'); }
  function fmtPct(v) { return isNum(v) ? ((v > 0 ? '+' : '') + v.toFixed(2) + '%') : '—'; }
  function fmtRatio(v) { return isNum(v) ? (((v * 100) > 0 ? '+' : '') + (v * 100).toFixed(2) + '%') : '—'; }
  function fmtYuan(v, signed) {
    if (!isNum(v)) return '—';
    const abs = Math.abs(v);
    const sign = signed && v > 0 ? '+' : '';
    if (abs >= 1e8) return sign + (v / 1e8).toFixed(2) + '亿';
    if (abs >= 1e4) return sign + (v / 1e4).toFixed(0) + '万';
    return sign + v.toFixed(0) + '元';
  }
  function fmtTurnover(v) { return isNum(v) ? (v.toFixed(2) + '%') : '—'; }
  function fmtScore(v) { return isNum(v) ? v.toFixed(1) : '—'; }

  function renderMembers(box, viewKey, sectorKey, sortKey, sortDir) {
    const view = (DATA.views || {})[viewKey];
    if (!view) {
      box.innerHTML = '<div class="cap-empty">成分股数据不可用。</div>';
      return;
    }
    const codes = (view.sector_members || {})[sectorKey] || [];
    const stockMap = view.stocks || {};
    const rows = codes.map(code => stockMap[code] || { c: code, n: code, b: '', p: null, a: null, m: null, nr: null, tr: null, rs: null, cr: 'missing_quote' });
    const spec = SORT_FIELDS.find(f => f.key === sortKey) || SORT_FIELDS[0];
    const prop = spec.prop;
    const desc = sortDir !== 'asc';

    rows.sort((a, b) => {
      const av = a[prop], bv = b[prop];
      const aOk = isNum(av), bOk = isNum(bv);
      if (aOk && !bOk) return -1;
      if (!aOk && bOk) return 1;
      if (aOk && bOk && av !== bv) return desc ? (bv - av) : (av - bv);
      return String(a.c || '').localeCompare(String(b.c || ''));
    });

    box.dataset.sortKey = spec.key;
    box.dataset.sortDir = desc ? 'desc' : 'asc';

    const sortBtns = SORT_FIELDS.map(f => {
      const active = f.key === spec.key;
      const arrow = active ? (desc ? ' ↓' : ' ↑') : '';
      return '<button type="button" class="cap-sort-btn' + (active ? ' active' : '') +
        '" data-sort-key="' + f.key + '">' + f.label + arrow + '</button>';
    }).join('');

    const capSrcNote = view.constituent_capital_source === 'stock_daily_leaders_only'
      ? ' · 收盘离线回放（仅龙头含资金，其余缺失显示—）' : '';

    if (!rows.length) {
      box.innerHTML = '<div class="cap-empty">当前板块无成分股记录。</div>';
      return;
    }

    const bodyHtml = rows.map((s, idx) => {
      const flags = [];
      if (s.lu) flags.push('<span class="cap-sflag cap-sflag-lu">涨停</span>');
      if (s.ld) flags.push('<span class="cap-sflag cap-sflag-ld">跌停</span>');
      if (s.st) flags.push('<span class="cap-sflag">ST</span>');
      if (s.sp) flags.push('<span class="cap-sflag cap-sflag-sp">停牌</span>');
      if (s.b === 'BSE') flags.push('<span class="cap-sflag">北交</span>');
      const missTitle = s.cr ? (' title="' + escHtml(REASON_LABELS[s.cr] || s.cr) + '"') : '';
      return '<tr class="cap-stock-row" data-stock-code="' + escHtml(s.c) + '" data-stock-name="' + escHtml(s.n) + '">' +
        '<td>' + (idx + 1) + '</td>' +
        '<td class="left"><b>' + escHtml(s.n) + '</b> <small class="sub">' + escHtml(s.c) + '</small>' + flags.join('') + '</td>' +
        '<td class="' + colorCls(s.p) + '">' + fmtPct(s.p) + '</td>' +
        '<td>' + fmtYuan(s.a, false) + '</td>' +
        '<td class="' + colorCls(s.m) + '"' + missTitle + '>' + fmtYuan(s.m, true) + '</td>' +
        '<td class="' + colorCls(s.nr) + '"' + missTitle + '>' + fmtRatio(s.nr) + '</td>' +
        '<td>' + fmtTurnover(s.tr) + '</td>' +
        '<td>' + fmtScore(s.rs) + '</td>' +
        '</tr>';
    }).join('');

    box.innerHTML =
      '<div class="cap-sort-bar">' +
        '<div class="cap-sort-btns"><span class="sub">排序：</span>' + sortBtns + '</div>' +
        '<span class="sub">共 ' + rows.length + ' 只（缺失值始终置底' + escHtml(capSrcNote) + '）</span>' +
      '</div>' +
      '<div class="cap-members-wrap"><table class="cap-members-table"><thead><tr>' +
        '<th>#</th><th class="left">股票</th><th>涨幅</th><th>成交额</th>' +
        '<th>主力净额</th><th>净占比</th><th>换手率</th><th>共振评分</th>' +
      '</tr></thead><tbody>' + bodyHtml + '</tbody></table></div>';
  }

  // Board type switch (Concept vs Industry) scoped to each view
  root.querySelectorAll('.cap-type-switch button[data-cap-type-target]').forEach(btn => {
    btn.addEventListener('click', () => {
      const viewWrap = btn.closest('.cap-view-inner');
      if (!viewWrap) return;
      btn.closest('.cap-type-switch').querySelectorAll('button').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      const target = btn.dataset.capTypeTarget;
      viewWrap.querySelectorAll('.cap-type-pane').forEach(p => {
        p.classList.toggle('active', p.dataset.capType === target);
      });
    });
  });

  // Role filter pills scoped to each board type pane
  root.querySelectorAll('.cap-role-filter button[data-cap-role-filter]').forEach(btn => {
    btn.addEventListener('click', () => {
      const pane = btn.closest('.cap-roles-section');
      if (!pane) return;
      btn.closest('.cap-role-filter').querySelectorAll('button').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      const filter = btn.dataset.capRoleFilter;
      pane.querySelectorAll('.cap-role-group').forEach(grp => {
        const role = grp.dataset.roleGroup;
        const show = filter === 'active5' ? (role !== 'neutral_watch') : (role === filter);
        grp.classList.toggle('hidden', !show);
      });
    });
  });

  // Delegated click for expand/collapse, sort buttons, and stock row selection
  root.addEventListener('click', ev => {
    const expBtn = ev.target.closest('.cap-expand-btn');
    if (expBtn) {
      const box = document.getElementById(expBtn.dataset.targetId);
      if (!box) return;
      const expanded = expBtn.getAttribute('aria-expanded') === 'true';
      const viewKey = expBtn.dataset.viewKey;
      const sectorKey = expBtn.dataset.sectorKey;
      const count = (((DATA.views || {})[viewKey] || {}).sector_members || {})[sectorKey]?.length || 0;
      if (expanded) {
        box.hidden = true;
        expBtn.setAttribute('aria-expanded', 'false');
        expBtn.textContent = '展开成分股 (' + count + ')';
      } else {
        const view = (DATA.views || {})[viewKey] || {};
        const sortKey = box.dataset.sortKey || view.default_sort || 'main_net_amount';
        const sortDir = box.dataset.sortDir || 'desc';
        renderMembers(box, viewKey, sectorKey, sortKey, sortDir);
        box.hidden = false;
        expBtn.setAttribute('aria-expanded', 'true');
        expBtn.textContent = '收起成分股 (' + count + ')';
      }
      return;
    }

    const sortBtn = ev.target.closest('.cap-sort-btn');
    if (sortBtn) {
      const box = sortBtn.closest('.cap-members-box');
      const card = sortBtn.closest('.cap-card');
      if (!box || !card) return;
      const nextKey = sortBtn.dataset.sortKey;
      const curKey = box.dataset.sortKey;
      const curDir = box.dataset.sortDir || 'desc';
      const nextDir = (nextKey === curKey && curDir === 'desc') ? 'asc' : 'desc';
      renderMembers(box, card.dataset.viewKey, card.dataset.sectorKey, nextKey, nextDir);
      return;
    }

    const stockRow = ev.target.closest('tr.cap-stock-row');
    if (stockRow) {
      const tbody = stockRow.closest('tbody');
      if (tbody) tbody.querySelectorAll('tr.selected').forEach(r => r.classList.remove('selected'));
      stockRow.classList.add('selected');
      const card = stockRow.closest('.cap-card');
      root.dispatchEvent(new CustomEvent('sector-capital:stock-select', {
        bubbles: true,
        detail: {
          stockCode: stockRow.dataset.stockCode,
          stockName: stockRow.dataset.stockName,
          sectorKey: card ? card.dataset.sectorKey : null,
          viewKey: card ? card.dataset.viewKey : null,
        },
      }));
    }
  });
})();
"""


def render_standalone_sector_capital_html(
    sector_capital: Mapping[str, Any],
    *,
    generated_at: datetime | None = None,
    source_note: str = "sector_capital_report",
    stock_charts: Mapping[str, Any] | None = None,
) -> str:
    """Render a standalone self-contained HTML page containing the M4-3/M4-4 section."""
    ts = generated_at or datetime.now(SHANGHAI)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=SHANGHAI)
    ts_str = ts.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S %Z")
    mode = str(sector_capital.get("mode") or sector_capital.get("report_status") or "close")
    status_label = "盘中" if mode == "intraday" else "盘后"
    effective_charts = stock_charts if stock_charts is not None else sector_capital.get("stock_charts")
    section_html = render_sector_capital_section(
        sector_capital, report_status=mode, stock_charts=effective_charts
    )
    chart_css = ""
    chart_js = ""
    if isinstance(effective_charts, Mapping):
        from .stock_chart import STOCK_CHART_CSS, STOCK_CHART_JS

        chart_css = STOCK_CHART_CSS
        chart_js = STOCK_CHART_JS
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>板块资金轮动与角色监控（{status_label}）</title>
<style>
:root{{--ink:#172033;--muted:#6c7485;--line:#e8eaf0;--bg:#f6f7fb;--card:#fff;--red:#d43d3d;--green:#16865a;}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}}
main{{max-width:1440px;margin:auto;padding:28px 24px 56px}} h1{{margin:0 0 6px;font-size:26px}} h2{{margin:0;font-size:19px}}
.subtitle{{color:var(--muted);margin:0 0 18px}}
.notice{{background:#fff8e8;border:1px solid #f0d99c;border-radius:10px;padding:10px 14px;margin:0 0 12px}}
.warn-box{{background:#fff1f0;border:1px solid #f5b9b4;color:#8f1d18;border-radius:10px;padding:10px 14px;margin-bottom:12px}}
.up-txt{{color:var(--red)}} .down-txt{{color:var(--green)}} .flat-txt{{color:var(--muted)}} .sub{{color:var(--muted);font-size:12px}}
.hs-head{{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px}}
.hs-summary{{display:flex;flex-wrap:wrap;align-items:center;gap:8px 16px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin-bottom:12px;font-size:13px}}
.hs-summary b{{color:var(--muted);font-weight:500;margin-right:3px}}
.model-switch{{display:flex;flex-wrap:wrap;gap:6px}} .model-view{{display:none}} .model-view.active{{display:block}}
.pill{{border:1px solid var(--line);background:#fff;border-radius:999px;padding:5px 12px;font-size:12px;cursor:pointer;color:var(--ink)}} .pill.active{{background:#172033;border-color:#172033;color:#fff}}
.research-note{{margin:6px 2px 0;color:var(--muted);font-size:12px}}
footer{{color:var(--muted);margin-top:16px;font-size:12px}}
{SECTOR_CAPITAL_CSS}
{chart_css}
</style></head><body><main>
<h1>A股板块资金轮动与角色监控（{status_label}）</h1>
<p class="subtitle">实时发酵/升温双榜 · 五类角色卡片 · 成分股展开与四维排序 · 60/120日K线联动</p>
{section_html}
<footer>状态：{status_label} · 生成时间：{escape(ts_str)} · {escape(source_note)}</footer>
</main><script>
document.querySelectorAll('.model-switch button[data-model-target]').forEach(b=>b.addEventListener('click',()=>{{
  const wrap=b.closest('.hotspots-block');
  b.closest('.model-switch').querySelectorAll('button').forEach(x=>x.classList.remove('active'));
  b.classList.add('active');
  wrap.querySelectorAll('.model-view').forEach(v=>v.classList.toggle('active',v.dataset.modelView===b.dataset.modelTarget));
}}));
{SECTOR_CAPITAL_JS}
{chart_js}
</script></body></html>"""
