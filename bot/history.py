"""Two years and more of daily and 4-hour candles (诉求 20: "收集至少 1～2 年的黄金 K 线数据，作为你帮我判断的依据").

The candles are kept in the database. They are read from the broker at start and once a day after: MT5 hands
over the terminal's whole history in one call; OKX's public API gives the latest 300, so there the store fills
up day by day. Kept for three years.

The AI reads them through the get_history tool:
  * without dates, a summary the program works out: the range over two years, one year and three months and
    where the price sits in it; the trend against the 50- and 200-day averages; the daily volatility against
    its usual; the last eight quarters and twelve months; and the swing highs and lows still nearest above and
    below the price, daily and 4-hour, with their dates;
  * with dates, the raw candles of that stretch (at most 150).

Reads only. Nothing here places, changes or cancels an order.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timezone
from statistics import median
from typing import Callable

from .indicators import atr, ema
from .models import Candle

log = logging.getLogger(__name__)

BARS = {"1D": 800, "4H": 4400}  # asked for at each refresh: a little over two years of each
KEEP_DAYS = 3 * 365
REFRESH_SECONDS = 24 * 3600
CHECK_EVERY_SECONDS = 15 * 60
SETTING = "history_refreshed"
MAX_RAW = 150
DAY_SWING = 10  # a daily swing high or low: the extreme of this many days on each side
FOUR_SWING = 6
LEVELS = 4  # nearest swing levels shown above and below

DAY_MS = 86_400_000


def trading_date(ts_ms: int) -> date:
    """The date a daily candle stands for. MT5's day opens at midnight server time (22:00 UTC the evening
    before), OKX's at midnight Hong Kong time (16:00 UTC): half a day on, both land on their own date."""
    return datetime.fromtimestamp(ts_ms / 1000 + 12 * 3600, timezone.utc).date()


def _px(value: float) -> str:
    return f"{value:,.2f}"


def _pct(now: float, then: float) -> str:
    return f"{(now / then - 1) * 100:+.1f}%" if then else "?"


def swings(candles: list[Candle], side: int) -> list[tuple[float, int]]:
    """(price, ts) of each swing high (side 1) or low (side -1): the extreme of `side` candles on each side."""
    found = []
    span = abs(side)
    for i in range(span, len(candles) - span):
        window = candles[i - span: i + span + 1]
        if side > 0 and candles[i].high == max(c.high for c in window):
            found.append((candles[i].high, candles[i].ts))
        if side < 0 and candles[i].low == min(c.low for c in window):
            found.append((candles[i].low, candles[i].ts))
    return found


def _levels(candles: list[Candle], span: int, price: float, label: Callable[[int], str]) -> tuple[str, str]:
    """The swing levels nearest above and below `price`, nearest first, in words."""
    highs, lows = swings(candles, span), swings(candles, -span)
    above = sorted({(px, ts) for px, ts in highs + lows if px > price})[:LEVELS]
    below = sorted({(px, ts) for px, ts in highs + lows if px < price}, reverse=True)[:LEVELS]
    words = lambda rows: "、".join(f"{_px(px)}（{label(ts)}）" for px, ts in rows) or "没有"  # noqa: E731
    return words(above), words(below)


def _range_line(name: str, candles: list[Candle], price: float) -> str:
    high = max(candles, key=lambda c: c.high)
    low = min(candles, key=lambda c: c.low)
    where = (price - low.low) / (high.high - low.low) * 100 if high.high > low.low else 50.0
    return (
        f"- {name}：最高 {_px(high.high)}（{trading_date(high.ts)}），最低 {_px(low.low)}（{trading_date(low.ts)}），"
        f"现在在这个区间的 {where:.0f}% 处，离最高 {_pct(price, high.high)}"
    )


def _periods(candles: list[Candle], key: Callable[[date], str], count: int) -> list[str]:
    groups: dict[str, list[Candle]] = {}
    for candle in candles:
        groups.setdefault(key(trading_date(candle.ts)), []).append(candle)
    lines = []
    for name in list(groups)[-count:]:
        rows = groups[name]
        lines.append(
            f"  {name}：开 {_px(rows[0].open)}，高 {_px(max(c.high for c in rows))}，低 {_px(min(c.low for c in rows))}，"
            f"收 {_px(rows[-1].close)}（{_pct(rows[-1].close, rows[0].open)}）"
        )
    return lines


def summary(inst_id: str, daily: list[Candle], four: list[Candle], tz) -> str:
    """What two years of candles say, worked out by the program, for the AI."""
    if len(daily) < 30:
        return f"{inst_id} 存下的日线只有 {len(daily)} 根，还不够做长期的总结。"
    price = daily[-1].close
    first, last = trading_date(daily[0].ts), trading_date(daily[-1].ts)
    lines = [
        f"{inst_id} 的长期 K 线（程序存在数据库里的：日线 {len(daily)} 根，{first} 到 {last}；4 小时线 {len(four)} 根）。"
        f"下面的数字都是程序算的，直接用，最后一根日线收在 {_px(price)}：",
    ]
    for name, days in (("两年", 730), ("一年", 365), ("三个月", 91)):
        rows = [c for c in daily if c.ts >= daily[-1].ts - days * DAY_MS]
        if rows:
            lines.append(_range_line(name, rows, price))
    closes = [c.close for c in daily]
    for period in (50, 200):
        value = ema(closes, period)
        if value is not None:
            earlier = ema(closes[:-20], period) if len(closes) > period + 20 else None
            slope = f"，20 天前 {_px(earlier)}（{'向上' if value > earlier else '向下'}）" if earlier else ""
            lines.append(f"- 日线 EMA{period} {_px(value)}，收盘在它{'上' if price > value else '下'}方 {_pct(price, value)}{slope}")
    now_atr = atr(daily[-30:])
    usual = [atr(daily[i - 30: i]) for i in range(max(30, len(daily) - 365), len(daily) + 1, 5)]
    usual = [value for value in usual if value]
    if now_atr and usual:
        lines.append(f"- 日线 ATR14 {_px(now_atr)}，是过去一年通常水平（{_px(median(usual))}）的 {now_atr / median(usual):.2f} 倍")
    if len(four) > 30:
        four_atr = atr(four[-30:])
        if four_atr:
            lines.append(f"- 4 小时 ATR14 {_px(four_atr)}")
    lines.append("- 最近八个季度：")
    lines.extend(_periods(daily, lambda d: f"{d.year} Q{(d.month - 1) // 3 + 1}", 8))
    lines.append("- 最近十二个月：")
    lines.extend(_periods(daily, lambda d: f"{d.year}-{d.month:02d}", 12))
    above, below = _levels(daily, DAY_SWING, price, lambda ts: str(trading_date(ts)))
    lines.append(f"- 日线波段高低点（前后各 {DAY_SWING} 天的极值），上方最近：{above}；下方最近：{below}")
    recent = [c for c in four if c.ts >= four[-1].ts - 91 * DAY_MS] if four else []
    if recent:
        label = lambda ts: datetime.fromtimestamp(ts / 1000, tz).strftime("%m-%d %H:%M")  # noqa: E731
        above, below = _levels(recent, FOUR_SWING, price, label)
        lines.append(f"- 4 小时波段高低点（近三个月，前后各 {FOUR_SWING} 根），上方最近：{above}；下方最近：{below}")
    return "\n".join(lines)


class History:
    def __init__(self, journal, market, instruments: Callable[[], tuple[str, ...]], tz, clock: Callable[[], float] = time.time):
        """`market.candles(inst_id, bar, limit)` reads the broker; `instruments()` the ones to keep."""
        self._journal = journal
        self._market = market
        self._instruments = instruments
        self._tz = tz
        self._clock = clock
        self._lock = threading.Lock()

    def refresh(self, inst_id: str) -> dict[str, int]:
        """Reads the daily and 4-hour candles from the broker and keeps the closed ones. {bar: how many}."""
        done = {}
        with self._lock:
            for bar, limit in BARS.items():
                done[bar] = self._journal.save_candles(inst_id, bar, self._market.candles(inst_id, bar, limit))
            self._journal.prune_candles(int((self._clock() - KEEP_DAYS * 86400) * 1000))
        return done

    def refresh_all(self) -> bool:
        """Every instrument kept, read afresh. Done for the day once one was read with daily candles in it; else
        tried again at the next round (a terminal still logging in at start-up answers a quarter of an hour later)."""
        read = False
        for inst_id in self._instruments():
            try:
                done = self.refresh(inst_id)
                log.info("history: kept %s candles of %s", ", ".join(f"{n} {bar}" for bar, n in done.items()), inst_id)
                read = read or done.get("1D", 0) > 0
            except Exception as exc:  # noqa: BLE001  tried again at the next round
                log.warning("history: could not read %s (%s)", inst_id, type(exc).__name__)
        if read:
            self._journal.set_setting(SETTING, str(int(self._clock())))
        return read

    def due(self) -> bool:
        try:
            last = float(self._journal.get_setting(SETTING) or 0)
        except ValueError:
            last = 0.0
        return self._clock() - last >= REFRESH_SECONDS

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                if self.due():
                    self.refresh_all()
            except Exception:  # keep the loop alive
                log.exception("history refresh crashed")
            stop.wait(CHECK_EVERY_SECONDS)

    def _kept(self, inst_id: str, bar: str, start_ms: int = 0, end_ms: int | None = None) -> list[Candle]:
        rows = self._journal.kept_candles(inst_id, bar, start_ms, end_ms)
        if not rows and start_ms == 0:  # an instrument not kept yet: read it now, once
            try:
                self.refresh(inst_id)
            except Exception as exc:  # noqa: BLE001
                log.info("history: could not read %s on demand (%s)", inst_id, type(exc).__name__)
            rows = self._journal.kept_candles(inst_id, bar, start_ms, end_ms)
        return rows

    def summary_text(self, inst_id: str) -> str:
        return summary(inst_id, self._kept(inst_id, "1D"), self._kept(inst_id, "4H"), self._tz)

    def window_text(self, inst_id: str, bar: str, start: date, end: date) -> str:
        """The kept candles from `start` to `end` (both included), at most MAX_RAW, the newest kept when more."""
        start_ms = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp() * 1000) - DAY_MS
        end_ms = int(datetime(end.year, end.month, end.day, tzinfo=timezone.utc).timestamp() * 1000) + DAY_MS
        rows = [c for c in self._kept(inst_id, bar) if start_ms <= c.ts < end_ms and start <= trading_date(c.ts) <= end]
        if not rows:
            return f"{inst_id} 在 {start} 到 {end} 没有存下的 {bar} K 线。"
        cut = len(rows) > MAX_RAW
        if bar == "1D":
            when = lambda c: str(trading_date(c.ts))  # noqa: E731
            head = f"{inst_id} 的日线，{len(rows[-MAX_RAW:])} 根，从旧到新，日期是这根 K 线代表的交易日："
        else:
            when = lambda c: datetime.fromtimestamp(c.ts / 1000, self._tz).strftime("%Y-%m-%d %H:%M")  # noqa: E731
            head = f"{inst_id} 的 4 小时线，{len(rows[-MAX_RAW:])} 根，从旧到新，时间是开盘时刻（{self._tz}）："
        lines = [head] + [
            f"{when(c)} 开 {_px(c.open)} 高 {_px(c.high)} 低 {_px(c.low)} 收 {_px(c.close)}" for c in rows[-MAX_RAW:]
        ]
        if cut:
            lines.append(f"（这段一共 {len(rows)} 根，只给了最后 {MAX_RAW} 根；要更早的，把日期范围缩小）")
        return "\n".join(lines)


def parse_day(value) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None

