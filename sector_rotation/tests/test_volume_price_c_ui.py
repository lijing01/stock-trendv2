import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

from sector_rotation.services.rotation_report import (
    _render_volume_price_resonance_section,
    _render_volume_price_watch_section,
)


PATTERN_LABELS = {
    "A": "放量小涨",
    "B": "缩量回调",
    "C": "波段上涨缩量回调",
    "A+B": "放量小涨+缩量回调",
    "A+C": "放量小涨+波段上涨缩量回调",
    "B+C": "缩量回调+波段上涨缩量回调",
    "A+B+C": "放量小涨+缩量回调+波段上涨缩量回调",
}


def _watch_item(pattern_key: str, rank: int) -> dict:
    return {
        "rank": rank,
        "stock_code": f"000{rank:03d}",
        "stock_name": f"样本{rank}",
        "pattern_key": pattern_key,
        "pattern_label": PATTERN_LABELS[pattern_key],
        "score": 90 - rank,
        "reason": "固定展示样本",
    }


def _resonance_item(pattern_key: str, rank: int) -> dict:
    return {
        "new_rank": rank,
        "orig_rank": rank,
        "stock_code": f"600{rank:03d}",
        "stock_name": f"共振{rank}",
        "pattern_key": pattern_key,
        "pattern_label": PATTERN_LABELS[pattern_key],
        "orig_score": 88 - rank,
        "sector_id": "HY01",
        "sector_name": "示例行业",
        "main_net_amount_wan": 1200,
        "capital_coverage": 0.95,
        "reason": "行业资金为正",
    }


def test_watch_renders_all_c_combinations_and_counts_display_rows():
    keys = list(PATTERN_LABELS)
    html = _render_volume_price_watch_section(
        {
            "status": "ready",
            "trade_date": "2026-12-27",
            "display_date": "2026-12-27",
            "c_enabled": True,
            "summary": {"hit_a_count": 4, "hit_b_count": 4, "hit_c_count": 4},
            "items": [_watch_item(key, idx) for idx, key in enumerate(keys, 1)],
        }
    )

    assert "<b>含C展示</b> 4" in html
    for key, label in PATTERN_LABELS.items():
        assert f'data-pattern="{key}"' in html
        assert label in html
    assert '<span class="role role-life">波段上涨缩量回调</span>' in html
    assert '<span class="role role-cand">缩量回调+波段上涨缩量回调</span>' in html


@pytest.mark.parametrize(
    ("c_enabled", "expected"),
    [(True, "<b>含C展示</b> 0"), (False, "<b>C类</b> 未启用"), (None, "<b>C类</b> 未评估")],
)
def test_watch_distinguishes_c_zero_disabled_and_legacy(c_enabled, expected):
    payload = {
        "status": "ready",
        "trade_date": "2026-12-27",
        "items": [],
    }
    if c_enabled is not None:
        payload["c_enabled"] = c_enabled

    html = _render_volume_price_watch_section(payload)

    assert expected in html


def test_resonance_renders_c_combinations_and_counts_selected_rows():
    keys = ["C", "A+C", "B+C", "A+B+C"]
    html = _render_volume_price_resonance_section(
        {
            "status": "ready",
            "trade_date": "2026-12-27",
            "formal_eligible": True,
            "c_enabled": True,
            "counts": {"original_count": 20, "selected_count": 4},
            "selected_items": [_resonance_item(key, idx) for idx, key in enumerate(keys, 1)],
            "items": [],
        }
    )

    assert "<b>C类共振</b> 4" in html
    for key, label in ((key, PATTERN_LABELS[key]) for key in keys):
        assert f'data-pattern="{key}"' in html
        assert label in html
    assert '<span class="role role-life">波段上涨缩量回调</span>' in html
    assert '<span class="role role-cand">放量小涨+缩量回调+波段上涨缩量回调</span>' in html


@pytest.mark.parametrize(
    ("c_enabled", "expected"),
    [(True, "<b>C类共振</b> 0"), (False, "<b>C类</b> 未启用"), (None, "<b>C类</b> 未评估")],
)
def test_resonance_distinguishes_c_zero_disabled_and_legacy(c_enabled, expected):
    payload = {
        "status": "no_hit",
        "trade_date": "2026-12-27",
        "counts": {},
        "selected_items": [],
        "items": [],
    }
    if c_enabled is not None:
        payload["c_enabled"] = c_enabled

    html = _render_volume_price_resonance_section(payload)

    assert expected in html


def test_c_sections_parse_in_headless_browser():
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if not shutil.which(chrome) and not Path(chrome).exists():
        pytest.skip("Chrome/Chromium is unavailable")

    watch_html = _render_volume_price_watch_section(
        {
            "status": "ready",
            "trade_date": "2026-12-27",
            "c_enabled": True,
            "items": [_watch_item("A+B+C", 1)],
        }
    )
    resonance_html = _render_volume_price_resonance_section(
        {
            "status": "ready",
            "trade_date": "2026-12-27",
            "c_enabled": True,
            "counts": {"selected_count": 1},
            "selected_items": [_resonance_item("A+B+C", 1)],
            "items": [],
        }
    )
    document = f"<!doctype html><html><body>{watch_html}{resonance_html}</body></html>"
    completed = subprocess.run(
        [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--dump-dom",
            f"data:text/html;charset=utf-8,{quote(document)}",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert 'id="volume-price-watch"' in completed.stdout
    assert 'id="volume-price-resonance"' in completed.stdout
    assert completed.stdout.count('data-pattern="A+B+C"') == 2
