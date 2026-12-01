"""Two years of daily and 4-hour candles kept in the database (history.py) and read by the AI (get_history)."""
from __future__ import annotations

import math
import threading
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from bot.history import History, summary, swings, trading_date
from bot.journal import Journal
from bot.models import Candle
from bot.tools import Toolbox
from tests.helpers import Clock

GOLD = "XAU-USD-SWAP"
DAY = 86_400_000
UTC = ZoneInfo("UTC")
# MT5's days open at midnight server time: 22:00 UTC the evening before.
FIRST = int(datetime(2024, 11, 1, 22, tzinfo=timezone.utc).timestamp() * 1000)


def days(count: int = 800) -> list[Candle]:
    """A climb with a wave on it, the last one still forming."""
    rows = []
    for i in range(count):
        mid = 2500 + i * 1.5 + 60 * math.sin(i / 15)
        rows.append(Candle(FIRST + i * DAY, mid - 2, mid + 10, mid - 10, mid + 2, 1.0, i < count - 1))
    return rows


def fours(count: int = 600) -> list[Candle]:
    start = FIRST + 800 * DAY - count * DAY // 6
    return [Candle(start + i * DAY // 6, 3700 + 20 * math.sin(i / 8), 3705 + 20 * math.sin(i / 8), 3695 + 20 * math.sin(i / 8), 3700 + 20 * math.sin(i / 8)) for i in range(count)]


class Market:
    def __init__(self):
        self.asked: list[tuple[str, str, int]] = []

    def candles(self, inst_id, bar="1H", limit=200):
        self.asked.append((inst_id, bar, limit))
        return days() if bar == "1D" else fours()


def test_a_daily_candle_has_the_date_it_trades():
    assert trading_date(FIRST) == date(2024, 11, 2)  # MT5: 22:00 UTC the evening before
    okx = int(datetime(2024, 11, 1, 16, tzinfo=timezone.utc).timestamp() * 1000)  # OKX: midnight in Hong Kong
    assert trading_date(okx) == date(2024, 11, 2)


def test_swings_are_the_extremes_of_their_neighbours():
    rows = [Candle(i, 0, high, low, 0) for i, (high, low) in enumerate([(1, 0), (3, 0), (2, -1), (1, -3), (2, 0)])]
    assert swings(rows, 1) == [(3, 1)] and swings(rows, -1) == [(-3, 3)]


def test_refresh_keeps_the_closed_candles_and_prunes_the_old_ones():
    journal = Journal(":memory:")
    clock = Clock(FIRST / 1000 + 800 * 86400)
    market = Market()
    kept = History(journal, market, lambda: (GOLD,), UTC, clock)
    assert kept.due()
    kept.refresh_all()
    assert [(bar, limit) for _, bar, limit in market.asked] == [("1D", 800), ("4H", 4400)]
    daily = journal.kept_candles(GOLD, "1D")
    assert len(daily) <= 799 and daily[-1].ts == FIRST + 798 * DAY  # the forming one is not kept
    assert daily[0].ts >= (clock.now - 3 * 365 * 86400) * 1000  # three years at most
    assert not kept.due()
    clock.advance(86400)
    assert kept.due()


def test_the_summary_gives_the_ranges_trend_quarters_months_and_nearest_levels():
    text = summary(GOLD, days()[:-1], fours(), UTC)
    assert text.startswith(f"{GOLD} 的长期 K 线（程序存在数据库里的：日线 799 根，2024-11-02 到 2027-01-09；4 小时线 600 根）")
    assert "- 两年：最高" in text and "- 一年：最高" in text and "- 三个月：最高" in text
    assert "日线 EMA50" in text and "日线 EMA200" in text and "日线 ATR14" in text
    assert text.count("  20") == 8 + 12  # eight quarters and twelve months
    assert "- 日线波段高低点（前后各 10 天的极值），上方最近：" in text and "- 4 小时波段高低点" in text
    assert "存下的日线只有 5 根" in summary(GOLD, days(5), [], UTC)


def test_the_ai_gets_the_summary_or_a_stretch_of_dates():
    journal = Journal(":memory:")
    kept = History(journal, Market(), lambda: (GOLD,), UTC, Clock(FIRST / 1000 + 800 * 86400))

    class Resolver:
        def resolve(self, symbol):
            return GOLD

    box = Toolbox(None, Resolver(), None, UTC)
    assert all(tool["name"] != "get_history" for tool in box.definitions())  # not offered before it is attached
    box.attach_history(kept)
    assert any(tool["name"] == "get_history" for tool in box.definitions())
    text, error = box.run("get_history", {"symbol": "XAU"})
    assert not error and "的长期 K 线" in text  # read on demand the first time
    text, error = box.run("get_history", {"symbol": "XAU", "start": "2025-04-01", "end": "2025-04-03"})
    assert not error and text.splitlines()[1].startswith("2025-04-01 开 ") and len(text.splitlines()) == 4
    text, error = box.run("get_history", {"symbol": "XAU", "start": "2025-01-01", "end": "2025-01-31", "bar": "4H"})
    assert not error and "没有存下的 4H" in text  # the 4-hour candles start later
    text, error = box.run("get_history", {"symbol": "XAU", "start": "2025-01-01", "bar": "4H"})
    assert "（这段一共 600 根，只给了最后 150 根" in text
    assert box.run("get_history", {"symbol": "XAU", "start": "四月"}) == ("日期要写成 YYYY-MM-DD。", True)


def test_the_refresh_loop_survives_a_broker_that_fails():
    class Broken:
        def candles(self, *args):
            raise RuntimeError("terminal gone")

    journal = Journal(":memory:")
    kept = History(journal, Broken(), lambda: (GOLD,), UTC, Clock(1_800_000_000))
    stop = threading.Event()
    stop.set()
    assert kept.refresh_all() is False  # logged, not raised
    assert journal.kept_candles(GOLD, "1D") == [] and kept.due()  # tried again at the next round
    kept.run_forever(stop)
