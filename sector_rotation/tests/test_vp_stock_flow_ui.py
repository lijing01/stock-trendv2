from sector_rotation.services.rotation_report import _render_volume_price_resonance_section


def _item(code: str, name: str, status: str, net_yuan: float | None, ratio_pct: float | None) -> dict:
    return {
        "new_rank": 1,
        "orig_rank": 1,
        "stock_code": code,
        "stock_name": name,
        "pattern_key": "A+B",
        "pattern_label": "趋势+放量",
        "orig_score": 88.0,
        "sector_id": "HY01",
        "sector_name": "软件服务",
        "main_net_amount_wan": 1200.0,
        "capital_coverage": 0.91,
        "role_label": "主攻",
        "decision": "selected",
        "reason": "行业资金满足观察条件",
        "stock_capital": {
            "status": status,
            "reason": "同批收盘行情",
            "main_net_amount_yuan": net_yuan,
            "amount_yuan": 100_000_000.0,
            "ratio_pct": ratio_pct,
            "market": 1,
            "server_update_date": "20261225",
            "server_update_time": "150100",
            "batch_digest": "batch-1",
        },
    }


def test_stock_capital_columns_summary_and_triple_resonance_marks() -> None:
    positive = _item("002736", "国信证券", "positive", 24_808_400.0, 8.21)
    negative = _item("300378", "鼎捷数智", "negative", -30_557_600.0, -4.60)
    flat = _item("600001", "平值样本", "flat", 0.0, 0.0)
    unknown = _item("830001", "未知样本", "unknown", None, None)
    payload = {
        "status": "preview_warn",
        "trade_date": "2026-12-25",
        "status_reason": "固定预览样例",
        "formal_eligible": False,
        "counts": {"orig_count": 4, "selected_count": 4, "unknown_count": 0},
        "selected_items": [positive, negative, flat, unknown],
        "items": [positive, negative, flat, unknown],
        "stock_capital_summary": {
            "positive": 1,
            "negative": 1,
            "flat": 1,
            "unknown": 1,
            "total": 4,
            "triple_rate_pct": 25.0,
        },
    }

    html = _render_volume_price_resonance_section(payload)

    assert "个股主力净流入(万元)" in html
    assert "个股净流入占比" in html
    assert "三重共振率</b> 25.0%（1/4）" in html
    assert "+2,480.84" in html
    assert "+8.21%" in html
    assert "-3,055.76" in html
    assert "-4.60%" in html
    assert 'data-stock-capital-status="positive">三重共振</span>' in html
    assert 'data-stock-capital-status="negative">资金背离</span>' in html
    assert 'data-stock-capital-status="flat">资金持平</span>' in html
    assert 'data-stock-capital-status="unknown">无法判定</span>' in html


def test_stock_capital_missing_is_unknown_and_tiny_direction_is_visible() -> None:
    tiny = _item("600002", "微量样本", "positive", 1.0, 0.0001)
    missing = _item("600003", "缺失样本", "unknown", None, None)
    missing.pop("stock_capital")
    payload = {
        "status": "ready",
        "trade_date": "2026-12-26",
        "formal_eligible": True,
        "counts": {"orig_count": 2, "selected_count": 2},
        "selected_items": [tiny, missing],
        "items": [tiny, missing],
        "stock_capital_summary": {
            "positive": 1,
            "negative": 0,
            "flat": 0,
            "unknown": 1,
            "total": 2,
            "triple_rate_pct": 50.0,
        },
    }

    html = _render_volume_price_resonance_section(payload)

    assert "+&lt;0.01" in html or "+<0.01" in html
    assert "未提供个股资金快照" in html
    assert "50.0%（1/2）" in html


def test_stock_capital_unknown_reason_is_translated() -> None:
    item = _item("830001", "北交样本", "unknown", None, None)
    item["stock_capital"]["reason"] = "bse_unsupported"
    html = _render_volume_price_resonance_section(
        {
            "status": "ready",
            "trade_date": "2026-12-26",
            "formal_eligible": True,
            "counts": {"orig_count": 1, "selected_count": 1},
            "selected_items": [item],
            "stock_capital_summary": {"unknown": 1, "total": 1},
        }
    )

    assert "北交所个股资金暂不支持" in html


def test_intraday_uses_only_latest_confirmed_stock_capital_snapshot() -> None:
    confirmed = _item("002736", "国信证券", "positive", 24_808_400.0, 8.21)
    html = _render_volume_price_resonance_section(
        {
            "status": "waiting_close",
            "trade_date": "2026-12-26",
            "status_reason": "等待当日收盘确认",
            "formal_eligible": False,
            "counts": {"orig_count": 5, "selected_count": 0},
            "selected_items": [],
            "confirmed_stock_capital": {
                "trade_date": "2026-12-25",
                "selected_items": [confirmed],
                "stock_capital_summary": {
                    "positive": 1,
                    "negative": 0,
                    "flat": 0,
                    "unknown": 0,
                    "total": 1,
                    "triple_rate_pct": 100.0,
                },
            },
        }
    )

    assert "来自 2026-12-25 已确认收盘快照" in html
    assert "个股资金快照</b> 2026-12-25 已确认收盘" in html
    assert "国信证券" in html
    assert "+2,480.84" in html
    assert "2026-12-26 已确认收盘" not in html


def test_stock_flow_forward_comparison_renders_groups_and_delta() -> None:
    metric_a = {
        "sample_count": 220,
        "win_rate": 0.51,
        "payoff_ratio": 1.10,
        "net_expectancy": 0.002,
        "worst_5pct_mean": -0.08,
        "equal_budget_return": 0.001,
    }
    metric_b = {**metric_a, "sample_count": 130, "win_rate": 0.55}
    metric_c = {**metric_a, "sample_count": 70, "win_rate": 0.44}
    payload = {
        "status": "ready",
        "trade_date": "2026-12-26",
        "formal_eligible": True,
        "counts": {"orig_count": 0, "selected_count": 0},
        "selected_items": [],
        "items": [],
        "stock_capital_summary": {"total": 0},
        "stock_flow_stats": {
            "status": "accumulating",
            "reason": "门槛尚未满足",
            "as_of": "2027-04-01",
            "sample_start": "2026-12-26",
            "sample_end": "2027-03-31",
            "complete_day_count": 60,
            "excluded_day_count": 2,
            "gates": {
                "verdict_label": "样本积累中（继续观察）",
                "sample_checks": {
                    "B_traded_signal_days": {"actual": 58, "required": 60},
                    "B_trade_count": {"actual": 130, "required": 200},
                    "B_win_count": {"actual": 72, "required": 30},
                    "B_loss_count": {"actual": 58, "required": 30},
                },
            },
            "horizons": {
                "T+5": {
                    "mature_signal_days": 62,
                    "complete_observation_days": 60,
                    "excluded_incomplete_observation_days": 2,
                    "missing_observation_count": 3,
                    "observation_missing_rate": 0.02,
                    "observation_state_counts": {"positive": 130, "negative": 70, "flat": 4, "unknown": 3},
                    "ratio_pct_distribution": {"count": 204, "min": -8.0, "p25": -1.0, "median": 0.5, "p75": 2.0, "max": 10.0},
                    "complete_days_analysis": {
                        "20bps": {
                            "groups": {
                                "A": {"traded_signal_days": 60, "retention_rate": 1.0, "metrics": metric_a},
                                "B": {"traded_signal_days": 58, "retention_rate": 0.59, "metrics": metric_b},
                                "C": {"traded_signal_days": 52, "retention_rate": 0.32, "metrics": metric_c},
                            },
                            "B_minus_A": {
                                "win_rate": 0.04,
                                "delta_payoff_ratio": 0.10,
                                "delta_payoff_ratio_ci95": [0.01, 0.20],
                                "net_expectancy": 0.001,
                                "worst_5pct_mean": 0.01,
                                "delta_equal_budget_return": 0.0005,
                                "delta_equal_budget_return_ci95": [0.0001, 0.0010],
                            },
                            "equal_budget_mean_return": {"A": 0.001, "B": 0.0015, "C": -0.0005},
                        }
                    },
                    "all_days_unknown_as_cash": {
                        "20bps": {
                            "groups": {"B": {"metrics": {"sample_count": 130}}},
                            "equal_budget_mean_return": {"B": 0.0014},
                        }
                    },
                }
            },
        },
    }

    html = _render_volume_price_resonance_section(payload)

    assert 'id="vp-stock-flow-details"' in html
    assert "A 全部双重共振" in html
    assert "B 个股资金正流入" in html
    assert "C 个股资金负流入" in html
    assert "B−A" in html
    assert "门槛进度" in html
    assert "成交日 58/60" in html
    assert "全成熟日（未知视为现金）" in html
    assert "缺失 3 条（2.0%）" in html
    assert "个股净流入占比分布" in html
    assert "中位数 +0.50%" in html
    assert "成本敏感性" in html
    assert "继续观察，不自动启用硬筛选" in html
    assert "个股资金净流入当前不是硬性筛选条件" in html
