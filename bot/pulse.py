"""The 15-minute state ("每根 15 分钟 K 线都输出这三个方向", 诉求 19).

At every 15-minute close, three readings for the first watched instrument:

  trend       上涨 / 下跌 / 震荡: the close against the 15-minute EMA20 and EMA50, the rule the checklist uses
              (discipline.trend_of)
  volatility  低 / 中 / 高: the 15-minute ATR14 against its own median over the last day (96 candles):
              under 0.8 times is low, over 1.25 times is high
  state       只允许做多 / 只允许做空 / 多空都允许 / 不交易: today's plan, less what holds new positions
              back (no plan when one is required, the day stopped, the circuit breaker, the day's count used
              up, a US release within half an hour); Discipline.allowed_now

One line goes to the chat that asked for it, only when one of the three changed since the last line, or
at every close when the owner asked for that. Rules only: no AI, so it costs nothing.

It only tells. It never places, changes or cancels an order. The setting is kept in the database, so a
restart does not lose it, nor repeats the last line.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, tzinfo
from statistics import median
from typing import Callable

from .discipline import trend_of
from .models import Candle

log = logging.getLogger(__name__)

SETTING = "pulse"
BAR = "15m"
BAR_SECONDS = 15 * 60
SETTLE_SECONDS = 30  # read this long after the close, so the closed candle is there
CHECK_EVERY_SECONDS = 10
CANDLES = 200
DAY_CANDLES = 96  # one day of 15-minute candles: the volatility is measured against these
LOW_VOL, HIGH_VOL = 0.8, 1.25

TRENDS = {"up": "上涨", "down": "下跌", "range": "震荡", "": "看不出"}
STATES = {"long": "只允许做多", "short": "只允许做空", "both": "多空都允许", "none": "不交易"}
VOLS = {"low": "低", "mid": "中", "high": "高", "": "看不出"}

_ABOUT = re.compile(r"状态推送|(?:15|十五)\s*分钟?\s*(?:k\s*线|状态)|三个方向", re.IGNORECASE)
_STOP = re.compile(r"停|关|取消|不用|不要|别发|算了")
_EACH = re.compile(r"每一?根")
_CHANGES = re.compile(r"变化|变了|有变")
_QUESTION = re.compile(r"为什么|为啥|什么意思|是什么|怎么算|怎么看的|准不准")
_ALERT = re.compile(r"提醒|跌破|涨破|站上|突破|收在|收盘[^后]")  # "15分钟收盘跌破 3605 提醒我" is a price alert


@dataclass(frozen=True)
class Reading:
    inst_id: str
    closed_at: float  # when the 15-minute candle closed, epoch seconds
    close: float
    trend: str  # up | down | range | ""
    vol: str  # low | mid | high | ""
    state: str  # long | short | both | none
    why: str = ""  # what holds new positions back, or narrows them, in words

    def key(self) -> tuple[str, str, str]:
        return (self.trend, self.vol, self.state)

    def as_dict(self) -> dict:
        return {"trend": self.trend, "vol": self.vol, "state": self.state, "at": self.closed_at}


def volatility(candles: list[Candle], period: int = 14) -> str:
    """"low", "mid" or "high": the latest ATR against its median over the last day; "" with too few candles."""
    if len(candles) < period + DAY_CANDLES // 2:
        return ""
    ranges = [
        max(now.high - now.low, abs(now.high - before.close), abs(now.low - before.close))
        for before, now in zip(candles, candles[1:])
    ]
    average = sum(ranges[:period]) / period
    series = [average]
    for value in ranges[period:]:
        average = (average * (period - 1) + value) / period
        series.append(average)
    usual = median(series[-DAY_CANDLES:])
    if usual <= 0:
        return ""
    ratio = series[-1] / usual
    return "low" if ratio < LOW_VOL else ("high" if ratio > HIGH_VOL else "mid")


def read(inst_id: str, candles: list[Candle], allowed: tuple[str, str]) -> Reading | None:
    """The three readings at the latest closed 15-minute candle. None without closed candles."""
    closed = [candle for candle in candles if candle.confirmed]
    if not closed:
        return None
    trend, _ = trend_of(closed)
    state, why = allowed
    last = closed[-1]
    return Reading(inst_id, last.ts / 1000 + BAR_SECONDS, last.close, trend, volatility(closed), state, why)


def line(reading: Reading, tz: tzinfo, before: dict | None = None) -> str:
    """"XAU-USD-SWAP 15分钟 09:15 收 3,812.40｜趋势 下跌｜波动 中｜只允许做空（变了：趋势 震荡→下跌）"."""
    when = datetime.fromtimestamp(reading.closed_at, tz).strftime("%H:%M")
    state = STATES[reading.state] + (f"（{reading.why}）" if reading.why else "")
    text = (
        f"{reading.inst_id} 15分钟 {when} 收 {reading.close:,.2f}｜趋势 {TRENDS[reading.trend]}｜"
        f"波动 {VOLS[reading.vol]}｜{state}"
    )
    if before:
        changed = [
            f"{label} {words.get(before.get(field, ''), '?')}→{words[getattr(reading, field)]}"
            for label, field, words in (("趋势", "trend", TRENDS), ("波动", "vol", VOLS), ("状态", "state", STATES))
            if before.get(field) != getattr(reading, field)
        ]
        if changed:
            text += f"（变了：{'，'.join(changed)}）"
    return text


@dataclass(frozen=True)
class PulseCommand:
    kind: str  # "on" or "off"
    each: bool = False  # "on": a line at every close, not only when something changed


def parse(text: str) -> PulseCommand | None:
    """"状态推送" / "15分钟状态" (on, lines when something changes), "每根15分钟K线都输出这三个方向" (on, every
    close), "停止状态推送" (off). None for anything else, and for a question about it (the AI answers those)."""
    if not _ABOUT.search(text) or _QUESTION.search(text) or _ALERT.search(text):
        return None
    if _STOP.search(text):
        return PulseCommand("off")
    return PulseCommand("on", each=bool(_EACH.search(text)) and not _CHANGES.search(text))


class Pulse:
    def __init__(
        self,
        journal,
        market,
        instrument: Callable[[], str],
        allowed: Callable[[str], tuple[str, str]],
        send: Callable[[str, str], None],
        tz: tzinfo,
        clock: Callable[[], float] = time.time,
    ):
        """`market.candles(inst_id, bar, limit)` gives the candles; `instrument()` the instrument to read;
        `allowed(inst_id)` what the day's rules allow now (Discipline.allowed_now); `send(chat_id, text)` a line."""
        self._journal = journal
        self._market = market
        self._instrument = instrument
        self._allowed = allowed
        self._send = send
        self._tz = tz
        self._clock = clock
        self._lock = threading.Lock()

    # -------------------------------------------------------------- setting

    def setting(self) -> dict | None:
        try:
            value = json.loads(self._journal.get_setting(SETTING) or "null")
        except (ValueError, TypeError):
            return None
        return value if isinstance(value, dict) and value.get("chat_id") else None

    def _keep(self, value: dict | None) -> None:
        self._journal.set_setting(SETTING, json.dumps(value, ensure_ascii=False) if value else "")

    def handle(self, text: str, chat_id: str) -> str | None:
        """The reply to "状态推送" and its kin; None when the message is not one of them."""
        command = parse(text)
        if command is None:
            return None
        if command.kind == "off":
            had = self.setting() is not None
            self._keep(None)
            return "15 分钟状态推送关了。" if had else "15 分钟状态推送本来就没开。想开就发“状态推送”。"
        now = self.reading()
        value = {"chat_id": chat_id, "each": command.each, "last": now.as_dict() if now else None}
        self._keep(value)
        how = "每根 15 分钟 K 线收盘都发一行（一天最多 96 行）" if command.each else "趋势、波动、能做哪边有一项变了，就在这里发一行"
        switch = "想只在有变化时发，说“状态推送只发变化”" if command.each else "想每根都发，说“状态推送每根都发”"
        current = f"现在是：{line(now, self._tz)}。" if now else "现在读不到 K 线，下一根收盘再看。"
        return (
            f"好的，从下一根收盘起，{how}。{current}\n"
            "趋势看 15 分钟收盘和 EMA20、EMA50；波动是 ATR 和过去一天比；状态照今天的交易计划，"
            f"停手、熔断、笔数用完或数据公布前后半小时就是“不交易”。只是提示，不会下单。{switch}；不要了说“停止状态推送”。"
        )

    # ---------------------------------------------------------------- reading

    def reading(self) -> Reading | None:
        inst_id = self._instrument()
        if not inst_id:
            return None
        try:
            candles = self._market.candles(inst_id, BAR, CANDLES)
            allowed = self._allowed(inst_id)
        except Exception as exc:  # noqa: BLE001  told at the next close instead
            log.info("15-minute state: could not read %s (%s)", inst_id, type(exc).__name__)
            return None
        return read(inst_id, candles, allowed)

    def tick(self) -> str | None:
        """Once a 15-minute candle has closed: the line it gets, sent; None when nothing is sent."""
        with self._lock:
            value = self.setting()
            if value is None:
                return None
            now = self._clock()
            due = now - now % BAR_SECONDS
            last = value.get("last") or {}
            if now - due < SETTLE_SECONDS or float(last.get("at") or 0) >= due:
                return None
            reading = self.reading()
            if reading is None or reading.closed_at < due:  # the market is shut: no new candle, nothing to say
                return None
            before = last if last.get("trend") is not None else None
            changed = before is None or (before.get("trend"), before.get("vol"), before.get("state")) != reading.key()
            self._keep({**value, "last": reading.as_dict()})
            if not (changed or value.get("each")):
                return None
            text = line(reading, self._tz, before if changed else None)
            try:
                self._send(value["chat_id"], text)
            except Exception:
                log.exception("could not send the 15-minute state")
                return None
            return text

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.tick()
            except Exception:  # keep the loop alive
                log.exception("15-minute state crashed")
            stop.wait(CHECK_EVERY_SECONDS)

