"""Offline unit & integration tests for M4-2 sector capital roles, signals, evolution tags & evidence."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
from typing import Any

from sector_rotation.cli import main as cli_main
from sector_rotation.config import Config
from sector_rotation.services.calendar import SHANGHAI
from sector_rotation.services.intraday_selection import IntradayMarketSnapshot
from sector_rotation.services.sector_capital import (
    build_intraday_sector_capital_snapshot,
    sync_sector_capital_close_snapshot,
)
from sector_rotation.services.sector_capital_judge import (
    ROLE_EBBING,
    ROLE_EBBING_CRASH,
    ROLE_MAINLINE,
    ROLE_MODEL_VERSION,
    ROLE_NEUTRAL_WATCH,
    ROLE_PRIORITY,
    ROLE_REPAIR_TRIAL,
    ROLE_ROTATION_RELAY,
    SIGNAL_CAPITAL_LEADING,
    SIGNAL_FERMENTING,
    SIGNAL_WARMING,
    TAG_CONTINUATION,
    TAG_NEW_LAUNCH,
    TAG_RE_STRENGTHEN,
    TAG_WEAK_TO_STRONG,
    evaluate_close_sector_capital_judgment,
    evaluate_intraday_sector_capital_judgment,
    judge_sector_capital_batch,
    persist_sector_capital_roles_close,
)
from sector_rotation.storage.repository import SectorRepository


def _row(
    sector_id: str,
    sector_name: str,
    trade_date: date,
    *,
    sector_type: str = "industry",
    main_net_yi: float | None = 1.0,
    same_scope_yi: float = 20.0,
    net_inflow_ratio: float | None = None,
    equal_weight_pct: float | None = 1.0,
    relative_strength_pct: float | None = 0.5,
    up_ratio: float | None = 0.60,
    limit_up_count: int = 0,
    top3_conc: float | None = 0.50,
    gain_leader: tuple[str, str, float, bool] | None = ("600001", "龙头A", 6.0, False),
    capital_leader: tuple[str, str, float, bool] | None = None,
    turnover_core: tuple[str, str, float, bool] | None = None,
    delta_main_net_yi: float | None = None,
    delta_rs_pct: float | None = None,
    delta_status: str = "insufficient_history",
    quote_coverage: float = 1.0,
    capital_coverage: float | None = 0.95,
) -> dict[str, Any]:
    mn = main_net_yi * 1e8 if main_net_yi is not None else None
    amt = same_scope_yi * 1e8
    nr = net_inflow_ratio if net_inflow_ratio is not None else ((mn / amt) if (mn is not None and amt > 0) else None)

    def _pack_leader(item: tuple[str, str, float, bool] | None) -> dict[str, Any] | None:
        if item is None:
            return None
        code, name, pct, is_zt = item
        return {
            "stock_code": code,
            "stock_name": name,
            "board": "SH_MAIN",
            "pct_change": pct,
            "amount": 5e8,
            "main_net_amount": 1e8,
            "turnover": 3.0,
            "is_limit_up": is_zt,
        }

    return {
        "source": "tdx",
        "sector_type": sector_type,
        "sector_id": sector_id,
        "sector_name": sector_name,
        "trade_date": trade_date,
        "member_count": 20,
        "quoted_count": int(round(20 * quote_coverage)),
        "active_count": int(round(20 * quote_coverage)),
        "suspended_count": 0,
        "quote_coverage": quote_coverage,
        "capital_valid_count": 0 if mn is None else 19,
        "capital_coverage": 0.0 if mn is None else capital_coverage,
        "main_net_amount": mn,
        "same_scope_amount": 0.0 if mn is None else amt,
        "total_active_amount": amt,
        "net_inflow_ratio": nr,
        "equal_weight_pct": equal_weight_pct,
        "relative_strength_pct": relative_strength_pct,
        "up_count": int(round(20 * up_ratio)) if up_ratio is not None else None,
        "down_count": int(round(20 * (1.0 - up_ratio))) if up_ratio is not None else None,
        "flat_count": 0,
        "up_ratio": up_ratio,
        "limit_up_count": limit_up_count,
        "limit_up_density": limit_up_count / 20.0,
        "capital_inflow_breadth": 0.60 if (mn is not None and mn > 0) else (0.30 if mn is not None else None),
        "top3_positive_concentration": top3_conc,
        "leaders": {
            "gain_leader": _pack_leader(gain_leader),
            "capital_leader": _pack_leader(capital_leader or gain_leader),
            "turnover_core": _pack_leader(turnover_core or gain_leader),
        },
        "delta_main_net_amount": delta_main_net_yi * 1e8 if delta_main_net_yi is not None else None,
        "delta_net_inflow_ratio": (delta_main_net_yi * 1e8 / amt) if (delta_main_net_yi is not None and amt > 0) else None,
        "delta_relative_strength_pct": delta_rs_pct,
        "delta_status": delta_status,
        "server_update_date": trade_date,
        "server_update_time": "15:00:00",
    }


def _filler_universe(trade_date: date, *, count: int = 8, start_id: int = 100) -> list[dict[str, Any]]:
    """Create mid-pack neutral sectors so top-20% / top-30% cross-sectional ranks are well-defined."""
    out: list[dict[str, Any]] = []
    for i in range(count):
        # Spread from -0.6亿 to +0.8亿
        mn = -0.6 + 0.2 * i
        out.append(
            _row(
                f"88{start_id + i:04d}",
                f"中性板块{i}",
                trade_date,
                main_net_yi=mn,
                same_scope_yi=40.0,
                equal_weight_pct=0.1,
                relative_strength_pct=-0.1,
                up_ratio=0.48,
                limit_up_count=0,
                gain_leader=(f"60{start_id + i:04d}", f"个股{i}", 1.5, False),
            )
        )
    return out


def test_five_roles_and_neutral_watch_end_to_end():
    t1 = date(2026, 12, 16)
    t2 = date(2026, 12, 17)

    # Prior day history for 10 sectors
    hist_hy = [
        # S_MAIN: flat yesterday, strong mainline today
        _row("S_MAIN", "主线板块", t1, main_net_yi=0.2, equal_weight_pct=0.2, up_ratio=0.50),
        # S_RELAY: strong inflow yesterday + sustained inflow today (rank top 30%, NOT top 20% or gain < 0.5)
        _row("S_RELAY", "接力板块", t1, main_net_yi=1.2, equal_weight_pct=0.4, up_ratio=0.52),
        # S_EBB: strong yesterday -> weakening & pulling back today
        _row("S_EBB", "退潮板块", t1, main_net_yi=4.0, equal_weight_pct=2.2, up_ratio=0.75),
        # S_CRASH: strong yesterday with leader 300001 -> crashes today with prior leader dropping -5%
        _row(
            "S_CRASH",
            "杀跌板块",
            t1,
            main_net_yi=3.5,
            equal_weight_pct=2.5,
            up_ratio=0.80,
            gain_leader=("300001", "前期龙头", 10.0, True),
        ),
        # S_REPAIR: ebbed yesterday -> turns positive & broad rebound today (not top 20% mainline)
        _row("S_REPAIR", "修复板块", t1, main_net_yi=-2.0, equal_weight_pct=-1.5, up_ratio=0.30),
        # S_NEUT: dull both days
        _row("S_NEUT", "观察板块", t1, main_net_yi=0.0, equal_weight_pct=0.0, up_ratio=0.48),
    ] + _filler_universe(t1, count=4)

    cur_hy = [
        # Top 1 inflow (+10亿 / 20亿 = +50%), gain +2.5%, up 75%, limit_up=1 -> mainline
        _row("S_MAIN", "主线板块", t2, main_net_yi=10.0, equal_weight_pct=2.5, relative_strength_pct=2.0, up_ratio=0.75, limit_up_count=1, gain_leader=("600100", "主线龙", 10.0, True)),
        # Top 2 inflow (+3亿 / 20亿 = 15%, rank 2/10 -> 1/9=11.1% <= 30%), gain +0.3% (< 0.5% so NOT mainline), sustained 2d inflow, RS +0.4%, leader +4% -> rotation_relay
        _row("S_RELAY", "接力板块", t2, main_net_yi=3.0, equal_weight_pct=0.3, relative_strength_pct=0.4, up_ratio=0.52, limit_up_count=0, gain_leader=("600200", "接力龙", 4.0, False)),
        # Outflow -1.0亿, gain -0.8% (pulled back from +2.2%), up 40% (pulled back from 75%), recent 5d strong -> ebbing
        _row("S_EBB", "退潮板块", t2, main_net_yi=-1.0, equal_weight_pct=-0.8, relative_strength_pct=-1.0, up_ratio=0.40),
        # Worst outflow (-8亿 / 20亿 = -40%, outflow rank 1/10 -> 0% <= 20%), drop -3.0%, up 20% <= 25%, prior leader 300001 drops -5.5% -> ebbing_crash
        _row("S_CRASH", "杀跌板块", t2, main_net_yi=-8.0, equal_weight_pct=-3.0, relative_strength_pct=-3.5, up_ratio=0.20, gain_leader=("300009", "抗跌股", 0.5, False)),
        # Turned negative (-2亿) -> positive (+0.5亿), gain +0.8%, up 55% >= 50%, recent 5d ebbed -> repair_trial
        _row("S_REPAIR", "修复板块", t2, main_net_yi=0.5, same_scope_yi=30.0, equal_weight_pct=0.8, relative_strength_pct=0.3, up_ratio=0.55, gain_leader=("600500", "修复股", 2.0, False)),
        # Neutral
        _row("S_NEUT", "观察板块", t2, main_net_yi=0.0, equal_weight_pct=0.0, relative_strength_pct=-0.2, up_ratio=0.45, gain_leader=("600600", "平盘股", 1.0, False)),
    ] + _filler_universe(t2, count=4)

    stock_quotes = {
        "300001": {"stock_name": "前期龙头", "pct_change": -0.055, "is_limit_down": False},
    }

    judged = judge_sector_capital_batch(
        current_by_type={"industry": cur_hy, "concept": []},
        history_by_type={"industry": hist_hy, "concept": []},
        stock_quotes=stock_quotes,
        trade_date=t2,
        mode="close",
    )
    by_id = {j.sector_id: j for j in judged.by_type["industry"]}

    assert by_id["S_MAIN"].role == ROLE_MAINLINE
    assert by_id["S_MAIN"].role_label == "主线"
    assert by_id["S_MAIN"].fermenting is True

    assert by_id["S_RELAY"].role == ROLE_ROTATION_RELAY
    assert by_id["S_RELAY"].role_label == "轮动接力"
    assert by_id["S_RELAY"].consecutive_inflow_days == 2

    assert by_id["S_EBB"].role == ROLE_EBBING
    assert by_id["S_EBB"].role_label == "退潮中"

    assert by_id["S_CRASH"].role == ROLE_EBBING_CRASH
    assert by_id["S_CRASH"].role_label == "退潮杀跌"
    # S_CRASH was also strong on T-1, so it matched BOTH ebbing_crash and ebbing -> priority picks ebbing_crash!
    assert by_id["S_CRASH"].conflict_resolved is True
    assert by_id["S_CRASH"].matched_roles == (ROLE_EBBING_CRASH, ROLE_EBBING)
    assert by_id["S_CRASH"].secondary_roles == (ROLE_EBBING,)

    assert by_id["S_REPAIR"].role == ROLE_REPAIR_TRIAL
    assert by_id["S_REPAIR"].role_label == "修复试错"

    assert by_id["S_NEUT"].role == ROLE_NEUTRAL_WATCH
    assert by_id["S_NEUT"].role_label == "中性观察"


def test_conflict_priority_order_and_secondary_evidence_retention():
    t1 = date(2026, 12, 16)
    t2 = date(2026, 12, 17)

    # Case 1: mainline vs repair_trial vs rotation_relay (all 3 match -> mainline wins!)
    hist = [
        _row("CONFLICT_1", "强修复主线", t1, main_net_yi=-3.0, equal_weight_pct=-1.8, up_ratio=0.25),
        _row("CONFLICT_2", "修复接力", t1, main_net_yi=-2.0, equal_weight_pct=-1.5, up_ratio=0.30),
        _row("CONFLICT_3", "强衰减接力", t1, main_net_yi=12.0, equal_weight_pct=3.5, up_ratio=0.85),
    ] + _filler_universe(t1, count=7)

    cur = [
        # Intraday positive delta + turned from -3亿 to +12亿 -> matches mainline + repair_trial + rotation_relay
        _row(
            "CONFLICT_1",
            "强修复主线",
            t2,
            main_net_yi=12.0,
            equal_weight_pct=2.2,
            relative_strength_pct=1.8,
            up_ratio=0.72,
            limit_up_count=2,
            delta_main_net_yi=1.5,
            delta_rs_pct=0.4,
            delta_status="ok",
        ),
        # Rank 2/10 (top 11.1% <= 30%), gain +0.4% (< 0.5% so NOT mainline), turned -2亿 -> +4亿, up 55%, RS +0.3%, intraday delta +0.5亿, leader +4% -> matches repair_trial + rotation_relay
        _row(
            "CONFLICT_2",
            "修复接力",
            t2,
            main_net_yi=4.0,
            equal_weight_pct=0.4,
            relative_strength_pct=0.3,
            up_ratio=0.55,
            limit_up_count=0,
            gain_leader=("600201", "龙头2", 4.0, False),
            delta_main_net_yi=0.5,
            delta_rs_pct=0.2,
            delta_status="ok",
        ),
        # Rank 3/10 (2/9=22.2% <= 30%), inflow weakened from +12亿 -> +3亿 (75% shrink), gain pulled back 3.5% -> 0.2%, up 85% -> 45%, still 2d inflow + RS +0.2% + leader 3.5% -> matches ebbing + rotation_relay
        _row(
            "CONFLICT_3",
            "强衰减接力",
            t2,
            main_net_yi=3.0,
            equal_weight_pct=0.2,
            relative_strength_pct=0.2,
            up_ratio=0.45,
            limit_up_count=0,
            gain_leader=("600301", "龙头3", 3.5, False),
            delta_main_net_yi=-0.2,
            delta_rs_pct=-0.1,
            delta_status="ok",
        ),
    ] + _filler_universe(t2, count=7)

    judged = judge_sector_capital_batch(
        current_by_type={"industry": cur, "concept": []},
        history_by_type={"industry": hist, "concept": []},
        trade_date=t2,
        mode="intraday",
    )
    by_id = {j.sector_id: j for j in judged.by_type["industry"]}

    assert ROLE_PRIORITY == (
        ROLE_EBBING_CRASH,
        ROLE_MAINLINE,
        ROLE_REPAIR_TRIAL,
        ROLE_EBBING,
        ROLE_ROTATION_RELAY,
    )

    c1 = by_id["CONFLICT_1"]
    assert c1.role == ROLE_MAINLINE
    assert c1.matched_roles == (ROLE_MAINLINE, ROLE_REPAIR_TRIAL, ROLE_ROTATION_RELAY)
    assert c1.secondary_roles == (ROLE_REPAIR_TRIAL, ROLE_ROTATION_RELAY)
    assert c1.conflict_resolved is True
    assert "主线" in (c1.conflict_note or "")
    assert "修复试错" in (c1.conflict_note or "")
    assert c1.role_evaluations[ROLE_REPAIR_TRIAL].matched is True
    assert c1.role_evaluations[ROLE_ROTATION_RELAY].matched is True

    c2 = by_id["CONFLICT_2"]
    assert c2.role == ROLE_REPAIR_TRIAL
    assert c2.matched_roles == (ROLE_REPAIR_TRIAL, ROLE_ROTATION_RELAY)
    assert c2.conflict_resolved is True

    c3 = by_id["CONFLICT_3"]
    assert c3.role == ROLE_EBBING
    assert c3.matched_roles == (ROLE_EBBING, ROLE_ROTATION_RELAY)
    assert c3.conflict_resolved is True


def test_threshold_boundaries_for_roles_and_realtime_signals():
    t1 = date(2026, 12, 16)
    t2 = date(2026, 12, 17)

    # 1. Exact mainline boundaries: gain 0.50 vs 0.49, up_ratio 0.55 vs 0.549, leader 5.0 vs 4.99
    cur_main = [
        _row("M_PASS", "主线刚好达标", t2, main_net_yi=5.0, equal_weight_pct=0.50, up_ratio=0.55, limit_up_count=0, gain_leader=("600001", "龙", 5.0, False)),
        _row("M_GAIN_LOW", "涨幅差一点", t2, main_net_yi=5.0, equal_weight_pct=0.49, up_ratio=0.55, limit_up_count=0, gain_leader=("600002", "龙", 5.0, False)),
        _row("M_UP_LOW", "上涨比差一点", t2, main_net_yi=5.0, equal_weight_pct=0.50, up_ratio=0.549, limit_up_count=0, gain_leader=("600003", "龙", 5.0, False)),
        _row("M_LEAD_LOW", "龙头差一点", t2, main_net_yi=5.0, equal_weight_pct=0.50, up_ratio=0.55, limit_up_count=0, gain_leader=("600004", "龙", 4.99, False)),
        _row("M_ST_ZT", "ST涨停也算", t2, main_net_yi=5.0, equal_weight_pct=0.50, up_ratio=0.55, limit_up_count=1, gain_leader=("600005", "ST龙", 4.98, True)),
    ] + _filler_universe(t2, count=20)
    # Note: 5 ties at 5.0亿 out of 25 -> strictly_better=0 -> top_pct=0.0 <= 0.20 for all 5!

    j_main = judge_sector_capital_batch(current_by_type={"industry": cur_main, "concept": []}, trade_date=t2, mode="close")
    m_map = {j.sector_id: j for j in j_main.by_type["industry"]}
    assert m_map["M_PASS"].role == ROLE_MAINLINE
    assert m_map["M_ST_ZT"].role == ROLE_MAINLINE
    assert m_map["M_GAIN_LOW"].role == ROLE_NEUTRAL_WATCH
    assert m_map["M_UP_LOW"].role == ROLE_NEUTRAL_WATCH
    assert m_map["M_LEAD_LOW"].role == ROLE_NEUTRAL_WATCH

    # 2. Exact real-time signal gain boundaries:
    #    capital_leading: [-0.50, 0.60), top3_conc <= 0.75
    #    warming:         [0.60, 2.00), up_ratio >= 0.55, delta_mn > 0, delta_rs > 0
    #    fermenting:      [2.00, +inf), up_ratio >= 0.70, leader >= 7.0 or zt >= 1
    cur_sig = [
        _row("FERM_EDGE", "发酵下边界", t2, main_net_yi=4.0, equal_weight_pct=2.00, up_ratio=0.70, limit_up_count=0, gain_leader=("600010", "领", 7.0, False), delta_main_net_yi=0.5, delta_rs_pct=0.2, delta_status="ok"),
        _row("WARM_HI", "升温上边界", t2, main_net_yi=4.0, equal_weight_pct=1.99, up_ratio=0.55, delta_main_net_yi=0.1, delta_rs_pct=0.01, delta_status="ok"),
        _row("WARM_LO", "升温下边界", t2, main_net_yi=4.0, equal_weight_pct=0.60, up_ratio=0.55, delta_main_net_yi=0.1, delta_rs_pct=0.01, delta_status="ok"),
        _row("WARM_NO_DRS", "升温RS未改善", t2, main_net_yi=4.0, equal_weight_pct=1.00, up_ratio=0.60, delta_main_net_yi=0.1, delta_rs_pct=0.0, delta_status="ok"),
        _row("LEAD_HI", "资金先行上界", t2, main_net_yi=5.0, equal_weight_pct=0.59, top3_conc=0.75, delta_main_net_yi=0.2, delta_rs_pct=0.1, delta_status="ok"),
        _row("LEAD_LO", "资金先行下界", t2, main_net_yi=5.0, equal_weight_pct=-0.50, top3_conc=0.75, delta_main_net_yi=0.2, delta_rs_pct=0.1, delta_status="ok"),
        _row("LEAD_BELOW", "涨幅低于下界", t2, main_net_yi=5.0, equal_weight_pct=-0.51, top3_conc=0.50, delta_main_net_yi=0.2, delta_rs_pct=0.1, delta_status="ok"),
        _row("LEAD_CONC", "过度集中剔除", t2, main_net_yi=5.0, equal_weight_pct=0.20, top3_conc=0.76, delta_main_net_yi=0.2, delta_rs_pct=0.1, delta_status="ok"),
    ] + _filler_universe(t2, count=20)

    j_sig = judge_sector_capital_batch(current_by_type={"industry": cur_sig, "concept": []}, trade_date=t2, mode="intraday")
    s_map = {j.sector_id: j for j in j_sig.by_type["industry"]}

    assert s_map["FERM_EDGE"].fermenting is True
    assert s_map["FERM_EDGE"].warming is False  # 2.00 is exclusive upper bound of warming
    assert s_map["WARM_HI"].warming is True
    assert s_map["WARM_HI"].fermenting is False
    assert s_map["WARM_LO"].warming is True
    assert s_map["WARM_LO"].capital_leading is False  # 0.60 is exclusive upper bound of capital_leading
    assert s_map["WARM_NO_DRS"].warming is False
    assert s_map["LEAD_HI"].capital_leading is True
    assert s_map["LEAD_LO"].capital_leading is True
    assert s_map["LEAD_BELOW"].capital_leading is False
    assert s_map["LEAD_CONC"].capital_leading is False

    # 3. Exact crash boundaries: drop -2.0 vs -1.99, up_ratio 0.25 vs 0.251, prior leader -3.0 vs -2.99
    hist_c = [
        _row("C_PASS", "杀跌达标", t1, main_net_yi=2.0, gain_leader=("300101", "前龙1", 9.0, False)),
        _row("C_DROP_SHORT", "跌幅不足", t1, main_net_yi=2.0, gain_leader=("300102", "前龙2", 9.0, False)),
        _row("C_UP_HIGH", "上涨比超标", t1, main_net_yi=2.0, gain_leader=("300103", "前龙3", 9.0, False)),
        _row("C_LEADER_HOLD", "前龙抗跌", t1, main_net_yi=2.0, gain_leader=("300104", "前龙4", 9.0, False)),
    ] + _filler_universe(t1, count=16)
    cur_c = [
        _row("C_PASS", "杀跌达标", t2, main_net_yi=-8.0, equal_weight_pct=-2.00, up_ratio=0.25, gain_leader=("600901", "他", 0.0, False)),
        _row("C_DROP_SHORT", "跌幅不足", t2, main_net_yi=-8.0, equal_weight_pct=-1.99, up_ratio=0.25, gain_leader=("600902", "他", 0.0, False)),
        _row("C_UP_HIGH", "上涨比超标", t2, main_net_yi=-8.0, equal_weight_pct=-2.00, up_ratio=0.251, gain_leader=("600903", "他", 0.0, False)),
        _row("C_LEADER_HOLD", "前龙抗跌", t2, main_net_yi=-8.0, equal_weight_pct=-2.50, up_ratio=0.20, gain_leader=("600904", "他", 0.0, False)),
    ] + _filler_universe(t2, count=16)
    quotes_c = {
        "300101": {"pct_change": -0.030, "is_limit_down": False},
        "300102": {"pct_change": -0.050, "is_limit_down": False},
        "300103": {"pct_change": -0.050, "is_limit_down": False},
        "300104": {"pct_change": -0.0299, "is_limit_down": False},
    }
    j_c = judge_sector_capital_batch(
        current_by_type={"industry": cur_c, "concept": []},
        history_by_type={"industry": hist_c, "concept": []},
        stock_quotes=quotes_c,
        trade_date=t2,
        mode="close",
    )
    c_map = {j.sector_id: j for j in j_c.by_type["industry"]}
    assert c_map["C_PASS"].role == ROLE_EBBING_CRASH
    assert c_map["C_DROP_SHORT"].role != ROLE_EBBING_CRASH
    assert c_map["C_UP_HIGH"].role != ROLE_EBBING_CRASH
    assert c_map["C_LEADER_HOLD"].role != ROLE_EBBING_CRASH
    assert c_map["C_LEADER_HOLD"].role_evaluations[ROLE_EBBING_CRASH].checks[-1].status == "fail"


def test_insufficient_history_and_missing_data_never_zero_fill():
    t_day = date(2026, 12, 17)
    cur = [
        # Warming-shaped & capital-leading-shaped but NO intraday delta (single snapshot)
        _row("WARM_NO_HIST", "升温缺短时", t_day, main_net_yi=5.0, equal_weight_pct=1.2, up_ratio=0.65, delta_status="insufficient_history"),
        _row("LEAD_STALE", "先行快照停滞", t_day, main_net_yi=5.0, equal_weight_pct=0.2, up_ratio=0.55, top3_conc=0.40, delta_status="stale_unchanged"),
        # Crash-shaped but 0 days of history -> cannot confirm prior strong leader pullback
        _row("CRASH_NO_HIST", "杀跌缺历史", t_day, main_net_yi=-8.0, equal_weight_pct=-3.5, up_ratio=0.15),
        # Missing capital (e.g. pure BSE or missing field) -> NEVER zero-filled
        _row("CAP_MISS", "资金缺失", t_day, main_net_yi=None, equal_weight_pct=3.0, up_ratio=0.80, limit_up_count=2),
        # Missing price/breadth (all suspended)
        _row("PRICE_MISS", "行情缺失", t_day, main_net_yi=None, equal_weight_pct=None, relative_strength_pct=None, up_ratio=None, top3_conc=None, gain_leader=None),
        # Low quote coverage warning
        _row("LOW_COV", "低覆盖", t_day, main_net_yi=4.0, equal_weight_pct=1.0, up_ratio=0.60, quote_coverage=0.75, capital_coverage=0.70),
    ]

    judged = judge_sector_capital_batch(
        current_by_type={"industry": cur, "concept": []},
        history_by_type={"industry": [], "concept": []},
        trade_date=t_day,
        mode="intraday",
    )
    by_id = {j.sector_id: j for j in judged.by_type["industry"]}

    # Short-term history insufficient -> warming & capital_leading MUST NOT trigger, status == insufficient_history
    w = by_id["WARM_NO_HIST"]
    assert w.warming is False
    assert w.signal_evaluations[SIGNAL_WARMING].status == "insufficient_history"
    assert w.history_status == "insufficient"
    assert w.evolution_tags == ()

    cl = by_id["LEAD_STALE"]
    assert cl.capital_leading is False
    assert cl.signal_evaluations[SIGNAL_CAPITAL_LEADING].status == "insufficient_history"

    cr = by_id["CRASH_NO_HIST"]
    assert cr.role == ROLE_NEUTRAL_WATCH
    assert cr.role_evaluations[ROLE_EBBING_CRASH].status == "insufficient_history"
    assert cr.role_evaluations[ROLE_EBBING].status == "insufficient_history"

    # Missing capital excluded from ranking denominator (4 valid sectors out of 6)
    cm = by_id["CAP_MISS"]
    assert cm.capital_strength is None
    assert cm.role == ROLE_NEUTRAL_WATCH
    assert cm.fermenting is False
    assert cm.signal_evaluations[SIGNAL_FERMENTING].status == "missing_data"
    assert any("主力净额缺失" in msg for msg in cm.data_quality_warnings)
    assert w.capital_strength is not None and w.capital_strength.valid_sector_count == 4

    pm = by_id["PRICE_MISS"]
    assert pm.role == ROLE_NEUTRAL_WATCH
    assert pm.capital_strength is None
    assert pm.role_evaluations[ROLE_MAINLINE].status == "missing_data"

    lc = by_id["LOW_COV"]
    assert any("行情覆盖率偏低" in msg for msg in lc.data_quality_warnings)
    assert any("资金覆盖率偏低" in msg for msg in lc.data_quality_warnings)


def test_five_day_evolution_tags_and_partial_history_gating():
    days = [date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16)]
    today = date(2026, 12, 17)

    hist: list[dict[str, Any]] = []
    for idx, d in enumerate(days):
        # S_NEW: quiet all 5 days -> mainline today => 新启动
        hist.append(_row("S_NEW", "新启动板块", d, main_net_yi=-0.2, equal_weight_pct=-0.1, up_ratio=0.45))
        # S_CONT: strong on days[3] and days[4] -> strong today => 延续(3日)
        if idx >= 3:
            hist.append(_row("S_CONT", "延续板块", d, main_net_yi=5.0, equal_weight_pct=2.0, up_ratio=0.70))
        else:
            hist.append(_row("S_CONT", "延续板块", d, main_net_yi=0.1, equal_weight_pct=0.1, up_ratio=0.50))
        # S_RESTR: strong on days[2], weak/ebbing on days[4] -> strong today => 再度走强 + 弱转强
        if idx == 2:
            hist.append(_row("S_RESTR", "再度走强板块", d, main_net_yi=6.0, equal_weight_pct=2.4, up_ratio=0.75))
        elif idx == 4:
            hist.append(_row("S_RESTR", "再度走强板块", d, main_net_yi=-2.5, equal_weight_pct=-1.2, up_ratio=0.30))
        else:
            hist.append(_row("S_RESTR", "再度走强板块", d, main_net_yi=0.1, equal_weight_pct=0.1, up_ratio=0.50))
        # S_PARTIAL: only appears on last 2 days (quiet) -> partial history MUST NOT emit 新启动
        if idx >= 3:
            hist.append(_row("S_PARTIAL", "历史不足板块", d, main_net_yi=-0.1, equal_weight_pct=0.0, up_ratio=0.45))
        hist.extend(_filler_universe(d, count=6))

    cur = [
        _row("S_NEW", "新启动板块", today, main_net_yi=8.0, equal_weight_pct=2.2, up_ratio=0.75, limit_up_count=1),
        _row("S_CONT", "延续板块", today, main_net_yi=8.0, equal_weight_pct=1.8, up_ratio=0.68, limit_up_count=1),
        _row("S_RESTR", "再度走强板块", today, main_net_yi=8.0, equal_weight_pct=2.5, up_ratio=0.72, limit_up_count=1),
        _row("S_PARTIAL", "历史不足板块", today, main_net_yi=8.0, equal_weight_pct=2.0, up_ratio=0.70, limit_up_count=1),
    ] + _filler_universe(today, count=16)

    judged = judge_sector_capital_batch(
        current_by_type={"industry": cur, "concept": []},
        history_by_type={"industry": hist, "concept": []},
        trade_date=today,
        mode="close",
    )
    by_id = {j.sector_id: j for j in judged.by_type["industry"]}

    assert by_id["S_NEW"].history_status == "sufficient"
    assert [t.code for t in by_id["S_NEW"].evolution_tags] == [TAG_NEW_LAUNCH]

    assert [t.code for t in by_id["S_CONT"].evolution_tags] == [TAG_CONTINUATION]
    assert "3个交易日" in by_id["S_CONT"].evolution_tags[0].evidence

    restr_codes = {t.code for t in by_id["S_RESTR"].evolution_tags}
    assert TAG_RE_STRENGTHEN in restr_codes
    assert TAG_WEAK_TO_STRONG in restr_codes

    # Partial history (2/5 days) explicitly blocks new_launch and notes partial history
    sp = by_id["S_PARTIAL"]
    assert sp.history_days == 2
    assert sp.history_status == "partial"
    assert TAG_NEW_LAUNCH not in {t.code for t in sp.evolution_tags}
    assert "2/5日" in sp.history_note


def test_industry_and_concept_ranked_strictly_separately():
    t_day = date(2026, 12, 17)
    # Industry has small net flow (+1亿 is #1 in HY), Concept has huge overlapping flows (+50亿 is #1 in GN)
    hy = [
        _row("HY1", "小行业第一", t_day, sector_type="industry", main_net_yi=1.0, equal_weight_pct=1.5, up_ratio=0.65, limit_up_count=1),
        _row("HY2", "小行业二", t_day, sector_type="industry", main_net_yi=-0.5, equal_weight_pct=-0.2, up_ratio=0.40),
        _row("HY3", "小行业三", t_day, sector_type="industry", main_net_yi=-1.0, equal_weight_pct=-0.5, up_ratio=0.35),
        _row("HY4", "小行业四", t_day, sector_type="industry", main_net_yi=-1.5, equal_weight_pct=-0.8, up_ratio=0.30),
        _row("HY5", "小行业五", t_day, sector_type="industry", main_net_yi=-2.0, equal_weight_pct=-1.0, up_ratio=0.25),
    ]
    gn = [
        _row("GN1", "大概念一", t_day, sector_type="concept", main_net_yi=50.0, same_scope_yi=500.0, equal_weight_pct=1.8, up_ratio=0.68, limit_up_count=2),
        _row("GN2", "大概念二", t_day, sector_type="concept", main_net_yi=30.0, same_scope_yi=400.0, equal_weight_pct=1.2, up_ratio=0.60, limit_up_count=1),
        _row("GN3", "大概念三", t_day, sector_type="concept", main_net_yi=20.0, same_scope_yi=350.0, equal_weight_pct=0.8, up_ratio=0.55),
        _row("GN4", "大概念四", t_day, sector_type="concept", main_net_yi=10.0, same_scope_yi=300.0, equal_weight_pct=0.5, up_ratio=0.52),
        _row("GN5", "大概念五", t_day, sector_type="concept", main_net_yi=1.0, same_scope_yi=300.0, equal_weight_pct=0.1, up_ratio=0.48),
    ]

    judged = judge_sector_capital_batch(
        current_by_type={"industry": hy, "concept": gn},
        trade_date=t_day,
        mode="close",
    )
    hy1 = {j.sector_id: j for j in judged.by_type["industry"]}["HY1"]
    gn5 = {j.sector_id: j for j in judged.by_type["concept"]}["GN5"]

    # Both have +1亿 net inflow, yet HY1 is #1/5 (mainline) while GN5 is #5/5 (neutral_watch)
    assert hy1.capital_strength.inflow_rank == 1
    assert hy1.role == ROLE_MAINLINE
    assert gn5.capital_strength.inflow_rank == 5
    assert gn5.role == ROLE_NEUTRAL_WATCH


def test_duckdb_close_role_persistence_pit_stock_daily_and_readonly_intraday(tmp_path: Path):
    db_path = tmp_path / "m4_2_test.duckdb"
    t1 = date(2026, 12, 16)
    t2 = date(2026, 12, 17)
    obs1 = datetime(2026, 12, 16, 16, 5, tzinfo=SHANGHAI)
    obs2 = datetime(2026, 12, 17, 16, 5, tzinfo=SHANGHAI)

    repo = SectorRepository(db_path)
    try:
        # Seed sector_capital_daily on T1 and T2 (HY: 5 sectors, GN: 1 sector)
        def _daily_db_row(r: dict[str, Any], obs: datetime) -> dict[str, Any]:
            d = dict(r)
            d["fetched_at"] = obs
            d["available_at"] = datetime(r["trade_date"].year, r["trade_date"].month, r["trade_date"].day, 16, 0, tzinfo=SHANGHAI)
            d["pit_status"] = "pit_exact"
            d["status"] = "final"
            return d

        t1_rows = [
            _daily_db_row(_row("881001", "行业主线", t1, main_net_yi=1.0, equal_weight_pct=0.8, up_ratio=0.58), obs1),
            _daily_db_row(_row("881002", "行业杀跌", t1, main_net_yi=4.0, equal_weight_pct=2.2, up_ratio=0.75, gain_leader=("300555", "前强股", 10.0, True)), obs1),
            _daily_db_row(_row("881003", "行业三", t1, main_net_yi=0.1, equal_weight_pct=0.1, up_ratio=0.50), obs1),
            _daily_db_row(_row("881004", "行业四", t1, main_net_yi=-0.1, equal_weight_pct=-0.1, up_ratio=0.45), obs1),
            _daily_db_row(_row("881005", "行业五", t1, main_net_yi=-0.2, equal_weight_pct=-0.2, up_ratio=0.42), obs1),
            _daily_db_row(_row("880001", "概念主线", t1, sector_type="concept", main_net_yi=2.0, equal_weight_pct=1.0, up_ratio=0.60), obs1),
        ]
        t2_rows = [
            _daily_db_row(_row("881001", "行业主线", t2, main_net_yi=8.0, equal_weight_pct=2.5, up_ratio=0.80, limit_up_count=2), obs2),
            _daily_db_row(_row("881002", "行业杀跌", t2, main_net_yi=-7.0, equal_weight_pct=-3.2, up_ratio=0.18, gain_leader=("600888", "抗跌股", 0.5, False)), obs2),
            _daily_db_row(_row("881003", "行业三", t2, main_net_yi=0.2, equal_weight_pct=0.1, up_ratio=0.50), obs2),
            _daily_db_row(_row("881004", "行业四", t2, main_net_yi=-0.2, equal_weight_pct=-0.1, up_ratio=0.48), obs2),
            _daily_db_row(_row("881005", "行业五", t2, main_net_yi=-0.4, equal_weight_pct=-0.3, up_ratio=0.45), obs2),
            _daily_db_row(_row("880001", "概念主线", t2, sector_type="concept", main_net_yi=10.0, equal_weight_pct=2.8, up_ratio=0.82, limit_up_count=2), obs2),
        ]
        repo.upsert_sector_capital_daily(t1_rows)
        repo.upsert_sector_capital_daily(t2_rows)

        # Seed stock_daily for prior leader 300555 on T2: pct_change = -0.06 (-6.0%) -> verifies unit conversion!
        repo.upsert_stock_daily([
            {
                "source": "tdx",
                "stock_code": "300555",
                "trade_date": t2,
                "stock_name": "前强股",
                "market": 0,
                "open": 10.0,
                "high": 10.1,
                "low": 9.3,
                "close": 9.4,
                "pre_close": 10.0,
                "pct_change": -0.06,
                "volume": 100000.0,
                "amount": 9.5e7,
                "is_st": False,
                "is_suspended": False,
                "is_limit_up": False,
                "is_limit_down": False,
                "fetched_at": obs2,
                "available_at": datetime(2026, 12, 17, 16, 0, tzinfo=SHANGHAI),
                "status": "final",
            }
        ])

        # Pre-16:00 persist MUST be rejected
        judged_early, res_early = evaluate_close_sector_capital_judgment(
            repo,
            trade_date=t2,
            as_of=datetime(2026, 12, 17, 15, 30, tzinfo=SHANGHAI),
            persist=True,
        )
        # Note: sector_capital_daily on T2 has available_at=16:00, so pre-16:00 PIT query returns empty
        assert judged_early is None
        assert res_early["written"] is False

        # Post-16:00 evaluation + persistence succeeds & tracks 300555 via stock_daily
        judged_c, res_c = evaluate_close_sector_capital_judgment(
            repo,
            trade_date=t2,
            as_of=datetime(2026, 12, 17, 16, 15, tzinfo=SHANGHAI),
            persist=True,
        )
        assert judged_c is not None
        assert res_c["written"] is True
        assert res_c["industry_rows"] == 5
        assert res_c["concept_rows"] == 1

        hy_map = {j.sector_id: j for j in judged_c.by_type["industry"]}
        assert hy_map["881001"].role == ROLE_MAINLINE
        assert hy_map["881002"].role == ROLE_EBBING_CRASH
        assert "前强股" in hy_map["881002"].role_evaluations[ROLE_EBBING_CRASH].summary
        assert "-6.00%" in hy_map["881002"].role_evaluations[ROLE_EBBING_CRASH].summary

        # PIT visibility on sector_capital_role_daily
        assert repo.sector_capital_roles_on_date("tdx", "industry", t2, as_of=datetime(2026, 12, 17, 15, 59, tzinfo=SHANGHAI)) == []
        loaded = repo.sector_capital_roles_on_date("tdx", "industry", t2, as_of=datetime(2026, 12, 17, 16, 5, tzinfo=SHANGHAI))
        assert len(loaded) == 5
        loaded_by_id = {r["sector_id"]: r for r in loaded}
        assert loaded_by_id["881001"]["role"] == ROLE_MAINLINE
        assert loaded_by_id["881002"]["role"] == ROLE_EBBING_CRASH
        assert loaded_by_id["881002"]["conflict_resolved"] is True

        # Seed PIT members for read-only intraday test below
        repo.upsert_sector_members_snapshot([
            {"source": "tdx", "sector_type": "industry", "sector_id": "881001", "stock_code": "600519", "trade_date": t2, "observed_at": obs2, "available_at": obs2},
            {"source": "tdx", "sector_type": "concept", "sector_id": "880001", "stock_code": "600519", "trade_date": t2, "observed_at": obs2, "available_at": obs2},
        ])
        repo.db.executemany(
            "INSERT INTO sector_info VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("tdx", "industry", "881001", "行业主线", t1, t2),
                ("tdx", "concept", "880001", "概念主线", t1, t2),
            ],
        )
    finally:
        repo.close()

    # Intraday evaluation on T3 MUST remain strictly read-only (DuckDB file untouched)
    mtime_before = db_path.stat().st_mtime_ns
    ro_repo = SectorRepository(db_path, read_only=True)
    try:
        t3 = date(2026, 12, 18)
        snap = IntradayMarketSnapshot(
            quote_time=datetime(2026, 12, 18, 10, 30, tzinfo=SHANGHAI),
            stock_quotes=(
                {
                    "code": "600519",
                    "name": "贵州茅台",
                    "market": 1,
                    "pre_close": 100.0,
                    "open": 102.0,
                    "high": 106.0,
                    "low": 101.0,
                    "close": 106.0,
                    "vol": 100000.0,
                    "amount": 1e9,
                    "turnover": 1.2,
                    "main_net_amount": 3e8,
                    "server_update_date": 20261218,
                    "server_update_time": 103000,
                },
            ),
            benchmark_close=4000.0,
        )
        batch = build_intraday_sector_capital_snapshot(ro_repo, snap, trade_date=t3, persist_intraday=False)
        judged_intra = evaluate_intraday_sector_capital_judgment(
            ro_repo,
            batch,
            stock_quotes=snap.stock_quotes,
            as_of=datetime(2026, 12, 18, 10, 30, tzinfo=SHANGHAI),
        )
        assert judged_intra.mode == "intraday"
        hy_intra = judged_intra.by_type["industry"][0]
        assert hy_intra.role == ROLE_MAINLINE
        assert hy_intra.history_days == 2
        assert TAG_CONTINUATION in {t.code for t in hy_intra.evolution_tags}
        # Cannot persist intraday batch to close role table
        rej = persist_sector_capital_roles_close(ro_repo, judged_intra)
        assert rej["written"] is False
        assert rej["reason"] == "not_close_mode"
    finally:
        ro_repo.close()
    assert db_path.stat().st_mtime_ns == mtime_before

    # Offline CLI test: sector-capital --mode close --judge --json
    out_json = tmp_path / "judge_cli.json"
    cli_main([
        "sector-capital",
        "--mode", "close",
        "--date", "2026-12-17",
        "--known-at", "2026-12-17T16:20:00+08:00",
        "--db", str(db_path),
        "--judge",
        "--json",
        "--output", str(out_json),
    ])
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["model_version"] == ROLE_MODEL_VERSION
    assert payload["parameters"]["defaults_status"] == "research_unverified_defaults"
    assert payload["types"]["industry"]["role_counts"][ROLE_MAINLINE] == 1
    assert payload["types"]["industry"]["role_counts"][ROLE_EBBING_CRASH] == 1
    assert payload["types"]["industry"]["realtime_boards"]["fermenting"][0]["sector_id"] == "881001"


def test_edge_cases_all_missing_reflow_multitick_and_runner_summary(tmp_path: Path):
    from sector_rotation.services.rotation_runner import _build_sector_capital_summary

    t1 = date(2026, 12, 15)
    t2 = date(2026, 12, 16)
    t3 = date(2026, 12, 17)

    # 1. All sectors missing capital -> zero division guard
    all_miss = [
        _row("M1", "缺失一", t3, main_net_yi=None, equal_weight_pct=1.0, up_ratio=0.60),
        _row("M2", "缺失二", t3, main_net_yi=None, equal_weight_pct=-2.5, up_ratio=0.20),
    ]
    j_miss = judge_sector_capital_batch(current_by_type={"industry": all_miss, "concept": []}, trade_date=t3, mode="close")
    for j in j_miss.by_type["industry"]:
        assert j.role == ROLE_NEUTRAL_WATCH
        assert j.capital_strength is None

    # 2. Repair trial "明显回流" branch (ebbed on T1, shrunk outflow 80% + ratio rebound +4pp on T3)
    hist_reflow = [
        _row("R1", "回流修复", t1, main_net_yi=-4.0, same_scope_yi=50.0, equal_weight_pct=-1.8, up_ratio=0.30),
        _row("R1", "回流修复", t2, main_net_yi=-5.0, same_scope_yi=100.0, equal_weight_pct=-1.0, up_ratio=0.35),
    ] + _filler_universe(t1, count=4) + _filler_universe(t2, count=4)
    cur_reflow = [
        _row("R1", "回流修复", t3, main_net_yi=-1.0, same_scope_yi=100.0, equal_weight_pct=0.4, up_ratio=0.55),
    ] + _filler_universe(t3, count=4)
    j_ref = judge_sector_capital_batch(
        current_by_type={"industry": cur_reflow, "concept": []},
        history_by_type={"industry": hist_reflow, "concept": []},
        trade_date=t3,
        mode="close",
    )
    r1 = {j.sector_id: j for j in j_ref.by_type["industry"]}["R1"]
    assert r1.role == ROLE_REPAIR_TRIAL
    assert "明显回流" in r1.role_evaluations[ROLE_REPAIR_TRIAL].summary

    # 3. Intraday multi-snapshot streak (min_intraday_deltas=2)
    s1 = _row("CL1", "资金先行多tick", t3, main_net_yi=4.0, equal_weight_pct=0.2, top3_conc=0.50, delta_main_net_yi=0.5, delta_rs_pct=0.1, delta_status="ok")
    s1["snapshot_id"] = "20261217T100500"
    s1["captured_at"] = datetime(2026, 12, 17, 10, 5, tzinfo=SHANGHAI)
    s2 = _row("CL1", "资金先行多tick", t3, main_net_yi=5.0, equal_weight_pct=0.3, top3_conc=0.50, delta_main_net_yi=1.0, delta_rs_pct=0.2, delta_status="ok")
    s2["snapshot_id"] = "20261217T101000"
    s2["captured_at"] = datetime(2026, 12, 17, 10, 10, tzinfo=SHANGHAI)

    cfg_2ticks = Config(signal_capital_lead_min_intraday_deltas=2)
    j_1tick = judge_sector_capital_batch(
        current_by_type={"industry": [s2] + _filler_universe(t3, count=5), "concept": []},
        trade_date=t3,
        mode="intraday",
        config=cfg_2ticks,
    )
    assert {j.sector_id: j for j in j_1tick.by_type["industry"]}["CL1"].capital_leading is False

    j_2tick = judge_sector_capital_batch(
        current_by_type={"industry": [s2] + _filler_universe(t3, count=5), "concept": []},
        intraday_series_by_type={"industry": [s1, s2], "concept": []},
        trade_date=t3,
        mode="intraday",
        config=cfg_2ticks,
    )
    cl1 = {j.sector_id: j for j in j_2tick.by_type["industry"]}["CL1"]
    assert cl1.capital_leading is True
    assert cl1.intraday_positive_delta_streak == 2

    # 4. Prior leader missing quotes (strict empty dict) vs sector-core proxy (stock_quotes=None)
    hist_p = [_row("P1", "杀跌代理", t2, main_net_yi=3.0, gain_leader=("300999", "旧龙", 9.0, False))] + _filler_universe(t2, count=5)
    cur_p = [_row("P1", "杀跌代理", t3, main_net_yi=-9.0, equal_weight_pct=-3.0, up_ratio=0.15, gain_leader=("600999", "他", 0.5, False), turnover_core=("600998", "中军", -4.5, False))] + _filler_universe(t3, count=5)

    j_strict_missing = judge_sector_capital_batch(
        current_by_type={"industry": cur_p, "concept": []},
        history_by_type={"industry": hist_p, "concept": []},
        stock_quotes={},
        trade_date=t3,
        mode="close",
    )
    p1_miss = {j.sector_id: j for j in j_strict_missing.by_type["industry"]}["P1"]
    assert p1_miss.role_evaluations[ROLE_EBBING_CRASH].status == "missing_data"

    j_proxy = judge_sector_capital_batch(
        current_by_type={"industry": cur_p, "concept": []},
        history_by_type={"industry": hist_p, "concept": []},
        stock_quotes=None,
        trade_date=t3,
        mode="close",
    )
    p1_proxy = {j.sector_id: j for j in j_proxy.by_type["industry"]}["P1"]
    assert p1_proxy.role == ROLE_EBBING_CRASH
    assert "代理" in p1_proxy.role_evaluations[ROLE_EBBING_CRASH].summary

    # 5. rotation_runner._build_sector_capital_summary includes M4-2 judgment summary
    db_path = tmp_path / "runner_m4_2.duckdb"
    repo = SectorRepository(db_path)
    try:
        obs = datetime(2026, 12, 17, 16, 5, tzinfo=SHANGHAI)
        r_close = dict(_row("881001", "通信设备", t3, main_net_yi=6.0, equal_weight_pct=2.4, up_ratio=0.78, limit_up_count=2))
        r_close["fetched_at"] = obs
        r_close["available_at"] = datetime(2026, 12, 17, 16, 0, tzinfo=SHANGHAI)
        r_close["pit_status"] = "pit_exact"
        r_close["status"] = "final"
        repo.upsert_sector_capital_daily([r_close])
    finally:
        repo.close()

    summary = _build_sector_capital_summary(
        db_path=db_path,
        target_date=t3,
        report_status="close",
        finished_at=datetime(2026, 12, 17, 16, 10, tzinfo=SHANGHAI),
        config=Config(),
    )
    assert summary is not None
    assert summary["judgment"]["model_version"] == ROLE_MODEL_VERSION
    assert summary["judgment"]["types"]["industry"]["role_counts"][ROLE_MAINLINE] == 1
    assert summary["judgment"]["types"]["industry"]["top_fermenting"] == ["通信设备"]

    # CLI human-readable + offline --persist without live fetch
    cli_main([
        "sector-capital",
        "--mode", "close",
        "--date", "2026-12-17",
        "--known-at", "2026-12-17T16:20:00+08:00",
        "--db", str(db_path),
        "--judge",
        "--persist",
    ])
    verify_repo = SectorRepository(db_path, read_only=True)
    try:
        saved = verify_repo.sector_capital_roles_on_date("tdx", "industry", t3)
        assert len(saved) == 1
        assert saved[0]["role"] == ROLE_MAINLINE
    finally:
        verify_repo.close()
