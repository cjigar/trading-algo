"""Trading orchestrator: wires the full pipeline and owns the daily lifecycle.

Pipeline: tick -> candle builder -> strategy -> risk -> execution -> position/P&L tracker,
with exits driven off option ticks and an independent square-off. Runs in its own process
(never inside Streamlit). Mode gating selects the paper fill engine or the live Kotak broker;
live requires explicit confirmation before real orders are armed.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from algo_trading.broker.base import BrokerClient, OrderRejected
from algo_trading.broker.order_feed import (
    OrderTagRegistry,
    UnattributedOrder,
    normalize_order_event,
)
from algo_trading.broker.report_normalize import (
    normalize_position_row,
    order_row_identity,
    order_row_tag,
    order_row_time_utc,
)
from algo_trading.config.secrets import KotakSecrets, load_secrets
from algo_trading.config.settings import Settings, get_settings
from algo_trading.core.events import EventBus, Topic
from algo_trading.domain.enums import (
    AlgoState,
    ExchangeSegment,
    OptionType,
    OrderState,
    Side,
    TradingMode,
    Underlying,
)
from algo_trading.domain.models import (
    Instrument,
    OrderEvent,
    OrderRequest,
    Signal,
    Tick,
    Trade,
)
from algo_trading.execution.exit_manager import ExitManager
from algo_trading.execution.order_manager import OrderManager
from algo_trading.execution.paper_broker import PaperBroker
from algo_trading.execution.position_tracker import PositionTracker
from algo_trading.execution.signal_translator import SignalTranslator
from algo_trading.instruments.option_resolver import WeeklyOptionResolver
from algo_trading.instruments.scrip_master import ScripMaster
from algo_trading.observability.logging import get_logger
from algo_trading.persistence.db import create_engine_from_settings
from algo_trading.persistence.repositories import Repository
from algo_trading.risk.risk_manager import (
    UNCONFIRMED_SUBMIT,
    RiskDecision,
    RiskManager,
    UnknownSubmit,
)
from algo_trading.strategy.base import Strategy
from algo_trading.strategy.candle_builder import CandleBuilder
from algo_trading.strategy.vwap_breakout import VwapBreakoutStrategy

log = get_logger("core.orchestrator")

# Minimum gap between feed-driven unknown-submit settlements. This is an INCIDENT throttle: it
# spaces reads of the hard-rate-limited order_report when unattributable fills arrive in a burst,
# and the 5s poller settles anything it defers. Deliberately not a feed-recovery setting.
_UNATTRIBUTED_SETTLE_THROTTLE_SECONDS = 60.0
# How many unattributable fills are kept as evidence per instrument. One is enough to hold a
# block; the cap only stops a misbehaving feed from growing this without bound.
_MAX_UNATTRIBUTED_PER_SYMBOL = 16
# How far BEFORE our own ``submitted_at`` a broker stamp may fall and still be treated as
# possibly-ours. This is CLOCK SKEW, not stamp resolution.
#
# ``submitted_at`` comes from the container host's clock; ``ordDtTm`` is Kotak's, at one-second
# resolution. Nothing synchronises the two. Truncating to the second (the old and only tolerance)
# covers resolution and NOTHING of skew: both sides truncate, so with ``submitted_at`` at
# 10:30:05.100 a mere 400 ms of host lead makes the broker stamp 10:30:04, and 10:30:04 <
# 10:30:05 dropped a LIVE order out of the scan, concluded "absent", and released the entry
# block onto a second real order.
#
# Widening is monotonically safe in the direction that matters: every in-window match only ever
# HOLDS (``scan.matches`` and ``scan.unreadable`` both return None), so more rows inside the
# window can add holds and can never add a release. It must still be BOUNDED -- an unbounded
# window would strand the register on any older lookalike, which is the opposite failure and one
# this branch has already shipped once.
_SUBMIT_WINDOW_CLOCK_SKEW_GRACE = timedelta(seconds=5)


class LiveModeNotArmedError(RuntimeError):
    """Raised when live mode is requested without the explicit confirmation."""


@dataclass(frozen=True)
class _WindowScan:
    """What one pass over an order report saw inside an unconfirmed submit's time window.

    ``evaluable`` False means no row carried a readable order time, so the window says nothing --
    which is not the same as a readable window that found no match. ``unreadable`` counts rows
    that qualified on identity and time but whose event could not be built: those may be ours, so
    they are evidence against absence.
    """

    evaluable: bool
    matches: tuple[OrderEvent, ...]
    unreadable: int


_IST = ZoneInfo("Asia/Kolkata")
_HISTORY_INTERVALS = {1: "1min", 3: "3min", 5: "5min", 10: "10min", 15: "15min", 30: "30min", 60: "60min"}
# historical_data addresses an index by NAME, not by the websocket token: "nse_cm|26000" is
# rejected ("Invalid neosymbol") while "nse_cm|Nifty 50" works (probed live).
_INDEX_NEOSYMBOL = {
    Underlying.NIFTY: "nse_cm|Nifty 50",
    Underlying.BANKNIFTY: "nse_cm|Nifty Bank",
    Underlying.SENSEX: "bse_cm|SENSEX",
}
_BACKFILL_LOOKBACK_DAYS = 5


def _naive_utc(dt: datetime) -> datetime:
    """A datetime as naive UTC -- the convention every stored/compared datetime here follows.

    ``UnattributedOrder.at`` is tz-aware (the feed's own instant, converted at the boundary) while
    ``UnknownSubmit.submitted_at`` is naive UTC, and comparing the two raw raises TypeError.
    """
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo is not None else dt


def _underlying_symbol(underlying: Underlying) -> str:
    """Symbol used for the underlying's candle stream (index feed)."""
    return f"{underlying.value}-IDX"


def _coerce_enum(enum_cls, value, default):
    """Coerce a broker-supplied string to an enum, falling back for odd/unmapped values."""
    try:
        return enum_cls(value)
    except (ValueError, KeyError):
        return default


@dataclass
class _ChainSpot:
    """What the last ``option_chain`` refresh told us about an underlying's index level.

    This is the system's ONLY live spot: the index cash tokens (``nse_cm|26000``, ``bse_cm|1``)
    answer ``last_traded_price=0.0`` on every SDK path and never update, so nothing is derived
    from them any more.

    ``basis`` (future - spot, measured inside a single response) is None whenever the future was
    unreadable or the gap implausible; ``future_symbol`` is the contract it was measured on, so a
    rolled-over future's ticks cannot be read against another month's basis.
    """

    ltp: Decimal
    prev_close: Decimal | None = None
    basis: Decimal | None = None
    future_symbol: str | None = None
    # Monotonic time the level was accepted, so chain_health can answer "is the one input
    # everything now depends on still arriving?" rather than only "what was it". Monotonic
    # because every AGE decided from it (basis staleness, spot_age_s) must survive a wall-clock
    # step.
    at: float = 0.0
    # The same instant as NAIVE UTC wall clock, for persistence. Fixed when the level is
    # accepted rather than re-derived per write, so republishing a held level is byte-identical
    # and an updated_at that MOVED always means a genuinely newer observation. Naive
    # deliberately: a tz-aware value bound into a `timestamp without time zone` column is
    # silently shifted by the server's TimeZone GUC.
    at_wall: datetime | None = None


class Orchestrator:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        scrip_master: ScripMaster,
        broker: BrokerClient | None = None,
        strategy: Strategy | None = None,
        secrets: KotakSecrets | None = None,
        repo: Repository | None = None,
        neo_client: Any = None,
        account_client: BrokerClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._secrets = secrets
        self._neo_client = neo_client  # authenticated Kotak client (live mode)
        # READ-ONLY account source, separate from the order path. Capture wires a PaperBroker so
        # no order can reach the live API; that also made it blind to hand-placed legs, so the
        # dashboard showed no broker positions and no live M2M. This restores the three account
        # READS without restoring the ability to write. None => read off ``_broker`` as before.
        self._account_client = account_client
        self.index_backfill_unavailable = False  # set when the broker rejects the index symbol
        self._coordinator: Any = None  # LiveFeedCoordinator, set by attach_live_feeds()
        self._last_feed_recovery: float | None = None  # monotonic ts of the last stale-feed reconnect
        self._broker_marked_tokens: set[str] = set()  # broker-position tokens subscribed for M2M pricing
        self._bus = EventBus()
        self._ltp: dict[str, Decimal] = {}  # instrument_token -> last ltp
        self._underlying_token: dict[str, Underlying] = {}  # index token -> underlying
        self._fut_token: dict[str, Underlying] = {}  # near-month futures token -> underlying (ticker)
        self._fut_symbol: dict[str, str] = {}  # near-month futures token -> trading symbol
        self._fut_mismatch_logged: set[str] = set()  # futures tokens already reported as crossed
        self._fut_no_basis_logged: set[str] = set()  # futures tokens reported as not yet usable
        self._fut_stale_basis_logged: set[str] = set()  # futures tokens reported as aged-out
        # Per underlying: the chain's own spot/prev-close/basis (the index cash feed is dead).
        self._chain_spot: dict[Underlying, _ChainSpot] = {}
        self._prev_close_published: dict[str, Decimal] = {}  # underlying -> last baseline written
        self._lock = threading.RLock()

        self._repo: Repository = repo or Repository(create_engine_from_settings(self._settings))

        self._scrip_master = scrip_master
        self._positions = PositionTracker()
        self._exits = ExitManager(self._settings)
        self._risk = RiskManager(self._settings, self._repo, self._positions)
        self._resolver = WeeklyOptionResolver(scrip_master)
        self._translator = SignalTranslator(self._settings, self._resolver)

        self._oi_mode = self._settings.strategy == "oi_selling"
        self._short_tokens: dict[str, Any] = {}  # option token -> Instrument (open shorts)
        self._chain_rotation = 0  # which traded underlying refreshes its REST chain next
        self.chain_refresh_failures: dict[Underlying, int] = {}  # consecutive, reset on success
        self.chain_refresh_failures_total: dict[Underlying, int] = {}
        self._oi_chains: dict[Underlying, Any] = {}  # underlying -> OptionChainManager
        self._oi_strategies: dict[Underlying, Any] = {}  # underlying -> OiSellingStrategy
        if self._oi_mode:
            from algo_trading.feed.option_chain import OptionChainManager
            from algo_trading.persistence.snapshot_writer import SnapshotWriter
            from algo_trading.strategy.oi_selling import OiSellingStrategy

            self._writer = SnapshotWriter(
                self._repo,
                flush_seconds=float(self._settings.snapshot_min_interval_seconds) or 2.0,
                min_interval_seconds=float(self._settings.snapshot_min_interval_seconds),
            )
            # Chains are captured for the capture set (data-only); strategies (and thus orders) are
            # built ONLY for oi_underlyings. The capture set always includes every traded underlying
            # so each strategy has a chain, but capturing SENSEX never arms trading it.
            capture_underlyings = getattr(
                self._settings, "chain_capture_underlyings", self._settings.oi_underlyings
            )
            capture_set = list(dict.fromkeys([*capture_underlyings, *self._settings.oi_underlyings]))
            for u in capture_set:
                self._oi_chains[u] = OptionChainManager(
                    self._settings, self._resolver, subscribe=self._subscribe_option,
                    snapshot_writer=self._writer, underlying=u,
                )
            for u in self._settings.oi_underlyings:
                self._oi_strategies[u] = OiSellingStrategy(
                    self._settings, self._oi_chains[u], underlying=u
                )
            self._strategy: Any = None  # not used in OI mode
        else:
            self._strategy = strategy or VwapBreakoutStrategy(self._settings)

        self._broker = broker or self._build_broker()
        # broker_order_id -> client_tag. ONE registry, shared by the order manager (which writes
        # it at submit time) and the live order feed (which reads it to attribute a frame that
        # carries no tag of any kind). The resolver is its persisted half, so fills can still be
        # attributed by a process that restarted mid-order.
        self._order_tags = OrderTagRegistry(resolver=self._repo.client_tag_for_broker_order_id)
        self._orders = OrderManager(
            self._broker, self._repo, self._settings,
            on_fill=self._on_fill,
            on_unknown_outcome=self._on_unknown_submit_outcome,
            tags=self._order_tags,
        )
        # Monotonic time of the last feed-driven unknown-submit settlement, so a burst of
        # unattributable fills cannot turn into a burst of order_report reads.
        self._last_unattributed_settle: float | None = None
        # Fills the order feed could not attribute, by upper-cased trading symbol. These are
        # EVIDENCE, not bookkeeping: while one matches an unconfirmed leg, that leg's entry block
        # can never be released as "absent" or "nothing executed" — a fill in hand is evidence
        # against absence exactly as an unreadable in-window row is (see commit 0da71b1).
        self._unattributed_fills: dict[str, list[UnattributedOrder]] = {}
        # Per symbol, how many evidence entries the cap has evicted this session. Drives a
        # throttled WARNING: a cap that drops evidence silently is indistinguishable from a cap
        # that was never reached.
        self._unattributed_evictions: dict[str, int] = {}
        # Instruments this ACCOUNT traded today through this algo (symbol + token), read once per
        # session from the day's order rows. See _fill_could_be_ours.
        self._traded_today_symbols: set[str] = set()
        self._traded_today_tokens: set[str] = set()
        # client_tags whose block is already held by an unattributable fill. The hold cannot
        # resolve by itself, so announcing it per poller pass (~720 lines an hour) would re-fill
        # the very channel the relevance gate exists to keep clean.
        self._fill_in_flight_logged: set[str] = set()

        self._candles: dict[str, CandleBuilder] = {
            _underlying_symbol(u): CandleBuilder(_underlying_symbol(u), self._settings.candle_timeframe_minutes)
            for u in self._settings.underlyings
        }

        # Display-only indicator candles: independent of the trading candle, built for Nifty on
        # each configured timeframe and persisted for the read-side indicator panel.
        self._indicator_builders: dict[tuple[Underlying, int], CandleBuilder] = {}
        if getattr(self._settings, "indicators_enabled", False):
            for u in self._settings.underlyings:
                if u is not Underlying.NIFTY:
                    continue
                for tf in self._settings.indicator_timeframes:
                    self._indicator_builders[(u, tf)] = CandleBuilder(_underlying_symbol(u), tf)

        self._exit_symbol_token: dict[str, str] = {}  # option token -> trading symbol

        self._wire_bus()

    def _subscribe_option(self, token: str, segment) -> None:
        """Subscribe an option's quotes if a live coordinator is attached (chain manager callback)."""
        if self._coordinator is not None:
            self._coordinator.subscribe_option(token, segment)

    # -- Mode gating -------------------------------------------------------------------

    def _build_broker(self) -> BrokerClient:
        if self._settings.mode is TradingMode.LIVE:
            if not self._settings.live_armed:
                raise LiveModeNotArmedError(
                    "ALGO_MODE=live requires ALGO_CONFIRM_LIVE=YES to arm real orders."
                )
            return self._build_live_broker()
        log.info("broker_paper_mode")
        return PaperBroker(ltp_provider=lambda token: self._ltp.get(token))

    def _build_live_broker(self) -> BrokerClient:  # pragma: no cover - needs the SDK + creds
        from algo_trading.broker.kotak_client import KotakClient

        if self._neo_client is None:
            # No pre-authenticated client supplied: log in here.
            from algo_trading.broker.auth import SessionManager

            session = SessionManager(self._settings, self._secrets or load_secrets())
            self._neo_client = session.login()
            self._session = session
        client = KotakClient(self._settings, neo_client=self._neo_client)
        log.warning("broker_live_mode_armed")
        return client

    # -- Bus wiring --------------------------------------------------------------------

    def _wire_bus(self) -> None:
        self._bus.subscribe(Topic.TICK, self._handle_tick)
        self._bus.subscribe(Topic.CANDLE, self._handle_candle)
        self._bus.subscribe(Topic.ORDER_EVENT, self._orders.handle_event)

    # -- Public entry points -----------------------------------------------------------

    def publish_tick(self, tick: Tick) -> None:
        self._bus.publish(Topic.TICK, tick)

    def publish_order_event(self, event: OrderEvent) -> bool:
        """Apply an order event. True when a subscriber RECORDED a fill for it.

        The order feed reads that answer: an attributed fill that books nothing means the
        position tracker cannot see live exposure and exits cannot arm, which is an incident the
        feed reports loudly rather than a value to discard.
        """
        return any(result is True for result in self._bus.publish(Topic.ORDER_EVENT, event))

    def register_index_token(self, token: str, underlying: Underlying) -> None:
        self._underlying_token[token] = underlying

    def register_future_token(
        self, token: str, underlying: Underlying, trading_symbol: str | None = None
    ) -> None:
        """Track an underlying's near-month future. Its ticks feed the dashboard ticker AND,
        once a basis has been measured, keep ATM moving between chain refreshes.

        ``trading_symbol`` is retained so a tick can be matched against the contract the basis
        was measured on -- see :meth:`_track_atm_from_future`. Registering without one is allowed
        (the ticker still works) but DISABLES ATM tracking for that token, because the match
        fails closed; it is announced here rather than discovered mid-incident."""
        self._fut_token[token] = underlying
        if trading_symbol:
            self._fut_symbol[token] = trading_symbol
        else:
            log.warning("future_registered_without_symbol", underlying=underlying.value,
                        token=token,
                        detail="ATM cannot track this future: its ticks cannot be matched to the "
                               "contract a basis was measured on")

    def start_session(self) -> AlgoState:
        # Per-session state, cleared because this is called again at each market open: a process
        # that runs past IST midnight would otherwise suppress the new day's prev-close baseline
        # (the value is unchanged, so the "only on change" guard would skip it) and report a
        # crossed future contract once ever rather than once per rollover. The levels themselves
        # are rebuilt by the first chain refresh seconds later.
        self._chain_spot.clear()
        self._prev_close_published.clear()
        self._fut_mismatch_logged.clear()
        self._fut_no_basis_logged.clear()
        self._fut_stale_basis_logged.clear()
        # Broker order ids are not guaranteed unique across days and this process runs for weeks:
        # an entry cached yesterday would attribute today's fill to a tag that is no longer live.
        self._order_tags.prune_stale()
        self._load_traded_instruments()
        self._fill_in_flight_logged.clear()
        # Yesterday's unattributable fills must not hold today's blocks: a new session's
        # unconfirmed submits are new orders, and the old evidence has been reported already.
        self._unattributed_fills.clear()
        self._unattributed_evictions.clear()
        state = self._risk.start_session()
        if self._oi_mode:
            for strat in self._oi_strategies.values():
                strat.on_session_start()
        else:
            self._strategy.on_session_start()
        self._orders.reconcile()
        log.info("session_started", state=state.value, mode=self._settings.mode.value)
        return state

    def stop_session(self) -> None:
        self._risk.stop_session()
        log.info("session_stopped")

    def reconcile(self) -> None:
        """Capture current broker positions/orders without arming the session.

        Called at boot outside the trading window so the dashboard shows broker state pre-market
        while the algo stays IDLE (no entries until the 09:15 market-open arm)."""
        self._orders.reconcile()

    def attach_live_feeds(self) -> bool:
        """Wire the live Kotak websockets into the pipeline. No-op without an authenticated
        client (paper mode). Returns True if the live feed was started."""
        if self._neo_client is None:
            log.info("live_feeds_skipped", reason="no authenticated client (paper mode)")
            return False
        from algo_trading.broker.live_feed import LiveFeedCoordinator

        coordinator = LiveFeedCoordinator(
            self._settings,
            self._neo_client,
            on_tick=self.publish_tick,
            on_order_event=self.publish_order_event,
            order_tags=self._order_tags,
            on_unattributed_order=self._on_unattributed_order_fill,
            unattributed_relevance=self._fill_could_be_ours,
        )
        # Map each configured index token to its underlying so index ticks build candles.
        subscribed = []
        for u in self._settings.underlyings:
            token = self._settings.index_token_for(u)
            if token:
                self.register_index_token(token, u)
                subscribed.append(u.value)
        # Capturing an underlying's chain needs its index feed (index tick -> ATM -> window),
        # and index feeds follow `underlyings`. A captured underlying missing from `underlyings`
        # (or lacking an index token) would silently capture nothing — warn loudly instead.
        capture = getattr(
            self._settings, "chain_capture_underlyings", self._settings.oi_underlyings
        )
        uncaptured = [u.value for u in capture if u.value not in subscribed]
        if uncaptured:
            log.warning(
                "capture_underlying_without_index_feed",
                underlyings=uncaptured,
                hint="add them to ALGO_UNDERLYINGS and set their index token, else chain capture is silent",
            )
        coordinator.start()
        self._coordinator = coordinator
        # Subscribe each underlying's near-month future so its live LTP feeds the rate ticker.
        # Display-only: never traded, and failure here must not affect index/option feeds.
        self._subscribe_index_futures()
        if not subscribed:
            log.warning("no_index_tokens_configured",
                        hint="set ALGO_NIFTY_INDEX_TOKEN / ALGO_SENSEX_INDEX_TOKEN")
        # Said ONCE, here, rather than waiting silently for a tick that never comes: the index
        # cash subscription is kept (it costs nothing and would start working if Kotak ever fixed
        # it) but it is no longer a price source. ATM and the ticker's spot come from the
        # option_chain response's own spot block; see refresh_chain_snapshots().
        # INFO, not WARNING: this is a known, permanent, expected state of every startup, and a
        # warning that always fires is how a real one gets missed. The actionable events are the
        # chain_spot_* refusals, which fire only when the replacement input misbehaves.
        log.info(
            "index_cash_not_a_price_source",
            underlyings=subscribed,
            detail="index cash tokens answer last_traded_price=0.0 and never update on any SDK "
                   "path; ATM and index_spots come from the option_chain spot block instead",
        )
        log.info("live_feeds_attached", underlyings=subscribed)
        return True

    def feed_is_stale(self) -> bool:
        """True if the live quote feed has gone stale (used as a halt condition)."""
        return self._coordinator is not None and self._coordinator.is_stale()

    def recover_stale_feed(self, now: float | None = None) -> bool:
        """Reconnect the quote feed when it has gone quiet. Returns True if a reconnect was made.

        Call this from the process's main loop. It exists because a subscription issued before
        the websocket finishes connecting is silently dropped by the SDK — the feed then sits
        open and empty until the socket is torn down, which cost ~3 minutes of a live session in
        production. ``stale_feed_seconds`` decides "quiet for too long"; attempts are spaced by
        ``feed_recover_cooldown_seconds`` so a genuinely idle market (or a broker-side outage)
        cannot turn this into a reconnect loop.

        It also revives the ORDER feed, which is a separate socket with no heartbeat of its own:
        no orders means no frames, so staleness cannot be measured for it and nothing else in
        the loop would notice its run had ended. ``ensure_order_feed`` is idempotent, gated on
        the feed window and rate-limited, and runs before the staleness check because a dead
        order feed is invisible while quotes keep flowing.
        """
        if self._coordinator is None:
            return False
        try:
            self._coordinator.ensure_order_feed()
        except Exception:  # noqa: BLE001 - must never stop the quote feed's own recovery
            log.exception("order_feed_ensure_failed")
        if not self._coordinator.is_stale():
            return False
        now = now if now is not None else time.monotonic()
        cooldown = self._settings.feed_recover_cooldown_seconds
        if self._last_feed_recovery is not None and (now - self._last_feed_recovery) < cooldown:
            return False
        self._last_feed_recovery = now
        log.warning("feed_stale_reconnecting", stale_seconds=self._settings.stale_feed_seconds)
        ok = self._coordinator.reconnect()
        log.info("feed_reconnect_result", ok=ok)
        return ok

    def flush_snapshots(self) -> int:
        """Flush any buffered option-chain snapshots to the DB (OI mode). Returns rows written."""
        if self._oi_mode and self._writer is not None:
            return self._writer.flush()
        return 0

    def purge_expired_snapshots(self, today: date | None = None) -> int:
        """Expiry-aligned retention: delete chain snapshots whose contract expiry has passed.
        No-op unless chain_retention_mode == 'expiry'. Returns the number of rows deleted."""
        if getattr(self._settings, "chain_retention_mode", "expiry") != "expiry":
            return 0
        return self._repo.purge_expired_chain_snapshots(today)

    def write_pnl_snapshot(self) -> int:
        """Publish current P&L and the open positions' prices for the dashboard process.

        The dashboard has no broker session: it rebuilds positions by replaying the day's trades,
        which leaves every position marked at its own fill price and unrealized P&L stuck at zero.
        Publishing the prices behind our own numbers is what lets it mark them properly.

        Only open positions' tokens are published — the rest of the chain feed is of no use to the
        dashboard's P&L and its history is already in ``option_chain_snapshots``. Returns the
        number of quotes written.
        """
        positions = self._positions.open_positions()
        self._repo.record_pnl(self._positions.realized_pnl(), self._positions.unrealized_pnl())
        quotes = {
            token: self._ltp[token]
            for token in (p.instrument.instrument_token for p in positions)
            if token in self._ltp
        }
        return self._repo.upsert_live_quotes(quotes)

    def _subscribe_index_futures(self) -> None:
        """Resolve and subscribe each underlying's near-month future so its LTP feeds the ticker.

        Display-only and fail-soft: a missing scrip master, an unresolved contract, or a bad
        subscribe for one underlying must never disturb the index/option feeds the algo trades on.
        """
        if self._coordinator is None or self._scrip_master is None:
            return
        for u in self._settings.underlyings:
            try:
                fut = self._scrip_master.near_month_future(u)
                if fut is None:
                    log.info("index_future_unresolved", underlying=u.value)
                    continue
                self.register_future_token(fut.instrument_token, u, fut.trading_symbol)
                self._coordinator.subscribe_option(fut.instrument_token, fut.exchange_segment)
                log.info("index_future_subscribed", underlying=u.value,
                         symbol=fut.trading_symbol, expiry=str(fut.expiry))
            except Exception:  # noqa: BLE001
                log.exception("index_future_subscribe_failed", underlying=u.value)

    def refresh_india_vix(self) -> bool:
        """Fetch India VIX from NSE and publish it to the rate ticker. Kotak does not carry India
        VIX, so it comes from NSE's public allIndices API. Display-only and fail-soft: a failed or
        disabled fetch leaves the last value to age to stale and never disturbs the trading loop.

        Writes two ``index_spots`` rows under ``INDIAVIX``: today's ``last`` and a prior-day row
        (NSE's ``previousDay``) holding ``previousClose`` — so the existing day-change machinery
        renders VIX with the correct change, no ticker/schema changes needed. Returns True on write.
        """
        if self._settings.india_vix_source != "nse":
            return False
        from algo_trading.feed.india_vix import fetch_india_vix

        quote = fetch_india_vix()
        if quote is None:
            return False
        # Prior-day baseline first (dated NSE's previous trading day) so the change is measured
        # against the real close; then today's live level.
        if quote.prev_day is not None:
            self._repo.upsert_index_spots({"INDIAVIX": quote.prev_close}, trading_day=quote.prev_day)
        self._repo.upsert_index_spots({"INDIAVIX": quote.last})
        return True

    def write_index_spots(self) -> int:
        """Publish the current index spot (and near-month futures LTP) per underlying for the
        dashboard rate ticker.

        The chain's own spot wins over anything the index cash feed stored in ``self._ltp``:
        those tokens answer 0 and never update, so on the live account they contribute nothing
        and the dict comprehension below is simply empty. It is kept because paper/backtest runs
        and any exchange that does quote index cash still publish through it.

        Returns the number of underlyings written.
        """
        spots = {
            underlying.value: self._ltp[token]
            for token, underlying in self._underlying_token.items()
            if token in self._ltp
        }
        spots.update({u.value: state.ltp for u, state in self._chain_spot.items()})
        # Each chain level is stamped with WHEN IT WAS OBSERVED, not when this row was written.
        # _record_chain_spot already drops a level whose refresh brought an unusable spot, but
        # when the chain CALL fails -- rate limit, auth expiry, network -- it is never reached at
        # all and the held level survives. Writing `now` for it rewrote the same ltp with a fresh
        # updated_at every cycle, so the dashboard's age_seconds read ~0 and its stale flag never
        # fired: the ticker showed an hour-old spot as live. The price is still published (it is
        # the last thing we actually know); only the claim about its freshness is corrected.
        spot_times = {
            u.value: state.at_wall
            for u, state in self._chain_spot.items()
            if state.at_wall is not None
        }
        futures = {
            underlying.value: self._ltp[token]
            for token, underlying in self._fut_token.items()
            if token in self._ltp
        }
        written = self._repo.upsert_index_spots(spots, futures=futures, spot_times=spot_times)
        self._publish_chain_prev_closes()
        return written

    def _publish_chain_prev_closes(self) -> None:
        """Publish each underlying's ``spot.prevClose`` as the prior-day baseline the ticker's
        day change is measured against (``prev_index_closes`` reads the most recent EARLIER row,
        which is how the India VIX path already works).

        ``future.prevClose`` is never used for this: it reads 10643360 for NIFTY -- an OI-scale
        number, not a price -- and is untrusted exactly like ``oi.chg``.

        Written only when the value CHANGES, so this is one write per underlying per day rather
        than one per cycle.

        Dated with ``date.today()`` -- the SAME clock the read side uses (``_today_str`` ->
        ``date.today()``) and NOT the IST calendar date. Mixing the two puts one key on two
        clocks: on a UTC host between 18:30 and 24:00 UTC the IST date is already tomorrow, so an
        IST-dated "yesterday" equals the host's today and this write COLLIDES with the live row on
        ``(trading_day, underlying)`` -- the ticker then shows yesterday's close as the live price
        and the day change silently falls back to ``day_open`` for the whole session. The
        production host is UTC, squarely inside that window.

        Whether the resulting date was itself a trading day does not matter:
        ``prev_index_closes`` only asks which stored row is the most recent EARLIER one. (The
        India VIX path differs -- it passes NSE's *stated* ``previousDay`` and never derives a
        date; this one has no such field to pass.)
        """
        pending = {
            u.value: state.prev_close
            for u, state in self._chain_spot.items()
            if state.prev_close is not None
            and self._prev_close_published.get(u.value) != state.prev_close
        }
        if not pending:
            return
        self._repo.upsert_index_spots(pending, trading_day=date.today() - timedelta(days=1))
        self._prev_close_published.update(pending)

    def refresh_broker_account(self) -> dict:
        """Poll the broker account (positions, orders, trades) and persist it for the dashboard.

        Read-only: never places/modifies orders and never arms the session. Each broker read and
        each persist is independently fail-safe so a single failing endpoint (or a transient broker
        error) still lets the others refresh — a stale panel beats a dead loop. In paper mode the
        broker returns its own book / empty reports, so this is a harmless no-op. Returns a summary.
        """
        from algo_trading.broker.report_normalize import normalize_order_row

        summary = {"positions": 0, "orders": 0, "trades": 0, "marked": 0}
        # The account READS come from the read-only client when one is wired (capture mode),
        # otherwise from the order broker itself (run_algo), which is the historical behaviour.
        reader = self._account_client or self._broker

        positions: list[dict] = []
        try:
            positions = reader.positions()
            summary["positions"] = self._repo.replace_broker_positions(positions)
        except Exception:  # noqa: BLE001 - a broker/persist failure must not stall the poller
            log.exception("broker_positions_refresh_failed")

        try:
            summary["marked"] = self._mark_open_positions(positions)
        except Exception:  # noqa: BLE001
            log.exception("broker_positions_mark_failed")

        # ``None`` means the read FAILED, which is not the same as "no orders": the reconcile
        # below must keep its entry blocks armed in that case rather than read absence into it.
        report: list[dict] | None = None
        try:
            report = reader.order_report()
            for raw in report if isinstance(report, list) else []:
                fields = normalize_order_row(raw) if isinstance(raw, dict) else None
                if fields is not None:
                    self._repo.record_broker_order(fields)
            summary["orders"] = len(report) if isinstance(report, list) else 0
        except Exception:  # noqa: BLE001
            log.exception("broker_orders_refresh_failed")

        # Reuses the report already fetched above: the chain/order endpoints rate-limit hard, so
        # this must not cost a second call. Deliberately NOT keyed off the summary dict, whose
        # shape other callers assert on.
        try:
            self._settle_unknown_submits(report)
        except Exception:  # noqa: BLE001 - must not stall the poller; blocks stay armed
            log.exception("unknown_submit_reconcile_failed",
                          pending=sorted(self._risk.unknown_submits))

        try:
            trades = reader.trade_report()
            summary["trades"] = self._repo.replace_broker_trades(trades)
        except Exception:  # noqa: BLE001
            log.exception("broker_trades_refresh_failed")

        return summary

    # -- Unconfirmed writes: the only release path ------------------------------------

    def reconcile_unknown_submits(self) -> dict[str, str]:
        """Ask the broker whether each unconfirmed order exists, and release what it settles.

        Returns ``{trading_symbol: outcome}`` for the blocks released. Fetches ``order_report``
        itself; :meth:`refresh_broker_account` instead reuses the report it already fetched, so
        the poller never costs a second call against a hard-rate-limited endpoint.
        """
        if not self._risk.unknown_submits:
            return {}
        try:
            report: list[dict] | None = self._broker.order_report()
        except Exception:  # noqa: BLE001 - a read failure proves nothing; stay blocked
            # Not logged here: _settle_unknown_submits announces the hold for a None report, and
            # logging it twice makes one outage look like two.
            report = None
        return self._settle_unknown_submits(report)

    def _settle_unknown_submits(self, report: list[dict] | None) -> dict[str, str]:
        """Settle unconfirmed writes against ``report``; ``None`` means the read FAILED.

        This is the ONLY path that releases an entry block armed by an ambiguous submit failure
        — not a timer, not the next loop tick. Two independent channels can identify our order,
        because the live ``order_report`` is not known to echo our tag at all:

          1. **tag** — definitive. The row carries the ``tag`` we sent (see
             ``report_normalize.ORDER_TAG_CANDIDATES``). Its fill is applied locally, so the
             position tracker finally sees exposure the order feed never announced.
          2. **time window** — probable. Same instrument, side and quantity, stamped at or after
             the submit BEGAN. An order placed earlier cannot be ours, which is what stops this
             claiming one of the orders placed by hand from the mobile app.

        The tag wins when both speak, and a disagreement is logged rather than averaged.

        It fails closed wherever the report cannot prove the order's fate, each with its own
        actionable event: ``unknown_submit_reconcile_unavailable`` (read failed),
        ``unknown_submit_reconcile_inconclusive`` (neither channel usable),
        ``unknown_submit_live_at_broker`` (found, still working),
        ``unknown_submit_executed_unconfirmed`` (a window-only match that FILLED — real exposure
        this cannot safely book) and ``unknown_submit_row_unreadable``.
        """
        pending = self._risk.unknown_submits
        if not pending:
            return {}
        if not isinstance(report, list):
            # None (the read raised) or any non-list. Never read "the broker holds no orders"
            # into an unreadable answer: that would release a block on a possibly-live order.
            log.error("unknown_submit_reconcile_unavailable", pending=sorted(pending),
                      report_type=type(report).__name__,
                      detail="order_report unreadable; entry blocks stay armed")
            return {}

        rows = [raw for raw in report if isinstance(raw, dict)]
        # tag -> (row, the column it came from). The column is carried per row, not globally:
        # one live order placed through this API names where our tag actually lands.
        rows_by_tag: dict[str, tuple[dict, str]] = {}
        for raw in rows:
            tag, column = order_row_tag(raw)
            if tag:
                rows_by_tag[tag] = (raw, column)

        released: dict[str, str] = {}
        for symbol, record in pending.items():
            outcome = self._settle_one_unknown_submit(record, rows, rows_by_tag)
            if outcome is None:
                continue
            self._risk.resolve_unknown_submit(symbol, outcome=outcome)
            self._fill_in_flight_logged.discard(record.client_tag)
            released[symbol] = outcome
        return released

    def _settle_one_unknown_submit(
        self,
        record: UnknownSubmit,
        rows: list[dict],
        rows_by_tag: dict[str, tuple[dict, str]],
    ) -> str | None:
        """The settled outcome for one record, or None to keep its block armed.

        ONLY two things release a block, and both are proof:

          - a **tag-confirmed** row -- the broker echoed the tag we sent -- whose state says the
            order executed (and whose fill was actually booked) or is terminal with nothing
            executed;
          - **proven absence** -- the submit window was evaluable and holds no order for this leg.

        The window on its own can only ever HOLD. It matches on instrument + side + quantity, so
        a lookalike placed by hand from the mobile app inside the same window would satisfy it,
        and this account carries ~100 such orders a day on the instruments this strategy trades.
        Releasing on one would be releasing on someone else's order.
        """
        symbol = record.trading_symbol
        tagged, tag_column = rows_by_tag.get(record.client_tag, (None, ""))
        scan = self._window_scan(record, rows)
        # A fill the order feed could not attribute, for this very leg, is a THIRD piece of
        # evidence -- and it can only ever hold, never release.
        held = self._unattributed_fills_for(record)

        if tagged is not None:
            return self._settle_tag_matched(record, tagged, tag_column, scan, held)

        if scan.unreadable:
            # A row qualifies on instrument + side + quantity + window but its event cannot be
            # built. It may be ours, so it is evidence AGAINST absence, never for it.
            log.error("unknown_submit_window_row_unreadable", trading_symbol=symbol,
                      client_tag=record.client_tag, unreadable_rows=scan.unreadable,
                      detail="an order for this leg inside the submit window could not be read; "
                             "absence cannot be proven, so entries stay blocked")
            return None

        if scan.matches:
            filled = [ev for ev in scan.matches
                      if ev.state is OrderState.FILLED or ev.filled_quantity > 0]
            working = [ev for ev in scan.matches if not ev.state.is_terminal]
            if filled:
                # Real exposure, identified only by instrument/side/quantity-in-window. A trade
                # is NOT invented from that: releasing without booking would leave
                # open_position_count() at 0 and re-open the very duplicate this closes, and
                # booking a trade we cannot attribute would corrupt the P&L.
                log.error("unknown_submit_executed_unconfirmed", trading_symbol=symbol,
                          client_tag=record.client_tag,
                          broker_order_ids=[ev.broker_order_id for ev in filled],
                          filled=[ev.filled_quantity for ev in filled],
                          submitted_at=record.submitted_at.isoformat(),
                          detail="an untagged order for this leg FILLED inside the submit "
                                 "window. The position is real but cannot be attributed, so no "
                                 "trade is booked and entries stay blocked. Reconcile by hand")
            elif working:
                log.error("unknown_submit_live_at_broker", trading_symbol=symbol,
                          client_tag=record.client_tag, matched_by="window",
                          state=working[0].state.value,
                          broker_order_ids=[ev.broker_order_id for ev in working],
                          submitted_at=record.submitted_at.isoformat(),
                          detail="an untagged order for this leg is working inside the submit "
                                 "window; entries for this instrument stay blocked")
            else:
                # Every in-window match is terminal with nothing filled. That does NOT prove OUR
                # order is absent -- an untagged cancelled lookalike satisfies it just as well,
                # and our own order could be live on a row whose timestamp we cannot read.
                log.error("unknown_submit_window_terminal_unconfirmed", trading_symbol=symbol,
                          client_tag=record.client_tag,
                          states=[ev.state.value for ev in scan.matches],
                          broker_order_ids=[ev.broker_order_id for ev in scan.matches],
                          submitted_at=record.submitted_at.isoformat(),
                          detail="orders for this leg inside the submit window are terminal but "
                                 "none carries our tag, so they are not proof this order is "
                                 "absent; entries stay blocked. Reconcile by hand")
            return None

        if rows and not scan.evaluable:
            # Our tag matched nothing AND the window could not be evaluated (no row carried a
            # readable order time). Neither channel can identify the order, so absence is
            # UNPROVEN. Fail closed.
            log.error("unknown_submit_reconcile_inconclusive", trading_symbol=symbol,
                      client_tag=record.client_tag, report_rows=len(rows),
                      tag_columns=sorted({col for _row, col in rows_by_tag.values()}),
                      detail="no row carries our tag and none carries a readable order time; "
                             "absence cannot be proven, so entries stay blocked")
            return None

        if held:
            # The report shows nothing for this leg, but the FEED delivered a fill for it that no
            # client tag could be resolved for. "It never arrived" and "it filled and we cannot
            # see it" are opposite conclusions; the fill is the harder evidence, so this holds
            # rather than releasing a block that stops a duplicate real-money entry.
            self._hold_for_unattributed_fill(record, held, conclusion="absent")
            return None

        log.warning("unknown_submit_absent_at_broker", trading_symbol=symbol,
                    client_tag=record.client_tag, report_rows=len(rows),
                    tag_columns=sorted({col for _row, col in rows_by_tag.values()}),
                    submitted_at=record.submitted_at.isoformat(),
                    detail="the broker holds no order with this tag and none for this leg inside "
                           "the submit window; it never arrived")
        self._close_unsent_order(record, "broker holds no order for this leg in the window")
        return "absent"

    def _settle_tag_matched(
        self,
        record: UnknownSubmit,
        row: dict,
        tag_column: str,
        scan: _WindowScan,
        held: list[UnattributedOrder] | None = None,
    ) -> str | None:
        """Settle a record against the row that echoed OUR tag. Definitive, when it can be read."""
        symbol = record.trading_symbol
        # Stamp the event with the BROKER's order time when it is readable. This event can be
        # booked as a Trade, and the default is "now", which would record the reconcile time
        # instead of when the order actually worked. order_row_time_utc returns naive UTC, the
        # convention every persisted datetime here follows.
        event = normalize_order_event(row, now=order_row_time_utc(row))
        if event is None:
            log.error("unknown_submit_row_unreadable", trading_symbol=symbol,
                      client_tag=record.client_tag,
                      detail="the tag-matched row carries neither status nor tag; "
                             "entries stay blocked")
            return None
        log.warning("unknown_submit_tag_matched", trading_symbol=symbol,
                    client_tag=record.client_tag, matched_column=tag_column,
                    state=event.state.value, broker_order_id=event.broker_order_id,
                    detail="the broker echoed our tag; this is definitive")
        if scan.matches and not any(
            ev.broker_order_id == event.broker_order_id for ev in scan.matches
        ):
            log.warning("unknown_submit_channels_disagree", trading_symbol=symbol,
                        client_tag=record.client_tag, tag_order_id=event.broker_order_id,
                        window_order_ids=[ev.broker_order_id for ev in scan.matches],
                        detail="the tag match wins; the window rows are not claimed")

        # Re-key the event onto OUR tag before applying it. ``order_row_tag`` found our tag in a
        # column ``normalize_order_event`` does not read (it looks only at tag / usrOrdId /
        # client_tag), so the event's own client_tag is usually "" -- and an event with no tag
        # books nothing, which used to release this block on a leg that was really filled.
        if event.client_tag and event.client_tag != record.client_tag:
            log.warning("unknown_submit_tag_mismatch", trading_symbol=symbol,
                        client_tag=record.client_tag, row_tag=event.client_tag,
                        matched_column=tag_column,
                        detail="the row matched our tag in one column and carries a different "
                               "one in another; ours wins for booking")
        event = event.model_copy(update={"client_tag": record.client_tag})
        booked = self._orders.handle_event(event)

        if event.state is OrderState.FILLED or event.filled_quantity > 0:
            if not booked:
                # The order executed but the fill did not reach the position tracker (e.g. this
                # process never held the pending leg, as after a restart). Releasing now would
                # leave open_position_count() at 0 on a filled leg -- the duplicate this closes.
                log.error("unknown_submit_fill_not_booked", trading_symbol=symbol,
                          client_tag=record.client_tag, state=event.state.value,
                          filled=event.filled_quantity,
                          broker_order_id=event.broker_order_id,
                          detail="the broker confirms this order executed but the fill could not "
                                 "be recorded locally, so no position exists to limit further "
                                 "entries. Entries stay blocked. Reconcile by hand")
                return None
            return "executed"
        if event.state in (OrderState.REJECTED, OrderState.CANCELLED):
            if held:
                # The tag is definitive about the order it names, but it cannot speak for a fill
                # we are holding for the same leg: "nothing executed" releases the block, and a
                # fill in hand contradicts it.
                self._hold_for_unattributed_fill(record, held, conclusion="not_executed")
                return None
            return "not_executed"
        log.error("unknown_submit_live_at_broker", trading_symbol=symbol,
                  client_tag=record.client_tag, matched_by="tag",
                  state=event.state.value, broker_order_id=event.broker_order_id,
                  detail="the order DID reach the broker and is still working; entries for "
                         "this instrument stay blocked")
        return None

    def _window_scan(self, record: UnknownSubmit, rows: list[dict]) -> _WindowScan:
        """What the submit window sees in ``rows`` for ``record``.

        A row qualifies on instrument (token or symbol) + side + quantity AND an order time at
        or after the window opens. ``evaluable`` is False when no row carried a readable time at
        all -- that proves nothing, and is distinct from a readable window that found nothing,
        which is evidence of absence.

        A row that COULD be ours but cannot be read -- unparseable time, or an event that cannot
        be built -- counts into ``unreadable`` and makes the caller hold. Identity is therefore
        tested BEFORE the time is required: dropping an unreadable row first, while some
        unrelated row set ``evaluable``, is what let a live order read as proven absence. Only a
        row that could be ours counts, so junk on another leg can never wedge this one.
        """
        evaluable = False
        matches: list[OrderEvent] = []
        unreadable = 0
        # Broker stamps have ONE-SECOND resolution while submitted_at carries microseconds, so
        # the window opens at the start of that second. Comparing them raw would refuse a row
        # from the very second we submitted -- the likeliest row of all. The grace on top of
        # that is for CLOCK SKEW between the host and Kotak, which truncation does not cover at
        # all; see _SUBMIT_WINDOW_CLOCK_SKEW_GRACE.
        opened_at = (record.submitted_at - _SUBMIT_WINDOW_CLOCK_SKEW_GRACE).replace(microsecond=0)
        for raw in rows:
            identity = order_row_identity(raw)
            at = identity["at"]
            could_be_ours = self._identity_matches(record, identity)
            if at is None:
                if could_be_ours:
                    unreadable += 1
                continue
            evaluable = True
            if at < opened_at:
                continue  # placed before we started: it cannot be ours
            if not could_be_ours:
                continue
            event = normalize_order_event(raw, now=at)
            if event is None:
                unreadable += 1
                continue
            matches.append(event)
        return _WindowScan(evaluable=evaluable, matches=tuple(matches), unreadable=unreadable)

    @staticmethod
    def _identity_matches(record: UnknownSubmit, identity: dict) -> bool:
        """Could this order-report row be ``record``'s order? Instrument + side + quantity.

        Deliberately independent of the row's timestamp, so a row we cannot place in time can
        still be recognised as a possible match and held on.
        """
        if identity["side"] != record.side or identity["quantity"] != record.quantity:
            return False
        token, symbol = identity["instrument_token"], identity["trading_symbol"]
        return (bool(token) and token == record.instrument_token) or (
            bool(symbol) and symbol.upper() == record.trading_symbol.upper()
        )

    def _close_unsent_order(self, record: UnknownSubmit, message: str) -> None:
        """Mark the local PENDING row terminal for an order the broker never received.

        Without this the row stays open forever and every later reconcile re-examines a ghost.
        REJECTED is the closest terminal state the state machine has — the message records that
        it was never actually sent, so the audit trail does not read as a broker rejection.
        """
        try:
            self._orders.handle_event(
                OrderEvent(
                    client_tag=record.client_tag,
                    broker_order_id=None,
                    state=OrderState.REJECTED,
                    timestamp=datetime.now(UTC),
                    message=f"never reached the broker: {message}",
                )
            )
        except Exception:  # noqa: BLE001 - the block release matters more than the local row
            log.exception("unknown_submit_local_close_failed", client_tag=record.client_tag)

    # Tokens per quotes() request. They are joined into the URL PATH as `seg|token` pairs
    # (~18 encoded chars each), so a batch that grows with the day's squared rows would
    # eventually fail on path length. Chunking bounds that.
    _QUOTE_CHUNK = 50

    def _mark_open_positions(self, positions: list[dict]) -> int:
        """Price the account's positions in realtime for live M2M.

        LTP resolution is websocket-first, REST-fallback. The quote websocket
        (``wss://mlhsm.kotaksecurities.com``) was decommissioned by Kotak on 2026-09-15, so in
        practice every price today comes from the batched REST ``quotes()`` calls below; keeping
        the feed preferred means a future SDK-v3 migration restores sub-second pricing with no
        change here. A feed LTP of 0 is NOT a price (an untraded strike ticks 0, and "0" is
        truthy in ``normalize_tick``) — marking an open short at zero would show it as having
        collected full premium — so it is ignored and the REST fallback still runs.

        ALL positions are priced, not only open ones: the Kotak positions screen shows an LTP for
        squared rows too. They are fetched in a SEPARATE request, because a squared row is
        cosmetic and must never be able to fail the batch the open positions depend on.

        Returns the number of tokens priced this cycle."""
        open_pairs: dict[str, str] = {}      # token -> segment, deduped
        squared_pairs: dict[str, str] = {}
        for p in positions:
            try:
                net = int(Decimal(str(p.get("flBuyQty") or 0))) - int(
                    Decimal(str(p.get("flSellQty") or 0))
                )
            except (ValueError, ArithmeticError):
                continue
            token = str(p.get("tok", ""))
            if not token:
                continue
            raw_seg = str(p.get("exSeg", "")).lower()
            try:
                segment = ExchangeSegment(raw_seg)
            except ValueError:
                # The segment is interpolated into the quotes URL path, so an unknown value
                # would fail the whole batch rather than just its own token.
                log.warning("broker_position_bad_segment", token=token, seg=p.get("exSeg"))
                continue
            if net == 0:
                squared_pairs.setdefault(token, raw_seg)
                continue  # squared: priced for display, never subscribed
            open_pairs.setdefault(token, raw_seg)
            if token not in self._broker_marked_tokens and self._coordinator is not None:
                try:
                    self._coordinator.subscribe_option(token, segment)
                    self._broker_marked_tokens.add(token)
                except Exception:  # noqa: BLE001 - a feed hiccup must not stall the refresh
                    log.warning("broker_position_subscribe_failed",
                                token=token, seg=p.get("exSeg"))

        quotes: dict[str, Decimal] = {}
        for token in (*open_pairs, *squared_pairs):
            ltp = self._ltp.get(token)
            if ltp is not None and ltp > 0:
                quotes[token] = ltp

        # Open positions first and alone: their prices are load-bearing.
        for pairs in (open_pairs, squared_pairs):
            missing = [(t, seg) for t, seg in pairs.items() if t not in quotes]
            self._fetch_quotes_into(quotes, missing)

        if quotes:
            self._repo.upsert_live_quotes(quotes)
        return len(quotes)

    def _fetch_quotes_into(self, quotes: dict[str, Decimal], pairs: list[tuple[str, str]]) -> None:
        """Merge REST prices for ``pairs`` into ``quotes``, chunked and individually fail-safe.

        ``setdefault``, not ``update``: a feed price always wins, even if the broker echoes back
        a token that was not requested. A chunk that fails degrades those tokens to mtm_pending
        and never stalls the refresh."""
        for i in range(0, len(pairs), self._QUOTE_CHUNK):
            chunk = pairs[i:i + self._QUOTE_CHUNK]
            if not chunk:
                continue
            try:
                for token, ltp in self._broker.quotes(chunk).items():
                    quotes.setdefault(token, ltp)
            except Exception:  # noqa: BLE001 - a quotes outage degrades to mtm_pending
                log.warning("broker_quotes_failed", tokens=len(chunk))

    @property
    def is_oi_mode(self) -> bool:
        return self._oi_mode

    # -- Tick handling -----------------------------------------------------------------

    def _handle_tick(self, tick: Tick) -> None:
        self._ltp[tick.instrument_token] = tick.ltp
        self._positions.on_price(tick.instrument_token, tick.ltp)

        underlying = self._underlying_token.get(tick.instrument_token)

        if underlying is not None and self._indicator_builders:
            self._build_indicator_candles(underlying, tick)

        if self._oi_mode:
            # Route to the per-underlying chain manager (index -> its ATM window; near-month
            # future -> ATM tracking between chain refreshes; option -> all chains, each
            # ignores tokens outside its window).
            if underlying is not None:
                chain = self._oi_chains.get(underlying)
                if chain is not None:
                    chain.on_index_tick(tick)
            elif tick.instrument_token in self._fut_token:
                self._track_atm_from_future(tick)
            else:
                for chain in self._oi_chains.values():
                    chain.on_option_tick(tick)
                self._evaluate_short_vwap_exit(tick.instrument_token, tick.ltp)
        else:
            # Candle path for the VWAP-breakout strategy.
            if underlying is not None:
                builder = self._candles.get(_underlying_symbol(underlying))
                if builder is not None:
                    closed = builder.add_tick(tick)
                    if closed is not None:
                        self._bus.publish(Topic.CANDLE, closed)
            self._evaluate_exit(tick.instrument_token, tick.ltp)

        # Continuously evaluate the kill-switch on P&L moves.
        self._risk.evaluate_kill_switch()

    def _track_atm_from_future(self, tick: Tick) -> None:
        """Keep ATM moving between chain refreshes, off the near-month future's ticks.

        The index cash feed is dead and the chain endpoint rate-limits hard (a second call inside
        ~10s is rejected), so between refreshes the future is the only continuously live level:
        NIFTY ticked 28x/25s and SENSEX 45x/25s with no zeros. Implied spot is
        ``fut_ltp - basis``, with the basis measured on the last refresh from a SINGLE response.

        Three refusals, none of them silent:
          - no basis yet (or it was rejected as implausible): a bare future price is not a spot.
            Announced once per token per basis outage, not once per tick,
          - the ticking contract is not PROVABLY the one the basis was measured on. This fails
            CLOSED: an unknown symbol on either side refuses, it does not tolerate. After a
            rollover the chain's future and the subscribed one differ, and crossing them would
            drag ATM by a whole month of carry. Reported once per token,
          - the message carried no usable price: SENSEX's FIRST live message had no
            ``last_traded_price`` at all, so a tick's price is treated as optional here and the
            arithmetic is never applied to a non-number. ``on_spot`` logs the rejection.

        Spot-only ATM is a correct fallback for all three, which is why closing costs nothing.
        """
        u = self._fut_token.get(tick.instrument_token)
        chain = self._oi_chains.get(u) if u is not None else None
        state = self._chain_spot.get(u) if u is not None else None
        if chain is None:
            return
        if state is not None and state.basis is not None:
            age = time.monotonic() - state.at
            if age > chain.rest_max_age:
                # The basis is only as good as the spot it was measured beside. The
                # one-strike-step plausibility guard bounds it at MEASUREMENT time, not at USE
                # time, so through a chain outage an arbitrarily old basis kept being applied --
                # and SENSEX's measured basis of 75 against a step of 100 is the loosest
                # tolerance on the branch. Spot-only ATM is the correct fallback, as it is for
                # every other refusal here.
                if tick.instrument_token not in self._fut_stale_basis_logged:
                    self._fut_stale_basis_logged.add(tick.instrument_token)
                    log.warning(
                        "future_atm_basis_stale", underlying=u.value if u else None,
                        token=tick.instrument_token, basis_age_s=round(age, 1),
                        max_age_s=chain.rest_max_age,
                        detail="the basis is older than the chain's freshness window, so the "
                               "future's price is no longer a usable stand-in for spot; ATM "
                               "stays on the chain's last spot until the next refresh",
                    )
                return
        if state is None or state.basis is None:
            if tick.instrument_token not in self._fut_no_basis_logged:
                self._fut_no_basis_logged.add(tick.instrument_token)
                log.info("future_atm_tracking_unavailable", underlying=u.value if u else None,
                         token=tick.instrument_token,
                         detail="no basis measured yet; the future's price alone is not a spot, "
                                "ATM waits for the next chain refresh")
            return
        symbol = self._fut_symbol.get(tick.instrument_token)
        if not symbol or symbol != state.future_symbol:
            if tick.instrument_token not in self._fut_mismatch_logged:
                self._fut_mismatch_logged.add(tick.instrument_token)
                log.warning("future_contract_mismatch", underlying=u.value if u else None,
                            subscribed=symbol, basis_measured_on=state.future_symbol,
                            detail="future ticks ignored for ATM until the basis is re-measured "
                                   "on this contract")
            return
        ltp = tick.ltp
        implied = ltp - state.basis if isinstance(ltp, Decimal) and ltp.is_finite() else None
        chain.on_spot(implied, source="future")

    def _evaluate_short_vwap_exit(self, token: str, ltp: Decimal) -> None:
        inst = self._short_tokens.get(token)
        if inst is None:
            return
        chain = self._oi_chains.get(inst.underlying)
        vwap = chain.vwap_for(token) if chain is not None else None
        reason = self._exits.evaluate_short_vwap(inst.trading_symbol, ltp, vwap)
        if reason is not None:
            self._flatten_short(inst, ltp, reason.value)

    def _handle_candle(self, candle) -> None:
        signals = self._strategy.on_candle(candle)
        for signal in signals:
            self._handle_signal(signal)

    def _build_indicator_candles(self, underlying, tick) -> None:
        """Feed an index tick into the per-timeframe indicator builders and persist any closed
        candle. Display-only and fully isolated: a failure here must never disturb trading."""
        for (u, tf), builder in self._indicator_builders.items():
            if u is not underlying:
                continue
            try:
                closed = builder.add_tick(tick)
                if closed is not None:
                    self._repo.upsert_nifty_candle(u.value, tf, closed)
            except Exception:  # noqa: BLE001 - indicator persistence must not stall the pipeline
                log.exception("indicator_candle_persist_failed", underlying=u.value, tf=tf)

    def backfill_candles(self, underlying: Underlying, timeframe_minutes: int, lookback: int) -> int:
        """Seed the indicator candle store from ``NeoAPI.historical_data`` so the indicators are not
        cold after a restart. ``lookback`` is in calendar days. Returns the closed candles offered
        to the store (already-stored ones are no-ops via ``upsert_nifty_candle``'s idempotency).

        Never raises and never blocks startup on failure: any problem (no client, no index token,
        unsupported interval, broker/network error, unreadable response) logs and returns 0 -- the
        existing cold-start behaviour. A READ only; no order is touched. Candle times are stored
        naive UTC by the repository; nothing tz-aware is persisted from here."""
        interval = _HISTORY_INTERVALS.get(timeframe_minutes)
        neosymbol = _INDEX_NEOSYMBOL.get(underlying)
        if self._neo_client is None or interval is None or neosymbol is None:
            return 0
        try:
            from algo_trading.broker.kotak_client import KotakClient

            client = self._broker if isinstance(self._broker, KotakClient) else KotakClient(
                self._settings, neo_client=self._neo_client
            )
            now = datetime.now(_IST)
            candles = client.historical_candles(
                _underlying_symbol(underlying), neosymbol, interval, timeframe_minutes,
                from_date=(now - timedelta(days=lookback)).date().isoformat(),
                to_date=now.date().isoformat(), closed_before=now,
            )
            for candle in candles:
                self._repo.upsert_nifty_candle(underlying.value, timeframe_minutes, candle)
        except Exception as exc:  # noqa: BLE001 - history is an optimisation; degrade to a cold start
            if "invalid neosymbol" in str(exc).lower():
                if not self.index_backfill_unavailable:  # announce once, not per timeframe/start
                    log.error(
                        "index_backfill_unavailable",
                        detail="broker rejected the index symbol for historical_data; "
                        "indicators will start cold",
                        neosymbol=neosymbol,
                    )
                self.index_backfill_unavailable = True
                return 0
            log.exception("candle_backfill_failed", underlying=underlying.value, tf=timeframe_minutes)
            return 0
        log.info("candle_backfill", underlying=underlying.value, tf=timeframe_minutes, candles=len(candles))
        return len(candles)

    def backfill_indicator_candles(self) -> int:
        """Backfill every configured indicator timeframe (see :meth:`backfill_candles`)."""
        return sum(
            self.backfill_candles(u, tf, _BACKFILL_LOOKBACK_DAYS) for (u, tf) in self._indicator_builders
        )

    def refresh_chain_snapshots(self) -> None:
        """Pull a complete chain from ``NeoAPI.option_chain`` for each CAPTURED underlying.

        Two things come out of the one response, which is the point: the OI aggregate the
        strategy decides on (so it cannot be biased by a strike whose websocket subscription
        never ticked) and the index SPOT that resolves ATM. Spot and OI are therefore consistent
        by construction, and both are refreshed together.

        The spot is fed FIRST: ``apply_chain_snapshot`` needs an ATM before it can check its band
        coverage, so a cold start becomes productive on its very first refresh instead of waiting
        for an index tick that never arrives.

        Rotation covers every underlying whose chain is CAPTURED, not only the traded ones: a
        captured-but-not-traded underlying needs the same spot or it never resolves ATM, never
        subscribes a strike and captures nothing at all (the defect this method now fixes).

        The per-strike feed stays running for the captured dataset and is the fallback: any
        failure here logs and leaves the feed-derived chain in charge. A READ only; never raises,
        never touches an order."""
        if self._neo_client is None:
            return
        try:
            from algo_trading.broker.kotak_client import KotakClient

            client = self._broker if isinstance(self._broker, KotakClient) else KotakClient(
                self._settings, neo_client=self._neo_client
            )
        except Exception:  # noqa: BLE001
            log.exception("option_chain_client_unavailable")
            return
        # ROTATION: one underlying per cycle. The endpoint rate-limits hard (a second call inside
        # ~10s is rejected), so two back-to-back calls would starve the second underlying on
        # every cycle. N here is the number of CAPTURED underlyings (the rotation set below is
        # _oi_chains, not _oi_strategies): each refreshes every N cycles, and the manager's
        # freshness window is 3 cycles, so this holds for N <= 2 (N=3 would sit exactly at the
        # limit). Capturing a third underlying needs that window widened first.
        order = list(self._oi_chains)
        if not order:
            return
        u = order[self._chain_rotation % len(order)]
        self._chain_rotation += 1
        chain = self._oi_chains.get(u)
        if chain is None:
            return
        try:
            # +2 strikes of margin each side: count is strikes either side of ATM (count=10 -> 21 rows), and
            # ATM keeps moving between refreshes; the manager re-asserts band coverage on every read.
            snap = client.option_chain_snapshot(u, count=self._settings.strike_window + 2)
            self._record_chain_spot(u, snap)  # spot first: the band guard below needs an ATM
            ok = chain.apply_chain_snapshot(snap.rows)
            # The manager names the specific cause. One opaque "snapshot rejected" covered
            # empty / expiry-mismatch / unknown-expiry / unreadable-OI / half-covered-band / no
            # ATM alike, and on day one those have to be separable within the first minute.
            reason = f"snapshot rejected: {chain.last_rejection or 'unknown'}"
        except Exception as exc:  # noqa: BLE001 - degrade to the feed-derived chain
            ok, reason = False, f"call failed: {str(exc)[:200]}"
        if ok:
            self.chain_refresh_failures[u] = 0
            return
        # Observable, not noisy: a counter always, a WARNING on the first miss and every 10th
        # consecutive one, so a permanently-starved underlying cannot look like normal operation.
        n = self.chain_refresh_failures[u] = self.chain_refresh_failures.get(u, 0) + 1
        self.chain_refresh_failures_total[u] = self.chain_refresh_failures_total.get(u, 0) + 1
        if n == 1 or n % 10 == 0:
            log.warning("option_chain_refresh_failing_using_feed", underlying=u.value,
                        consecutive_failures=n, reason=reason)

    def _record_chain_spot(self, u: Underlying, snap: Any) -> None:
        """Feed a refresh's spot to the chain manager's ATM and remember it for the ticker.

        The manager owns the guard: an absent, zero, non-numeric, NaN or Inf spot is refused
        there (logged as ``chain_spot_rejected``) and ATM is left exactly as it was. When that
        happens the remembered level is DROPPED rather than kept: re-publishing a frozen price
        with a fresh ``updated_at`` would fabricate liveness, which is the failure mode this
        whole branch exists to remove. The dashboard's staleness rendering then does its job.
        """
        accepted = self._oi_chains[u].on_spot(snap.spot_ltp)
        spot = snap.spot_ltp
        if not accepted or spot is None:
            self._chain_spot.pop(u, None)
            return
        basis, future_symbol = self._chain_basis_for(u, snap)
        if basis is not None:
            # A fresh basis re-opens both announcements for the next outage.
            self._fut_no_basis_logged.clear()
            self._fut_stale_basis_logged.clear()
        self._chain_spot[u] = _ChainSpot(
            ltp=spot, prev_close=snap.spot_prev_close, basis=basis, future_symbol=future_symbol,
            at=time.monotonic(), at_wall=datetime.utcnow(),
        )

    def _chain_basis_for(self, u: Underlying, snap: Any) -> tuple[Decimal | None, str | None]:
        """``(basis, future symbol)`` for an underlying, or ``(None, None)``.

        The basis (future - spot) lets the continuously-ticking future stand in for the spot
        between refreshes. Measured live: NIFTY +18.45, SENSEX +55.63 -- both inside half a
        strike step. A gap wider than ONE strike step is not a basis, it is a bad price (a stale
        contract, a different expiry, a misparsed field), and it is refused: ATM then tracks the
        chain's spot alone until the next refresh, which is correct, just coarser. The future's
        price can never drag ATM.
        """
        if snap.future_ltp is None or snap.spot_ltp is None:
            return None, None  # already logged by the client (chain_future_unreadable)
        if not snap.future_symbol:
            # FAIL CLOSED. The broker sends the symbol absent, empty or whitespace often enough
            # that this is reachable, and a basis with no contract attached cannot be matched to
            # the ticks it is applied to: after a rollover that would drag ATM by a whole month
            # of carry. Spot-only ATM is a correct fallback, so refusing costs nothing.
            log.warning("chain_basis_no_contract", underlying=u.value,
                        spot=str(snap.spot_ltp), future=str(snap.future_ltp),
                        detail="future quoted with no trading symbol; ATM tracks the chain spot only")
            return None, None
        basis = snap.future_ltp - snap.spot_ltp
        step = self._settings.strike_step_for(u)
        if not basis.is_finite() or abs(basis) > step:
            log.warning("chain_basis_implausible", underlying=u.value, basis=str(basis),
                        strike_step=str(step), spot=str(snap.spot_ltp),
                        future=str(snap.future_ltp), future_symbol=snap.future_symbol,
                        detail="future price not trusted; ATM tracks the chain spot only")
            return None, None
        log.info("chain_basis", underlying=u.value, basis=str(basis), spot=str(snap.spot_ltp),
                 future=str(snap.future_ltp), future_symbol=snap.future_symbol)
        return basis, snap.future_symbol

    def chain_basis(self) -> dict[str, Decimal]:
        """Per underlying, the basis currently trusted to translate future ticks into a spot.
        An underlying is absent while its basis is unknown or was refused as implausible."""
        return {u.value: s.basis for u, s in self._chain_spot.items() if s.basis is not None}

    def chain_health(self) -> dict[str, dict[str, Any]]:
        """Per traded underlying: where the strategy's OI currently comes from, whether that
        source covers the whole OI band right now, how often the REST chain has failed to
        refresh or drifted off the live band, how many entries the band being short has
        refused, and the chain spot with its age.

        ``band_covered`` is the degraded mode's own health: on the feed fallback the OI sums
        look identical whether the band is whole or half-missing, so "is the number the
        decision is made from complete?" has to be answerable from here, not only from the logs.
        ``coverage_blocks`` / ``coverage_blocks_total`` are the consecutive-and-cumulative pair
        the neighbouring ``refresh_failures`` uses: the streak answers "is it short right now,
        and for how long", the total answers "what has it cost today". A block nobody can see is
        the failure mode this branch exists to remove.

        The spot is reported because it is now the ONLY ATM input in the system: "is the one
        input everything depends on still arriving?" has to be answerable from here. ``spot`` is
        None whenever no usable level is held -- including after a refresh brought an unusable
        one, since the stale level is dropped rather than republished.
        """
        now = time.monotonic()
        out: dict[str, dict[str, Any]] = {}
        for u, chain in self._oi_chains.items():
            if u not in self._oi_strategies:
                continue
            spot = self._chain_spot.get(u)
            out[u.value] = {
                "oi_source": chain.oi_source,
                "refresh_failures": self.chain_refresh_failures.get(u, 0),
                "refresh_failures_total": self.chain_refresh_failures_total.get(u, 0),
                "band_drift_fallbacks": chain.band_drift_fallbacks,
                "band_covered": chain.band_coverage().complete,
                "coverage_blocks": chain.coverage_short_streak,
                "coverage_blocks_total": chain.feed_coverage_blocks,
                "spot": str(spot.ltp) if spot is not None else None,
                "spot_age_s": round(now - spot.at, 1) if spot is not None else None,
            }
        return out

    def write_chain_health(self) -> None:
        """Publish :meth:`chain_health` for the dashboard. Never raises.

        The loop and the API are separate processes over the same database, so these counters
        have to be WRITTEN to be readable: every one of them was log-only, and the single panel
        the operator did have could report an hour-old spot as live. Wrapped because health
        reporting is observability -- it must never be able to halt trading.
        """
        try:
            self._repo.upsert_chain_health(self.chain_health())
        except Exception:  # noqa: BLE001 - observability must not stop the loop
            log.exception(
                "chain_health_publish_failed",
                detail="the dashboard's chain-health panel will show the previous reading, or "
                       "nothing; the logs still carry these counters",
            )

    def evaluate_oi(self, now: Any = None) -> None:
        """Run each underlying's OI strategy once (called on a timer). No-op outside OI mode /
        when halted. Each strategy self-gates to its own weekdays (NIFTY Fri/Mon/Tue, SENSEX
        Wed/Thu), so only the day's underlying produces signals."""
        if not self._oi_mode or self._risk.is_halted():
            return
        from datetime import datetime

        when = now or datetime.now(UTC)
        self.refresh_chain_snapshots()
        for strat in self._oi_strategies.values():
            for signal in strat.evaluate(when):
                self._handle_short_signal(signal)

    def _handle_short_signal(self, signal: Signal) -> None:
        decision = self._risk.check_entry(signal)
        if not decision.allowed:
            self._log_entry_refusal(decision)
            return
        try:
            request = self._translator.translate(signal)
            ltp = self._ltp.get(request.instrument.instrument_token)
            if ltp is not None:
                request = self._translator.translate(signal, option_ltp=ltp)
        except Exception:  # noqa: BLE001
            log.exception("short_signal_translation_failed")
            return
        if not self._entry_instrument_allowed(request):
            return
        if not self._short_margin_ok(request):
            log.info("entry_blocked", reason="insufficient margin")
            return
        try:
            self._orders.submit(request)  # sell-to-open
        except Exception as exc:  # noqa: BLE001 - a submit failure must not kill the trading loop
            # OrderRejected never reaches here (OrderManager converts it to a REJECTED event), so
            # anything that does is an UNKNOWN outcome: the entry block was already armed by the
            # on_unknown_outcome hook before this raised.
            log.exception("short_order_submit_failed",
                          symbol=request.instrument.trading_symbol, quantity=request.quantity,
                          outcome="rejected" if isinstance(exc, OrderRejected) else "unknown")
            return  # do not count a failed submit as an entry
        self._risk.register_entry()

    def _short_margin_ok(self, request) -> bool:
        """Margin pre-check for a short. Paper/unknown -> pass; live parsing is confirmed against
        the API in task 7.4 (margin response shape). Never blocks on a fetch error."""
        if not self._settings.is_live:
            return True
        try:
            required = self._broker.margin_required(request) if hasattr(self._broker, "margin_required") else Decimal(0)
            limits = self._broker.limits()
            available = Decimal(str(limits.get("Net", limits.get("net", 0)))) if isinstance(limits, dict) else Decimal(0)
            if required in (None, 0) or available == 0:
                return True  # can't determine -> don't block (flagged for live confirmation)
            return self._risk.margin_ok(Decimal(str(required)), available)
        except Exception:  # noqa: BLE001
            log.warning("margin_check_failed_passing")
            return True

    def _handle_signal(self, signal: Signal) -> None:
        decision = self._risk.check_entry(signal)
        if not decision.allowed:
            self._log_entry_refusal(decision, underlying=signal.underlying.value)
            return
        try:
            # resolve first to learn the option token, then look up its LTP for a marketable limit
            request = self._translator.translate(signal, option_ltp=None)
            ltp = self._ltp.get(request.instrument.instrument_token)
            if ltp is not None:
                request = self._translator.translate(signal, option_ltp=ltp)
        except Exception:  # noqa: BLE001 - resolution failure must not crash the loop
            log.exception("signal_translation_failed")
            return
        if not self._entry_instrument_allowed(request):
            return
        try:
            self._orders.submit(request)
        except Exception as exc:  # noqa: BLE001 - a submit failure must not kill the trading loop
            # Previously this call had no try/except at all: the hazard leaked through the loop's
            # broad except, which swallowed it without arming anything.
            log.exception("signal_order_submit_failed",
                          symbol=request.instrument.trading_symbol, quantity=request.quantity,
                          outcome="rejected" if isinstance(exc, OrderRejected) else "unknown")
            return  # do not count a failed submit as an entry
        self._risk.register_entry()

    def _log_entry_refusal(self, decision: RiskDecision, **fields: Any) -> None:
        """Report a refused entry. A refusal caused by an unconfirmed write gets its OWN event
        name: it means an order may already be live at the broker, which a generic
        ``entry_blocked`` at info level does not say to anyone reading the logs."""
        if decision.code == UNCONFIRMED_SUBMIT:
            log.warning("entry_blocked_pending_reconcile", reason=decision.reason,
                        pending=sorted(self._risk.unknown_submits), **fields)
            return
        log.info("entry_blocked", reason=decision.reason, **fields)

    def _entry_instrument_allowed(self, request: OrderRequest) -> bool:
        """Last gate before an ENTRY is sent: is this exact instrument blocked by an unconfirmed
        write? ``RiskManager.check_entry`` runs before translation and cannot know the leg.

        Only entry paths call this. Exits, square-off and the kill-switch never do, so an
        unconfirmed entry can never trap a live position.
        """
        decision = self._risk.check_instrument_entry(request.instrument.trading_symbol)
        if decision.allowed:
            return True
        log.warning("entry_blocked_pending_reconcile",
                    symbol=request.instrument.trading_symbol,
                    txn_type=request.side.value, quantity=request.quantity,
                    reason=decision.reason,
                    detail="refusing a duplicate order for a leg whose earlier submit may "
                           "already be live at the broker")
        return False

    def _on_unknown_submit_outcome(
        self, request: OrderRequest, exc: BaseException, submitted_at: datetime
    ) -> None:
        """A submit whose outcome the broker never confirmed (the OrderManager hook).

        Arms an entry block scoped to that instrument. EXITS are deliberately not blocked: an
        ambiguous exit failure is reported loudly, but refusing to retry an exit would trap a
        live position behind a data problem — strictly worse than the duplicate this closes.
        """
        symbol = request.instrument.trading_symbol
        if request.is_exit:
            log.error("exit_order_outcome_unknown",
                      symbol=symbol, client_tag=request.client_tag,
                      txn_type=request.side.value, quantity=request.quantity, error=str(exc),
                      detail="an EXIT may or may not have reached the broker. No entry block is "
                             "armed — exits must never be gated. Verify the position by hand")
            return
        self._risk.register_unknown_submit(
            trading_symbol=symbol,
            instrument_token=request.instrument.instrument_token,
            client_tag=request.client_tag,
            side=request.side.value,
            quantity=request.quantity,
            error=str(exc),
            submitted_at=submitted_at,
        )

    def _load_traded_instruments(self) -> None:
        """Seed the day's traded instruments from the order rows. Fail-safe.

        One indexed read on the trading thread per session. ``run_algo.main`` calls
        ``start_session()`` on any boot inside the trading window, before ``attach_live_feeds()``,
        so a mid-session restart repopulates this before the feed can deliver anything.
        """
        # CLEARED first, not merely added to. start_session() is re-armed by run_algo's
        # _on_market_open every trading morning in a process the code itself says "runs for
        # weeks", so without this "traded today" silently became "ever in this deployment": from
        # day 2 onward every instrument the algo had ever traded made the user's own hand-placed
        # fills on it incidents. That is exactly the basis the noise trade was accepted on --
        # "bounded to the handful of instruments we actually traded today" -- and it also made
        # traded_instruments_loaded misreport the day's count. The day's real rows are re-read
        # immediately below, so nothing today is lost.
        self._traded_today_symbols.clear()
        self._traded_today_tokens.clear()
        try:
            rows = self._repo.orders_for_day()
        except Exception:  # noqa: BLE001 - a read failure must not stop the session starting
            log.exception(
                "traded_instruments_load_failed",
                detail="an unattributable fill for a leg we traded earlier today may be reported "
                       "as untracked rather than as an incident until the next session start",
            )
            return
        for row in rows:
            if row.trading_symbol:
                self._traded_today_symbols.add(row.trading_symbol.upper())
            if row.instrument_token:
                self._traded_today_tokens.add(str(row.instrument_token))
        log.info("traded_instruments_loaded", instruments=len(self._traded_today_symbols))

    def _fill_could_be_ours(self, report: UnattributedOrder) -> bool:
        """Could this unattributable fill plausibly belong to us? (the feed's relevance gate)

        True when we have a leg working on that instrument, an unconfirmed submit for it, or an
        open position in it. This account is also traded by hand — ~100 orders a day on these
        very instruments — and those fills arrive on the same socket; treating each as an
        incident would bury the one line that means "a live position has no stop".
        """
        symbol = report.trading_symbol.strip()
        token = report.instrument_token.strip()
        if symbol and symbol.upper() in {s.upper() for s in self._risk.unknown_submits}:
            return True
        if symbol and self._positions.position_for(symbol) is not None:
            return True
        if self._orders.has_pending_for(trading_symbol=symbol, instrument_token=token):
            return True
        # After a restart none of the above exists: no pending leg, no position, no register
        # entry. The only fill that can be both OURS and unattributable belongs to an order whose
        # id we never learned (an ambiguous submit) -- everything we did get an id for still
        # resolves through the persisted map -- and in that shape the entry block is gone and
        # exits were never armed, so this ERROR is the entire remaining signal. The day's own
        # order rows say whether the instrument is one of ours; they are read ONCE per session on
        # the trading thread, never per frame on the feed thread, and cover only the handful of
        # instruments we actually traded today.
        return bool(
            (symbol and symbol.upper() in self._traded_today_symbols)
            or (token and token in self._traded_today_tokens)
        )

    def _record_unattributed_fill(self, report: UnattributedOrder) -> None:
        """Keep the fill as evidence against a later "absent" conclusion for the same leg.

        At the cap this evicts the OLDEST entry, never the arrival. Dropping the newest made a
        saturated bucket FAIL-OPEN: the genuine fill was silently discarded, nothing held the
        leg, and the entry block lifted while a real, unbooked, unmanaged fill existed -- the
        duplicate-real-money-entry that round 1 closed, reopened one layer down. It is the same
        bug class, and the same fix, as the handler's own ``_hold``: evict the oldest frame.

        The bucket counts FRAMES, not orders -- one hand-placed order delivered as 25/50/75
        arrives as three -- so entries are also deduped by broker order id. This account
        hand-trades the strikes the algo picks, ~100 orders a day, and that is what made
        saturation reachable rather than theoretical.
        """
        key = report.trading_symbol.strip().upper()
        if not key:
            return
        bucket = self._unattributed_fills.setdefault(key, [])
        order_id = report.broker_order_id.strip()
        if order_id:
            for i, held in enumerate(bucket):
                if held.broker_order_id.strip() == order_id:
                    bucket[i] = report  # same order, later frame: keep its current state
                    return
        bucket.append(report)
        if len(bucket) <= _MAX_UNATTRIBUTED_PER_SYMBOL:
            return
        dropped = bucket.pop(0)
        n = self._unattributed_evictions[key] = self._unattributed_evictions.get(key, 0) + 1
        if n == 1 or n % 10 == 0:
            log.warning(
                "unattributed_fill_evidence_evicted",
                trading_symbol=key,
                broker_order_id=dropped.broker_order_id,
                filled=dropped.filled_quantity,
                evicted_total=n,
                cap=_MAX_UNATTRIBUTED_PER_SYMBOL,
                detail="the per-instrument evidence cap is saturated, so the OLDEST unattributed "
                       "fill was discarded to keep the newest. Entry blocks are unaffected, but "
                       "this many unattributable fills on one instrument is itself abnormal: "
                       "reconcile this instrument against the broker by hand",
            )

    def _unattributed_fills_for(self, record: UnknownSubmit) -> list[UnattributedOrder]:
        """Unattributable fills that match this unconfirmed leg (instrument + side + quantity).

        The same identity test the submit window uses, and deliberately NOT a second matcher:
        this never books or releases anything, it only refuses to call a leg absent while a fill
        for it is in hand.
        """
        # The same convention _window_scan uses, for the same reasons, and deliberately the SAME
        # constant: if only one of the two sites carried the clock-skew grace they would disagree
        # about the same instant, and the one that releases would win.
        opened_at = (record.submitted_at - _SUBMIT_WINDOW_CLOCK_SKEW_GRACE).replace(microsecond=0)
        matches: list[UnattributedOrder] = []
        for report in self._unattributed_fills.get(record.trading_symbol.upper(), []):
            # A fill that PREDATES the submit cannot be evidence about it -- exactly as a broker
            # row stamped before it cannot be ours. Without this a hand-placed fill from hours
            # earlier strands the record for the session, and since check_entry reserves a
            # position slot per unconfirmed submit (max_positions is 1), one stranded record
            # stops every entry on every instrument, not just this leg.
            if _naive_utc(report.at) < opened_at:
                continue
            if report.side is not None and report.side.value != record.side:
                continue
            if report.quantity and report.quantity != record.quantity:
                continue
            token = report.instrument_token
            if token and record.instrument_token and token != record.instrument_token:
                continue
            matches.append(report)
        return matches

    def _hold_for_unattributed_fill(
        self, record: UnknownSubmit, held: list[UnattributedOrder], *, conclusion: str
    ) -> None:
        """Announce the refused conclusion ONCE per record. Latched, not repeated per pass."""
        if record.client_tag in self._fill_in_flight_logged:
            return
        self._fill_in_flight_logged.add(record.client_tag)
        log.error(
            "unknown_submit_fill_unattributed_in_flight",
            trading_symbol=record.trading_symbol,
            client_tag=record.client_tag,
            refused_conclusion=conclusion,
            broker_order_ids=[r.broker_order_id for r in held],
            filled=[r.filled_quantity for r in held],
            detail="a fill for this leg could not be attributed to any order of ours, so it is "
                   "evidence AGAINST this conclusion, not beside it. The block stays armed and "
                   "no local row is closed, and this is reported ONCE: it cannot resolve on its "
                   "own. Reconcile by hand",
        )

    def _on_unattributed_order_fill(self, report: UnattributedOrder) -> None:
        """A FILL arrived on the order feed that no client tag could be resolved for.

        The feed has already reported it at error level; this decides whether it can be settled.
        It deliberately does NOT match the fill to a pending order itself: on an ambiguous submit
        we never received an order id, so the feed necessarily delivers one that is in no map,
        and Task 9 already owns the time-windowed match (instrument + side + quantity at or after
        the submit began, tag-confirmed where possible). A second matcher here would race it.

        So the feed is used as a TRIGGER, not as a rule: when an ambiguity window is open it
        settles that register NOW against ``order_report`` instead of waiting out the 5s poller,
        which is the faster, more precise signal the brief asks for. With no window open there is
        nothing to settle — the fill belongs to an order this process never submitted (this
        account is also traded by hand), and the feed's own error line is the whole report.

        ``order_report`` is hard rate-limited, so the settle is spaced by
        ``feed_recover_cooldown_seconds``; the poller still settles it either way.
        """
        self._record_unattributed_fill(report)
        pending = self._risk.unknown_submits
        if not pending:
            log.warning(
                "unattributed_fill_no_open_ambiguity",
                broker_order_id=report.broker_order_id,
                trading_symbol=report.trading_symbol,
                filled=report.filled_quantity,
                detail="no unconfirmed submit is open, so this fill is not one of ours to "
                       "settle; it was NOT booked",
            )
            return
        now = time.monotonic()
        last = self._last_unattributed_settle
        # An incident throttle, NOT the quote feed's recovery cadence: retuning one must never
        # silently retune the other.
        cooldown = _UNATTRIBUTED_SETTLE_THROTTLE_SECONDS
        if last is not None and (now - last) < cooldown:
            log.warning(
                "unattributed_fill_settle_deferred",
                broker_order_id=report.broker_order_id,
                trading_symbol=report.trading_symbol,
                pending=sorted(pending),
                detail="an unknown-submit reconcile ran moments ago; order_report is rate "
                       "limited, so the poller settles this one. Entry blocks stay armed",
            )
            return
        self._last_unattributed_settle = now
        log.warning(
            "unattributed_fill_triggering_reconcile",
            broker_order_id=report.broker_order_id,
            trading_symbol=report.trading_symbol,
            filled=report.filled_quantity,
            pending=sorted(pending),
            detail="an unattributable FILL arrived while a submit is unconfirmed; settling that "
                   "register against order_report now rather than waiting for the poller",
        )
        try:
            released = self.reconcile_unknown_submits()
        except Exception:  # noqa: BLE001 - the feed thread must survive; blocks stay armed
            log.exception("unattributed_fill_reconcile_failed", pending=sorted(pending))
            return
        log.warning("unattributed_fill_reconcile_result", released=released,
                    still_blocked=sorted(self._risk.unknown_submits))

    # -- Fills & exits -----------------------------------------------------------------

    def _on_fill(self, trade: Trade) -> None:
        self._positions.on_fill(trade)
        symbol = trade.instrument.trading_symbol
        # Keep the relevance cache current: once this position closes, neither the tracker nor
        # _pending knows we ever traded this instrument, and a later unattributable fill on it is
        # still an incident.
        self._traded_today_symbols.add(symbol.upper())
        self._traded_today_tokens.add(str(trade.instrument.instrument_token))

        if self._oi_mode:
            pos = self._positions.position_for(symbol)
            if pos is not None and pos.side is Side.SELL:
                # short is open -> arm the VWAP-cross exit and track its token
                self._exits.register_short_vwap(trade.instrument, pos.quantity, pos.average_price)
                self._short_tokens[trade.instrument.instrument_token] = trade.instrument
                if self._coordinator is not None:
                    self._coordinator.subscribe_option(
                        trade.instrument.instrument_token, trade.instrument.exchange_segment
                    )
            else:
                # position flat (bought back) -> stop tracking
                self._exits.unregister(symbol)
                self._short_tokens.pop(trade.instrument.instrument_token, None)
            return

        if trade.side is Side.BUY:
            # entry fill -> arm exits and remember the option token->symbol mapping
            self._exits.register(trade.instrument, trade.quantity, trade.price)
            self._exit_symbol_token[trade.instrument.instrument_token] = symbol
            # subscribe to the option's live quotes so exits get its LTP (live mode)
            if self._coordinator is not None:
                self._coordinator.subscribe_option(
                    trade.instrument.instrument_token, trade.instrument.exchange_segment
                )
        else:
            # exit fill -> stop tracking exits for this symbol
            self._exits.unregister(symbol)
            self._exit_symbol_token.pop(trade.instrument.instrument_token, None)

    def _evaluate_exit(self, token: str, ltp: Decimal) -> None:
        symbol = self._exit_symbol_token.get(token)
        if symbol is None:
            return
        reason = self._exits.evaluate(symbol, ltp)
        if reason is None:
            return
        self._flatten_symbol(symbol, ltp, reason.value)

    def _flatten_symbol(self, symbol: str, ltp: Decimal, reason: str) -> None:
        state = self._exits.state_for(symbol)
        if state is None:
            return
        log.info("exit_triggered", symbol=symbol, reason=reason, ltp=str(ltp))
        exit_req = self._translator.build_exit(state.instrument, state.quantity, ltp)
        self._exits.unregister(symbol)  # prevent duplicate exits while the order works
        self._orders.submit(exit_req)

    def _flatten_short(self, inst, ltp: Decimal, reason: str) -> None:
        state = self._exits.short_state_for(inst.trading_symbol)
        if state is None:
            return
        log.info("short_exit_triggered", symbol=inst.trading_symbol, reason=reason, ltp=str(ltp))
        exit_req = self._translator.build_exit(inst, state.quantity, ltp, position_side=Side.SELL)
        self._exits.unregister(inst.trading_symbol)  # prevent duplicate exits
        self._short_tokens.pop(inst.instrument_token, None)
        self._orders.submit(exit_req)  # buy-to-close

    # -- Square-off & control ----------------------------------------------------------

    def square_off_all(self, reason: str = "square_off") -> None:
        """Flatten every open position. Independent of strategy/feed health.

        Sources positions from the broker (the source of truth) rather than only the in-memory
        tracker, so a flatten works even when the tracker is empty — e.g. after a process restart
        (the tracker is never rehydrated) or for positions opened in a previous run. The in-memory
        tracker is folded in as belt-and-braces for anything the broker did not report.
        """
        targets: dict[str, tuple[Instrument, int]] = {}  # trading_symbol -> (instrument, signed net)
        flat: set[str] = set()  # broker says square: NOT "the broker did not report it"
        for raw in self._fetch_broker_positions():
            row = normalize_position_row(raw)
            if row is None:
                continue
            if row["net_qty"] == 0:
                # A net-zero row is the broker ANSWERING "flat" -- the one case the tracker fold
                # below must not override. Read as silence, it re-opened a leg the operator had
                # already closed by hand, in the opposite direction.
                flat.add(row["trading_symbol"])
                continue
            targets[row["trading_symbol"]] = (self._instrument_from_position(row), row["net_qty"])
        for position in self._positions.open_positions():
            sym = position.instrument.trading_symbol
            if sym in flat:
                log.warning("square_off_skipped_broker_flat", trading_symbol=sym,
                            detail="broker reports this symbol square; the tracker is stale")
                self._exits.unregister(sym)
                continue
            if sym not in targets:
                signed = position.quantity if position.side is Side.BUY else -position.quantity
                targets[sym] = (position.instrument, signed)

        count = 0
        for instrument, net in targets.values():
            token = instrument.instrument_token
            ltp = self._ltp.get(token) if token else None
            # close in the correct direction: SELL to close a long (net > 0), BUY to close a short
            position_side = Side.BUY if net > 0 else Side.SELL
            exit_req = self._translator.build_exit(
                instrument, abs(net), ltp, position_side=position_side
            )
            self._exits.unregister(instrument.trading_symbol)
            if token:
                self._short_tokens.pop(token, None)
            self._orders.submit(exit_req)
            count += 1
        self._repo.record_audit("square_off", f"{reason} ({count} positions)")
        log.info("square_off_all", reason=reason, positions=count)
        if count == 0:
            log.warning("square_off_all_empty", reason=reason)

    def _fetch_broker_positions(self) -> list[dict]:
        """Current broker positions (raw dicts). Falls back to the last persisted snapshot if the
        live broker read fails, so a transient broker error still flattens off known state rather
        than silently doing nothing."""
        try:
            return self._broker.positions()
        except Exception:  # noqa: BLE001 - a broker read failure must not abort the flatten
            log.exception("square_off_broker_read_failed")
            try:
                return self._repo.latest_broker_positions()
            except Exception:  # noqa: BLE001
                log.exception("square_off_persisted_positions_read_failed")
                return []

    def _instrument_from_position(self, row: dict) -> Instrument:
        """Reconstruct a tradeable Instrument from a normalized broker position row. Only the
        symbol and exchange segment are sent to the broker when placing; strike/expiry/lot_size ride
        along on the model but are unused for a close, so they carry safe placeholders."""
        return Instrument(
            underlying=_coerce_enum(Underlying, row["underlying"], Underlying.NIFTY),
            exchange_segment=_coerce_enum(ExchangeSegment, row["exchange_segment"], ExchangeSegment.NSE_FO),
            trading_symbol=row["trading_symbol"],
            instrument_token=row["instrument_token"],
            expiry=date.today(),
            strike=Decimal(0),
            option_type=_coerce_enum(OptionType, row["option_type"], OptionType.CE),
            lot_size=0,
        )

    def process_control_commands(self) -> None:
        for cmd in self._repo.pop_pending_commands():
            log.info("control_command", command=cmd.command)
            if cmd.command == "stop":
                self._risk.manual_halt("dashboard stop")
                self.square_off_all("dashboard stop")
            elif cmd.command == "flatten":
                self.square_off_all("dashboard flatten")
            elif cmd.command == "start":
                self.start_session()

    # -- Introspection (used by tests & dashboard bridge) ------------------------------

    @property
    def positions(self) -> PositionTracker:
        return self._positions

    @property
    def risk(self) -> RiskManager:
        return self._risk

    @property
    def repo(self) -> Repository:
        return self._repo

    @property
    def orders(self) -> OrderManager:
        return self._orders

    @property
    def exits(self) -> ExitManager:
        return self._exits

    @property
    def order_tags(self) -> OrderTagRegistry:
        """The ``broker_order_id -> client_tag`` map the order feed attributes fills through."""
        return self._order_tags
