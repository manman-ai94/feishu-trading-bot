"""The 15-minute state (pulse.py): three readings at every 15-minute close, one line when they change."""
from __future__ import annotations

from zoneinfo import ZoneInfo

from bot.journal import Journal
from bot.models import Candle
from bot.pulse import Pulse, line, parse, read, volatility
from tests.helpers import Clock

UTC = ZoneInfo("UTC")
GOLD = "XAU-USD-SWAP"
BAR = 15 * 60
NOW = 1_800_000_000 - 1_800_000_000 % BAR  # a 15-minute close


def climb(count: int = 200, end: float = NOW, step: float = 1.0, size: float = 2.0) -> list[Candle]:
    """Closed 15-minute candles up to `end`, rising `step` a candle, each `size` high."""
    rows = []
    for i in range(count):
        close = 3800 + i * step
        opened = end - (count - i) * BAR
        rows.append(Candle(int(opened * 1000), close - step, close + size / 2, close - size / 2, close))
    return rows


def test_the_commands_and_what_is_not_one():
    assert parse("状态推送").kind == "on" and not parse("状态推送").each
    assert parse("你可以每根15分钟k线都输出这三个方向吗").each
    assert not parse("状态推送只发变化").each
    assert parse("停止状态推送").kind == "off" and parse("15分钟状态不用发了").kind == "off"
    assert parse("15分钟K线收盘跌破 3605 提醒我") is None  # a price alert
    assert parse("状态推送的波动是怎么算的") is None  # a question: the AI answers it
    assert parse("15 分钟后再看一下") is None and parse("仓位状态") is None


def test_trend_volatility_and_what_the_plan_allows():
    rising = climb()
    reading = read(GOLD, rising, ("long", ""))
    assert (reading.trend, reading.vol, reading.state) == ("up", "mid", "long")
    assert reading.closed_at == NOW and reading.close == 3999.0
    wild = rising[:-3] + [Candle(c.ts, c.open, c.high + 20, c.low - 20, c.close) for c in rising[-3:]]
    assert volatility(wild) == "high"
    calm = rising[:-30] + [Candle(c.ts, c.open, c.close + 0.2, c.close - 0.2, c.close) for c in rising[-30:]]
    assert volatility(calm) == "low"
    assert volatility(rising[:40]) == ""  # too few to say
    text = line(read(GOLD, rising, ("none", "今天停手：连亏 3 笔")), UTC, {"trend": "range", "vol": "mid", "state": "long"})
    assert text == f"{GOLD} 15分钟 {line_time(NOW)} 收 3,999.00｜趋势 上涨｜波动 中｜不交易（今天停手：连亏 3 笔）（变了：趋势 震荡→上涨，状态 只允许做多→不交易）"


def line_time(ts: float) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(ts, UTC).strftime("%H:%M")


class Market:
    def __init__(self, candles):
        self.rows = candles
        self.reads = 0

    def candles(self, inst_id, bar="1H", limit=200):
        self.reads += 1
        assert bar == "15m"
        return self.rows[-limit:]


def pulse(candles, allowed=("long", ""), clock=None):
    sent: list[tuple[str, str]] = []
    state = {"allowed": allowed}
    clock = clock or Clock(NOW + 40)
    market = Market(candles)
    p = Pulse(Journal(":memory:"), market, lambda: GOLD, lambda inst_id: state["allowed"], lambda chat, text: sent.append((chat, text)), UTC, clock)
    return p, sent, state, market, clock


def test_a_line_only_when_something_changed_and_never_twice_for_one_close():
    rows = climb()
    p, sent, state, market, clock = pulse(rows)
    assert p.tick() is None  # off until asked
    reply = p.handle("状态推送", "oc_group")
    assert "现在是：" in reply and "停止状态推送" in reply
    assert p.tick() is None  # the close it was set at is already the baseline
    clock.now = NOW + BAR + 40
    market.rows = climb(end=NOW + BAR)
    assert p.tick() is None and sent == []  # same three readings: nothing to say
    state["allowed"] = ("none", "今天的计划是观望")
    clock.now = NOW + 2 * BAR + 40
    market.rows = climb(end=NOW + 2 * BAR)
    text = p.tick()
    assert sent == [("oc_group", text)] and "状态 只允许做多→不交易" in text
    assert p.tick() is None  # once per close
    clock.now = NOW + 3 * BAR + 10
    assert p.tick() is None  # not before the candle has settled


def test_every_close_when_asked_and_nothing_while_the_market_is_shut():
    rows = climb()
    p, sent, state, market, clock = pulse(rows)
    p.handle("每根15分钟K线都输出这三个方向", "oc_private")
    clock.now = NOW + BAR + 40
    market.rows = climb(end=NOW + BAR)
    assert p.tick() is not None and "变了" not in sent[-1][1]
    clock.now = NOW + 2 * BAR + 40  # no new candle: the market is shut
    assert p.tick() is None and len(sent) == 1


def test_off_and_a_restart_that_does_not_repeat_the_last_line():
    rows = climb()
    p, sent, state, market, clock = pulse(rows)
    p.handle("状态推送", "oc_group")
    again = Pulse(p._journal, market, lambda: GOLD, lambda inst_id: ("long", ""), lambda chat, text: sent.append((chat, text)), UTC, clock)
    assert again.tick() is None and sent == []
    assert again.handle("停止状态推送", "oc_group") == "15 分钟状态推送关了。"
    assert again.setting() is None and "本来就没开" in again.handle("关掉状态推送", "oc_group")


def test_unreadable_candles_say_nothing():
    p, sent, state, market, clock = pulse([])
    assert "读不到 K 线" in p.handle("状态推送", "oc_group")
    clock.now = NOW + BAR + 40
    assert p.tick() is None and sent == []


def test_what_the_day_allows_follows_the_plan_and_what_holds_new_positions_back():
    from bot.discipline import InstrumentPlan, day_bounds
    from tests.test_by_hand import rules
    from tests.test_discipline import closed_row
    from tests.test_trading import XAU

    discipline, okx = rules(plan_max_trades=3)
    assert discipline.allowed_now(XAU) == ("none", "今天还没有交易计划")
    discipline.keep(discipline.today(), (InstrumentPlan(XAU, "short"),), "只做空")
    assert discipline.allowed_now(XAU) == ("short", "")
    assert discipline.allowed_now("BTC-USDT-SWAP") == ("none", "今天的计划里没有 BTC")
    discipline.keep(discipline.today(), (InstrumentPlan(XAU, "none"),), "观望")
    assert discipline.allowed_now(XAU) == ("none", "今天的计划是观望")
    discipline.keep(discipline.today(), (InstrumentPlan(XAU, "both"),), "区间")
    start, _ = day_bounds(discipline.today())
    okx.closed = [closed_row(start + i * 1000, start + i * 1000 + 500, 10.0) for i in range(1, 4)]
    discipline._status = None
    assert discipline.allowed_now(XAU) == ("none", "今天 3 笔新仓已经开满")
    loose, _ = rules(plan_required=False)
    assert loose.allowed_now(XAU) == ("both", "")
