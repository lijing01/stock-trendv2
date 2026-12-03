from datetime import date, datetime, time
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo('Asia/Shanghai')

def trading_dates():
    """Obtain the exchange calendar; never substitute calendar weekdays."""
    import akshare as ak
    frame = ak.tool_trade_date_hist_sina()
    if frame.empty or 'trade_date' not in frame:
        raise RuntimeError('交易日历为空或格式不受支持')
    return sorted({date.fromisoformat(str(x)[:10]) for x in frame['trade_date']})

def selected_dates(calendar, end, days, start=None):
    dates = [d for d in calendar if d <= end and (start is None or d >= start)]
    return dates if start is not None else dates[-days:]

def is_final_date(day, now=None):
    now = now or datetime.now(SHANGHAI)
    now = now.astimezone(SHANGHAI)
    return day < now.date() or (day == now.date() and now.time() >= time(16))
