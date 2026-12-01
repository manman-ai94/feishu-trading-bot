"""Positions opened by hand in MT5, outside the bot: told apart from the bot's own, and held up against the
day's rules on the card that reports them (the plan, the count, the stop, the total-risk cap)."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from bot.discipline import Discipline, day_bounds
from bot.journal import Journal
from bot.models import InstrumentSpec, StopOrder
from bot.monitor import Event, diff_positions
from bot.mt5_client import MAGIC
from tests.helpers import GROUP, OWNER, Clock, FakeAnalyst, FakeFeishu, FakeOkx, make_cfg, make_position, make_state
from tests.test_discipline import LONG_PLAN, TUESDAY_10AM, closed_row
from tests.test_mt5 import GOLD, client
from tests.test_trading import XAU

# ------------------------------------------------------------------ telling them apart


def test_mt5_counts_the_lots_the_bot_did_not_open():
    reader, fake = client()
    bots = fake.open_ticket(0, 0.10, 3790.0, sl=3770.0)
    bots.magic = MAGIC
    fake.open_ticket(0, 0.06, 3794.0)  # placed in the terminal
    fake.open_ticket(1, 0.12, 3800.0)
    long, short = sorted(reader.positions(), key=lambda p: p.direction)
    assert long.inst_id == GOLD and long.by_hand == pytest.approx(0.06) and short.by_hand == pytest.approx(0.12)
    bots.comment, bots.magic = "ftb0001", 0  # a terminal that dropped the magic number keeps the bot's comment
    assert min(reader.positions(), key=lambda p: p.direction).by_hand == pytest.approx(0.06)


def lots(qty: float, by_hand: float | None, direction: str = "short", **overrides):
    values = dict(inst_id=XAU, qty=qty, direction=direction, unit="手", by_hand=by_hand, coins=qty * 100, coin_ccy="XAU")
    values.update(overrides)
    return make_position(**values)


def test_an_open_or_an_addition_by_hand_is_marked_and_the_bots_own_are_not():
    [opened] = diff_positions({}, {("a",): lots(0.1, 0.1)})
    assert opened.kind == "opened" and opened.by_hand and opened.direction == "short"
    [bots] = diff_positions({}, {("a",): lots(0.1, 0.0)})
    assert not bots.by_hand
    [okx] = diff_positions({}, {("a",): lots(0.1, None)})  # OKX does not say: not marked
    assert not okx.by_hand
    [added] = diff_positions({("a",): lots(0.1, 0.0)}, {("a",): lots(0.16, 0.06)})
    assert added.kind == "increased" and added.by_hand
    assert added.private_lines[0].startswith("0.1 手变为 0.16 手")  # not "0.1 张"
    [reduced] = diff_positions({("a",): lots(0.16, 0.06)}, {("a",): lots(0.1, 0.06)})
    assert reduced.kind == "reduced" and not reduced.by_hand


# ------------------------------------------------------------------ the day's rules


def rules(**cfg):
    okx = FakeOkx(make_state([], total_eq=2000.0))
    clock = Clock(TUESDAY_10AM)
    values = dict(trade_instruments=(XAU,))
    values.update(cfg)
    return Discipline(make_cfg(**values), Journal(":memory:"), okx, clock=clock), okx


def test_a_hand_placed_position_is_checked_against_the_plan_the_count_and_the_day_stop():
    discipline, okx = rules(plan_max_trades=3)
    assert "还没有交易计划" in discipline.breaches(XAU, "short")[0]
    discipline.keep(discipline.today(), LONG_PLAN, "只做多")
    assert discipline.breaches(XAU, "long") == []
    assert discipline.breaches(XAU, "short") == ["逆着计划：今天的计划是只做多（XAU），这张是做空"]
    start, _ = day_bounds(discipline.today())
    okx.closed = [closed_row(start + i * 1000, start + i * 1000 + 500, 10.0) for i in range(1, 4)]
    assert discipline.breaches(XAU, "long") == []  # three opened today, this one among them: at the cap, not past it
    okx.closed.append(closed_row(start + 5000, start + 5500, 10.0))
    assert discipline.breaches(XAU, "long") == ["今天第 4 笔新仓，超过了每天 3 笔的上限"]
    assert discipline.breaches(XAU, "long", adding=True) == []  # an addition is not a new position
    okx.closed = [closed_row(start + i * 1000, start + i * 1000 + 500, -10.0) for i in range(1, 4)]
    assert discipline.breaches(XAU, "long")[0].startswith("今天已经停手（今天已经连亏 3 笔")


# ------------------------------------------------------------------ the card


class SpecOkx(FakeOkx):
    def instrument_spec(self, inst_id: str) -> InstrumentSpec:
        return InstrumentSpec(inst_id, "SWAP", Decimal(100), Decimal(1), "XAU", "USD", "linear", Decimal("0.01"), Decimal("0.01"), Decimal("0.01"), unit="手")


def desk(position, total_eq: float = 400.0, **cfg):
    from bot.monitor import Monitor
    from bot.service import Reporter

    okx = SpecOkx(make_state([position], total_eq=total_eq))
    journal = Journal(":memory:")
    clock = Clock(TUESDAY_10AM)
    values = dict(trade_instruments=(XAU,), trading="live", trade_actions=("open", "close", "stops", "cancel"),
                  trade_max_total_risk_pct=25.0, plan_max_trades=3, broker="mt5")  # fmt: skip
    values.update(cfg)
    feishu = FakeFeishu()
    reporter = Reporter(make_cfg(**values), feishu, okx, FakeAnalyst(), journal, clock)
    reporter.monitor = Monitor(okx, reporter._cfg, journal, reporter.notify_event, clock)
    reporter.monitor.poll_once()
    reporter.discipline = Discipline(reporter._cfg, journal, okx, clock=clock)
    reporter.discipline.keep(reporter.discipline.today(), LONG_PLAN, "只做多")
    return reporter, feishu


def opened_event(position) -> Event:
    [event] = diff_positions({}, {position.key: position})
    return event


def test_a_bare_hand_placed_short_against_the_plan_is_told_at_once_with_what_to_do():
    bare = lots(0.16, 0.16, mark_px=3800.0, avg_px=3800.0, liq_px=3824.0, stops=(), ccy="USD")
    reporter, feishu = desk(bare)
    feishu.sent.clear()
    reporter.notify_event(opened_event(bare))
    owner = next(sent for sent in feishu.sent if sent.target == OWNER)
    assert owner.title.startswith("手动开仓：") and owner.template == "red"
    body = owner.body
    assert "手动开的，机器人的规则只管它自己下的单" in body and "有 3 处不合规则" in body
    assert "✗ 没有止损" in body
    assert "✗ 账户总风险（所有止损都打到，没止损的算到强平价）约 384.00 USD，占权益 96.0%，超过你定的上限 25%" in body
    assert "✗ 逆着计划：今天的计划是只做多（XAU），这张是做空" in body
    assert "止损 XAU 价格" in body and "机器人不会自己动你的仓位" in body
    group = next(sent for sent in feishu.sent if sent.target == GROUP)
    assert "✗ 逆着计划" in group.body and "✗ 没有止损" in group.body


def test_a_hand_placed_position_inside_every_rule_gets_one_line_and_stays_blue():
    good = lots(0.02, 0.02, direction="long", mark_px=3800.0, avg_px=3800.0, liq_px=3500.0, ccy="USD",
                stops=(StopOrder("s", sl_trigger_px=3790.0),))  # fmt: skip
    reporter, feishu = desk(good)
    feishu.sent.clear()
    reporter.notify_event(opened_event(good))
    owner = next(sent for sent in feishu.sent if sent.target == OWNER)
    assert owner.title.startswith("手动开仓：") and owner.template != "red"
    assert "有止损，在今天的计划和笔数之内，总风险没超上限" in owner.body and "✗" not in owner.body


def test_the_bots_own_opening_is_not_checked_again():
    bots = lots(0.16, 0.0, mark_px=3800.0, avg_px=3800.0, liq_px=3824.0, stops=(), ccy="USD")
    reporter, feishu = desk(bots)
    feishu.sent.clear()
    reporter.notify_event(opened_event(bots))
    owner = next(sent for sent in feishu.sent if sent.target == OWNER)
    assert owner.title.startswith("开仓：") and "手动" not in owner.body


def test_a_failing_check_still_lets_the_card_out():
    bare = lots(0.16, 0.16, stops=(), ccy="USD")
    reporter, feishu = desk(bare)
    reporter.discipline = None
    reporter._exposure = lambda state: (_ for _ in ()).throw(RuntimeError("boom"))
    feishu.sent.clear()
    reporter.notify_event(replace(opened_event(bare)))
    assert any(sent.target == OWNER and sent.title.startswith("开仓：") for sent in feishu.sent)


# ------------------------------------------------------------------ lots, not 张 (诉求 21)


def test_on_mt5_the_last_close_the_close_history_and_the_orders_waiting_are_in_lots():
    from zoneinfo import ZoneInfo

    from bot.book import book_text, read_book
    from bot.closes import history_text, read_closed, read_triggers
    from bot.econ import order_line
    from tests.test_mt5 import START

    clock = Clock(START)
    reader, fake = client(clock=clock, trade="live")
    ticket = fake.open_ticket(1, 0.1, 3800.0)
    clock.advance(600)
    fake.close_ticket(ticket, 3790.0)
    [closed] = read_closed(reader)
    assert closed.unit == "手" and closed.size_text == "0.1 手（10 盎司）"
    text = history_text([closed], read_triggers(reader), ZoneInfo("UTC"), START)
    assert "平了 0.1 手（10 盎司）" in text and "张" not in text

    fake.order_send({"action": 5, "symbol": "XAUUSD", "type": 2, "volume": 0.05, "price": 3700.0})  # a buy limit
    [order] = reader.pending_orders()
    assert order_line(order).endswith("（0.05 手）")
    book = book_text(read_book(reader), reader, 400.0, ZoneInfo("UTC"))
    assert "0.05 手（5 盎司）" in book and "张）" not in book


def test_on_okx_sizes_keep_their_contracts():
    from bot.closes import Closed
    from bot.models import OrderInfo
    from bot.econ import order_line

    closed = Closed(XAU, "long", "2", 3800.0, 3790.0, 3.0, -1.0, 0.0, 0.0, 0.0, -1.0, "USDT", 0.0)
    assert closed.size_text == "3 张"
    assert order_line(OrderInfo("1", XAU, "buy", px=3700.0, sz=3.0)).endswith("（3 张）")


# ------------------------------------------------------------------ the review knows how it closed (诉求 22)


def test_on_mt5_a_close_in_the_terminal_reads_as_closed_by_hand_and_the_bots_as_the_bots():
    from bot.analyst import ANALYST_SYSTEM, REVIEW_TASK
    from bot.closes import how_it_closed, read_closed
    from tests.test_mt5 import START

    clock = Clock(START)
    reader, fake = client(clock=clock, trade="live")
    by_hand = fake.open_ticket(0, 0.06, 3800.0)
    clock.advance(600)
    fake.close_ticket(by_hand, 3791.5)  # reason 0: closed in the terminal
    [closed] = read_closed(reader)
    assert how_it_closed(closed, []).startswith("手动平仓")
    bots = fake.open_ticket(1, 0.05, 3800.0)
    clock.advance(600)
    fake.order_send({"action": 1, "symbol": "XAUUSD", "type": 0, "volume": 0.05, "position": bots.ticket})  # reason 3
    newest = max(read_closed(reader), key=lambda c: c.closed_at)
    assert how_it_closed(newest, []).startswith("机器人下的平仓单")
    assert "不要说成“亏在没止损”" in REVIEW_TASK and "开仓那一刻之前" in REVIEW_TASK
    assert "开仓以后才出现的高低点只能用来说结果" in ANALYST_SYSTEM
