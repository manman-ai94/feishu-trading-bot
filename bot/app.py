"""Wires everything together and runs the bot."""
from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import wishes
from .alerts import AlertWatcher, PriceAlerts
from .analyst import Analyst, Usage
from .config import Config
from .crowd import Crowd
from .discipline import Discipline
from .econ import ReleaseWatcher
from .macro import Macro
from .okx_stream import BUSINESS_CHANNELS, OkxStream, Streams, business_url, stream_url
from .risk import RiskGauge
from .envfile import write_env_values
from .feishu_client import FeishuClient, IncomingMessage
from .instruments import InstrumentResolver
from .journal import Journal
from .knowledge import KnowledgeBase
from .monitor import Monitor
from .mt5_client import Mt5Client, Mt5Link, Mt5TradeClient, broker_wording
from .okx_client import OkxClient, OkxError, OkxNetworkError
from .okx_trade import OkxTradeClient
from .router import Router
from .scheduler import Scheduler
from .service import Reporter
from .tools import Toolbox
from .trail import TrailingStops
from .review import LESSONS_DAYS, LESSONS_SHOWN, Reviewer, lessons_text
from .track import Levels, Scorer, track_text_for_ai
from .trading import TradeDesk
from .releases import news_text, told
from .upkeep import Health, Upkeep, going_round, restart_text
from .history import History
from .pulse import Pulse
from .watch import PositionWatch

log = logging.getLogger(__name__)


class MaskingFormatter(logging.Formatter):
    """Writes "***" wherever a key, secret or passphrase from .env would appear in a log line, tracebacks
    included. The bot never logs them on purpose; this catches a library or an error message that does."""

    def __init__(self, fmt: str, secrets: list[str]):
        super().__init__(fmt)
        # Longest first, so a secret that contains another is masked whole. Short values are not secrets.
        self._secrets = sorted({s for s in secrets if s and len(s) >= 8}, key=len, reverse=True)

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text


def secret_values(cfg: Config) -> list[str]:
    """Every value in the configuration that must never be written anywhere."""
    return [
        cfg.feishu_app_secret, cfg.okx_api_key, cfg.okx_secret_key, cfg.okx_passphrase, cfg.anthropic_api_key,
        cfg.okx_demo_api_key, cfg.okx_demo_secret_key, cfg.okx_demo_passphrase, cfg.heartbeat_url,
    ]  # fmt: skip


def setup_logging(cfg: Config) -> None:
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    formatter = MaskingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s", secret_values(cfg))
    file_handler = RotatingFileHandler(cfg.log_dir / "bot.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(formatter)
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers = [file_handler, console]
    # At DEBUG the websockets library writes every frame, the stream's login with its key included.
    # Kept at WARNING even if someone turns the root logger down to DEBUG to look into a problem.
    logging.getLogger("websockets").setLevel(logging.WARNING)


MT5_CONNECT_MS = 20_000  # how long the MT5 package waits for the terminal


def build_okx(cfg: Config) -> OkxClient | Mt5Client:
    """The client the bot reads the account and the market with. BROKER=mt5: the MT5 account, and
    OKX's public data for what the broker does not carry."""
    if cfg.mt5:
        market = OkxClient(base_url=cfg.okx_base_url)
        return Mt5Client(market, Mt5Link(cfg.mt5_path, connect_ms=MT5_CONNECT_MS), dict(cfg.mt5_symbols))
    return OkxClient(cfg.okx_api_key, cfg.okx_secret_key, cfg.okx_passphrase, cfg.okx_base_url, cfg.okx_demo)


def build_trader(cfg: Config, reader=None) -> OkxTradeClient | Mt5TradeClient | None:
    """The client that can place orders. None unless the owner switched trading on in .env.

    TRADING=demo sends orders to OKX demo trading: with the demo keys when they
    are filled in, otherwise with the main keys (which are demo keys when
    OKX_DEMO=true). TRADING=live uses the main keys on the real account.
    BROKER=mt5: the account the MT5 terminal is logged in to, which must be a
    real one for TRADING=live and a demo one for TRADING=demo.
    """
    if cfg.mt5:
        if not cfg.trading_on or not isinstance(reader, Mt5Client):
            return None
        return Mt5TradeClient(
            reader.market, reader.link, dict(cfg.mt5_symbols), real=cfg.trading == "live", slippage_pct=cfg.trade_slippage_pct
        )
    if cfg.trading == "live":
        trader = OkxTradeClient(cfg.okx_api_key, cfg.okx_secret_key, cfg.okx_passphrase, cfg.okx_base_url, demo=False)
    elif cfg.trading == "demo" and cfg.has_okx_demo_keys:
        trader = OkxTradeClient(
            cfg.okx_demo_api_key, cfg.okx_demo_secret_key, cfg.okx_demo_passphrase, cfg.okx_base_url, demo=True
        )
    elif cfg.trading == "demo":
        trader = OkxTradeClient(cfg.okx_api_key, cfg.okx_secret_key, cfg.okx_passphrase, cfg.okx_base_url, demo=True)
    else:
        return None
    trader.trigger_px_type = cfg.trade_stop_trigger
    return trader


def build_demo_trader(cfg: Config) -> OkxTradeClient | None:
    """While trading live, a client on OKX demo trading with the demo keys, so that the rehearsal
    (模拟盘自测) can run without switching the bot off the real account. None otherwise."""
    if cfg.trading != "live" or not cfg.has_okx_demo_keys or cfg.mt5:
        return None
    trader = OkxTradeClient(cfg.okx_demo_api_key, cfg.okx_demo_secret_key, cfg.okx_demo_passphrase, cfg.okx_base_url, demo=True)
    trader.trigger_px_type = cfg.trade_stop_trigger
    return trader


def build_trade_desk(cfg: Config, journal: Journal, okx: OkxClient, resolver: InstrumentResolver, reporter=None) -> TradeDesk:
    """The trade desk is always there, so the owner can ask how trading is set up; it only gets a
    client that can place orders when trading is switched on."""

    def day_change() -> float | None:
        state = reporter.current_state() if reporter is not None else None
        return reporter.day_change(state) if state is not None else None

    return TradeDesk(cfg, journal, okx, build_trader(cfg, okx), resolver, day_change=day_change, demo_trader=build_demo_trader(cfg))


def build_crowd(cfg: Config, okx: OkxClient) -> Crowd | None:
    """Where the crowd's positions are read from. None when the owner switched that off."""
    return Crowd(okx, cfg.tz) if cfg.crowd_data else None


def build_macro(cfg: Config) -> Macro | None:
    """Where US rates and the dollar are read from (FRED). None when the owner switched that off."""
    return Macro() if cfg.macro_data else None


def build_ai(
    cfg: Config,
    okx: OkxClient,
    journal: Journal,
    crowd: Crowd | None = None,
    track: bool = True,
    macro: Macro | None = None,
) -> tuple[Analyst, InstrumentResolver, KnowledgeBase]:
    """The analyst with its tools, metered into the journal. `track=False` keeps the levels of its
    answers out of the track record (a rehearsal is not advice anyone was given)."""
    resolver = InstrumentResolver(okx)
    knowledge = KnowledgeBase(cfg.knowledge_dir)

    def record(purpose: str, usage: Usage) -> None:
        journal.record_usage(purpose, **usage.as_row())

    def month_spend() -> float:
        month_start = datetime.now(cfg.tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return journal.usage_between(month_start.timestamp(), time.time() + 1)["cost_usd"]

    def keep_levels(purpose: str, question: str, levels: Levels) -> None:
        """For the track record: the levels of an analysis, with the price at that moment."""
        try:
            ref_px = okx.ticker(levels.inst_id).last
        except (OkxError, OkxNetworkError) as exc:
            # No price means the instrument does not exist on OKX or cannot be read: nothing to score against.
            log.info("track record: %s not kept, no price (%s)", levels.inst_id, exc)
            return
        scenarios = [
            {"side": s.side, "trigger": s.trigger, "target": s.target, "invalid": s.invalid, "confidence": s.confidence}
            for s in levels.scenarios
        ]
        journal.record_analysis(purpose, levels.inst_id, levels.bias, ref_px, scenarios, question[:120])

    analyst = Analyst(
        cfg,
        toolbox=Toolbox(okx, resolver, knowledge, cfg.tz, crowd, macro),
        on_usage=record,
        month_spend=month_spend,
        on_levels=keep_levels if track else None,
    )
    if isinstance(okx, Mt5Client):
        analyst.broker_rules = okx.rules_for_ai
    analyst.attach_feedback(lambda with_account: feedback_text(cfg, journal, time.time(), with_account))
    return analyst, resolver, knowledge


def feedback_text(cfg: Config, journal: Journal, now: float, with_account: bool) -> str:
    """What the AI reads before it answers: its own track record, and the lessons of the latest
    trade reviews when the answer may show the account (they name the trader's trades)."""
    parts = []
    if cfg.track_record:
        parts.append(track_text_for_ai(journal, now, cfg.tz))
    if with_account and cfg.close_review:
        parts.append(lessons_text(journal.recent_lessons(LESSONS_SHOWN, now - LESSONS_DAYS * 86400), cfg.tz))
    return "\n\n".join(part for part in parts if part)


def start_stream(cfg: Config, monitor: Monitor, stop: threading.Event) -> Streams | None:
    """OKX's private WebSockets, which wake the monitor the moment something changes. The regular
    poll carries on regardless; without them an alert simply waits for the next tick."""
    if cfg.mt5:
        log.info("mt5: no push stream; the account is read every %d seconds", cfg.poll_seconds)
        return None
    if not cfg.okx_stream:
        log.info("okx stream: off (OKX_STREAM=false); positions are read every %d seconds", cfg.poll_seconds)
        return None
    url = cfg.okx_ws_url or stream_url(cfg.okx_base_url, cfg.okx_demo)
    if not url:
        log.warning("okx stream: no WebSocket address known for %s; set OKX_WS_URL to use it", cfg.okx_base_url)
        return None
    keys = (cfg.okx_api_key, cfg.okx_secret_key, cfg.okx_passphrase)
    private = OkxStream(*keys, url, monitor.poke)
    threading.Thread(target=private.run_forever, args=(stop,), name="okx-stream", daemon=True).start()
    business = None
    algo_url = business_url(url)
    if algo_url:
        business = OkxStream(*keys, algo_url, monitor.poke, channels=BUSINESS_CHANNELS, name="okx algo stream")
        threading.Thread(target=business.run_forever, args=(stop,), name="okx-algo-stream", daemon=True).start()
    else:
        log.info("okx stream: no business address next to %s; stop orders are read on the regular poll", url)
    return Streams(private, business)


FIRST_READ_WAIT_SECONDS = 15.0  # how long the start waits for the first account read
RESTART_DELAY_SECONDS = 2.0  # long enough for the "restarting" reply to leave


def _exit_for_restart() -> None:
    """End the process. scripts/start.bat (Windows) and the systemd unit
    (Ubuntu) start the bot again, and it reads .env afresh."""
    logging.shutdown()
    os._exit(0)


def run(cfg: Config, env_file: str | os.PathLike = ".env") -> None:
    setup_logging(cfg)
    journal = Journal(cfg.db_path)
    okx = build_okx(cfg)
    crowd = build_crowd(cfg, okx)
    macro = build_macro(cfg)
    analyst, resolver, knowledge = build_ai(cfg, okx, journal, crowd, macro=macro)
    feishu = FeishuClient(cfg.feishu_app_id, cfg.feishu_app_secret, cfg.feishu_domain)
    if cfg.mt5:
        feishu.wording = broker_wording(dict(cfg.mt5_symbols))
    gauge = RiskGauge(okx)
    reporter = Reporter(cfg, feishu, okx, analyst, journal, crowd=crowd, gauge=gauge, macro=macro)
    analyst.attach_account(lambda: reporter.account_for_ai(fresh=True), reporter.history_for_ai)
    monitor = Monitor(okx, cfg, journal, reporter.notify_event, gauge=gauge)
    reporter.monitor = monitor
    if cfg.close_review:
        reporter.reviewer = Reviewer(okx, journal, analyst, cfg, reporter)

    bot_open_id = None
    try:
        bot_open_id = feishu.bot_open_id()
    except Exception as exc:
        log.warning("could not read the bot's own open_id (%s); group messages are answered when anyone is @-mentioned", exc)

    def save_setting(name: str, value: str) -> None:
        write_env_values(Path(env_file), {name: value})

    def restart() -> None:
        threading.Timer(RESTART_DELAY_SECONDS, _exit_for_restart).start()

    desk = build_trade_desk(cfg, journal, okx, resolver, reporter)
    reporter.breaker_alert = desk.breaker_alert
    discipline = Discipline(cfg, journal, desk.account_reader, breaker=desk.breaker_text_now)
    desk.discipline = discipline
    reporter.discipline = discipline
    analyst.attach_discipline(discipline.check_setup)
    trail = TrailingStops(cfg, journal, desk.account_reader, desk, reporter.send_alert, reporter.expect_stop)
    alerts = PriceAlerts(
        journal, okx, resolver, lambda: cfg.watch_instruments[0] if cfg.watch_instruments else "",
        shares_with_group=lambda: reporter.group_shares_account, tz=cfg.tz,
    )  # fmt: skip
    watch = PositionWatch(
        journal, okx, analyst, cfg, reporter.current_state, reporter.exposure_lines, reporter.to_chat,
    )  # fmt: skip
    kept = History(journal, okx, lambda: tuple(cfg.watch_instruments[:1]), cfg.tz)
    analyst.attach_history(kept)
    pulse = Pulse(
        journal, okx, lambda: cfg.watch_instruments[0] if cfg.watch_instruments else "", discipline.allowed_now,
        lambda chat_id, text: feishu.send_text(chat_id, text), cfg.tz,
    )  # fmt: skip
    router = Router(
        cfg, feishu, okx, analyst, reporter, bot_open_id, save_setting=save_setting, restart=restart,
        resolver=resolver, knowledge=knowledge, usage=journal.usage_between, trade=desk, journal=journal,
        alerts=alerts, watch=watch, discipline=discipline, trail=trail, pulse=pulse,
    )  # fmt: skip
    log.info("trading: %s (instruments: %s)", desk.mode, ", ".join(cfg.tradable_instruments))
    log.info("owners: the owner and %d other(s) with the same rights", len(cfg.co_owner_open_ids))
    if cfg.trading_blocked:
        log.warning("trading stays off: the TRADING setting in .env cannot be honoured")
    log.info(
        "AI: questions on %s (%s, own positions %s), short follow-ups on %s (%s), deep on %s (%s), web search %s, "
        "crowd data %s, macro data %s, %d knowledge file(s), close reviews %s",
        cfg.model_daily, cfg.effort_daily, cfg.effort_account, cfg.model_short, cfg.effort_short, cfg.model_deep, cfg.effort_deep,
        "on" if cfg.web_search else "off", "on" if crowd is not None else "off",
        "on" if macro is not None else "off", len(knowledge.summary()), "on" if cfg.close_review else "off",
    )  # fmt: skip

    limits = []
    if cfg.plan_max_trades:
        limits.append(f"{cfg.plan_max_trades} new position(s) a day")
    if cfg.loss_streak_stop:
        limits.append(f"stop after {cfg.loss_streak_stop} losses in a row")
    if cfg.plan_max_loss_pct:
        limits.append(f"or a day's loss of {cfg.plan_max_loss_pct:g}%")
    log.info(
        "discipline: plan %s, %s; trailing stops %s",
        "required" if cfg.plan_required else "not required", ", ".join(limits) or "no daily limits",
        "on" if trail.enabled() else "off",
    )  # fmt: skip

    stop = threading.Event()
    if cfg.has_account:
        # The first read on the monitor's own thread: the start-up card shows the positions when it comes in time,
        # and a terminal or exchange that does not answer cannot hold the start (and the connection to Feishu) back.
        threading.Thread(target=monitor.run_forever, args=(stop,), name="monitor", daemon=True).start()
        if not monitor.first_read.wait(FIRST_READ_WAIT_SECONDS):
            log.warning("the first account read takes long: starting without it")
        stream = start_stream(cfg, monitor, stop)
        desk.stream_status = stream.status if stream is not None else (lambda: f"没开，每 {cfg.poll_seconds} 秒读一次账户")
    else:
        log.warning("no OKX keys configured: position monitoring is off")
    if cfg.mt5:
        log.info("broker: MT5 (%s), OKX for public market data only", ", ".join(f"{b}={s}" for b, s in cfg.mt5_symbols))

    scheduler = Scheduler(
        cfg,
        journal,
        {
            "morning": lambda: reporter.send_brief("morning"),
            "evening": lambda: reporter.send_brief("evening"),
            "weekly": reporter.send_weekly_review,
            "weekend": reporter.send_weekend_check,
            "plan": reporter.scheduled_plan,
        },
    )
    threading.Thread(target=scheduler.run_forever, args=(stop,), name="scheduler", daemon=True).start()
    def run_job(job: dict) -> None:
        """A job in the alert table is due: a cancellation confirmed when it was set, or a second look."""
        if job.get("action") == "cancel":
            done = desk.run_job(job)
            reporter.send_alert(done.title, done.text)
        elif job.get("action") == "recheck":
            router.recheck(job)

    watcher = AlertWatcher(journal, okx, reporter.send_alert, tz=cfg.tz, act=run_job)
    threading.Thread(target=watcher.run_forever, args=(stop,), name="alerts", daemon=True).start()
    log.info("price alerts: %d active", len(journal.alerts("active")))
    if cfg.has_account:
        threading.Thread(target=trail.run_forever, args=(stop,), name="trail", daemon=True).start()
    threading.Thread(target=kept.run_forever, args=(stop,), name="history", daemon=True).start()
    if cfg.has_account:
        threading.Thread(target=pulse.run_forever, args=(stop,), name="pulse", daemon=True).start()
        log.info("15-minute state: %s", "on" if pulse.setting() else "off")
    if cfg.has_account:
        threading.Thread(target=watch.run_forever, args=(stop,), name="watch", daemon=True).start()
        watching = watch.watching()
        log.info("position watch: %s", f"every {watching.hours:g} hour(s)" if watching else "off")
    if cfg.has_account:
        release_watcher = ReleaseWatcher(
            journal, okx, reporter.current_state, reporter.send_alert, cfg.tz,
            note_wish=lambda text: wishes.record(journal, text, "auto", "", time.time()),
        )  # fmt: skip
        threading.Thread(target=release_watcher.run_forever, args=(stop,), name="releases", daemon=True).start()
    if cfg.track_record:
        scorer = Scorer(journal, okx, cfg.track_window_hours)
        threading.Thread(target=scorer.run_forever, args=(stop,), name="track", daemon=True).start()

    health = Health(journal, lambda: threading.Timer(RESTART_DELAY_SECONDS, _exit_for_restart).start())
    if cfg.has_account:
        # MT5: a read waits up to MT5_CONNECT_MS for the terminal, which must not count as the monitor stuck.
        health.watch("monitor", going_round(lambda: monitor.cycles), limit=max(3 * cfg.poll_seconds, 90 if cfg.mt5 else 0))
    health.watch("feishu", feishu.connected)
    upkeep = Upkeep(cfg, journal, health=health)
    downtime = upkeep.downtime()  # read before this run's first heartbeat overwrites it
    if downtime is not None:
        log.warning("the bot was not running for about %d minute(s)", (downtime[1] - downtime[0]) // 60)
    threading.Thread(target=upkeep.run_forever, args=(stop,), name="upkeep", daemon=True).start()

    try:
        restarted = restart_text(journal, time.time(), cfg.tz)
        news = news_text(journal)
        if news:
            log.info("first run of this version: the start-up card says what changed")
        reporter.send_startup(downtime, restarted=restarted, news=news)
        told(journal)
    except Exception:
        log.exception("could not send the start-up message")
    if cfg.plan_required:  # after the start-up card: a trading day without its plan gets one now
        threading.Thread(target=reporter.plan_if_missing, name="plan", daemon=True).start()

    # Messages are handled on worker threads so a slow AI answer never blocks
    # the connection to Feishu.
    workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="msg")

    def on_message(message: IncomingMessage) -> None:
        workers.submit(router.handle, message)

    log.info("connecting to Feishu (long connection) ...")
    try:
        feishu.listen(on_message)  # blocks
    finally:
        stop.set()
        workers.shutdown(wait=False)
