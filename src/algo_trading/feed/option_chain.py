"""Option-chain manager: track ATM, subscribe the ATM ±N window, and capture OI/LTP.

Given the live NIFTY spot it resolves ATM (with hysteresis to avoid flapping at a strike
boundary), resolves the ATM ±window CE/PE contracts, and drives dynamic subscribe/unsubscribe as
the window shifts. It maintains the latest chain state (OI/LTP/volume per strike/side) and a
per-option session VWAP, and streams snapshots to the batched writer.

The subscribe callback and snapshot writer are injected so the manager is testable without a live
broker.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from algo_trading.analytics.greeks import Greeks, compute_greeks, implied_forward, year_fraction
from algo_trading.domain.enums import ExchangeSegment, OptionType, Underlying
from algo_trading.domain.models import Instrument, Tick
from algo_trading.instruments.option_resolver import WeeklyOptionResolver
from algo_trading.observability.logging import get_logger
from algo_trading.strategy.indicators import TickVWAP

log = get_logger("feed.option_chain")

SubscribeFn = Callable[[str, ExchangeSegment], None]


@dataclass
class ChainQuote:
    instrument: Instrument
    oi: int | None = None
    ltp: Decimal = Decimal(0)
    volume: int | None = None
    greeks: Greeks | None = None


MISSING_LEGS_REPORTED = 8  # enough to diagnose; a 22-leg list in every log line is noise


@dataclass(frozen=True)
class BandCoverage:
    """Does the OI source actually driving the aggregate hold EVERY leg of the expected band?

    ``expected`` counts the (strike, side) legs of the ATM ±``strike_window`` band as the manager
    last re-windowed it (see ``chain_rewindowed``) -- NOT the legs that happen to be held.
    Measuring against what is held is the defect this exists to catch: a feed that never ticked
    half the band is perfectly self-consistent and reports a healthy-looking aggregate.

    ``complete is False`` means the aggregate is derived from an incomplete band, so the CE-vs-PE
    comparison is biased by whatever is absent. It does NOT mean the band is quiet: a strike
    genuinely quoting 0 OI is PRESENT and counts toward ``present``.
    """

    source: str  # "rest" | "feed" -- the source aggregate_oi() reads
    complete: bool
    expected: int
    present: int
    missing: tuple[str, ...]  # absent/unreadable legs, e.g. ("23150CE",), capped for logging


class OptionChainManager:
    def __init__(
        self,
        settings,
        resolver: WeeklyOptionResolver,
        *,
        subscribe: SubscribeFn | None = None,
        snapshot_writer=None,
        underlying: Underlying = Underlying.NIFTY,
    ) -> None:
        self._settings = settings
        self._resolver = resolver
        self._subscribe = subscribe or (lambda _t, _s: None)
        self._writer = snapshot_writer
        self._underlying = underlying
        self._step = settings.strike_step_for(underlying)
        self._window = settings.feed_window()  # capture/subscribe window (>= OI band)
        self._oi_band = settings.strike_window  # strikes each side of ATM the strategy aggregates
        self._hysteresis = self._step * Decimal("0.2")

        self._spot: Decimal | None = None
        self._atm: Decimal | None = None
        self._chain: dict[str, Instrument] = {}  # token -> instrument (current window)
        self._quotes: dict[str, ChainQuote] = {}  # token -> latest quote
        self._vwap: dict[str, TickVWAP] = {}
        self._last_volume: dict[str, int] = {}
        # Latest complete REST chain (NeoAPI.option_chain): (monotonic time, [(strike, type, oi)]).
        self._rest: tuple[float, dict[tuple[Decimal, OptionType], int]] | None = None
        self.band_drift_fallbacks = 0  # REST snapshots refused because the live band left them
        self._drift_consecutive = 0
        self.spot_rejections = 0  # index levels refused (unusable or implausible), all sources
        self._spot_reject_streak = 0
        # Entry EVALUATIONS refused because the band was short (Task 11). Not strictly
        # "entries lost": the gate runs before the CE-vs-PE tie check, so a cycle that
        # would have produced no signal anyway still counts one.
        self.feed_coverage_blocks = 0  # cumulative, all day
        self.coverage_short_streak = 0  # consecutive, reset on a covered read
        self._expiry_cache: tuple[date, date | None] | None = None
        self._rest_max_age = 3.0 * max(1, settings.chain_eval_seconds)
        # Why the last REST snapshot was refused, for the caller's own counter line. None once a
        # snapshot has been adopted.
        self.last_rejection: str | None = None

    @property
    def rest_max_age(self) -> float:
        """Seconds a REST-derived value stays usable: three evaluation cycles.

        Read by the orchestrator so the chain SPOT and the BASIS measured beside it age on the
        same window this manager ages its OI snapshot on, rather than on a second constant that
        could drift away from it.
        """
        return self._rest_max_age

    # -- Index spot -> ATM window ------------------------------------------------------

    def on_index_tick(self, tick: Tick) -> None:
        """An index-feed tick as the spot. Retained for the paper/backtest path and for any
        exchange that does quote index cash: on the live account the index cash tokens
        (``nse_cm|26000``, ``bse_cm|1``) answer ltp=0 forever, so ATM comes from
        :meth:`on_spot`, fed by the chain's own spot block, instead."""
        self.on_spot(tick.ltp, source="index_feed")

    def on_spot(self, ltp: Decimal | None, *, source: str = "chain") -> bool:
        """Set ATM from an index level, through the SAME hysteresis the index-tick path used.
        Returns whether the level was accepted.

        TWO guards, because a sign check alone is not enough:

        1. Absent, zero, negative, non-numeric, NaN or Inf -> ``chain_spot_rejected``.
           ``is_finite()`` is checked before any comparison (``Decimal("NaN") > 0`` raises).
        2. A level whose RESOLVED ATM is not a strike this underlying actually lists ->
           ``chain_spot_implausible``. A positive sub-strike level (0.01, reachable arithmetically
           whenever ``basis < fut_ltp < step/2``, and straight off the wire) rounds to ATM 0, and
           ``find_at_strike`` SNAPS to the nearest listed strike -- so ATM 0 does not fail, it
           silently re-windows onto the two deepest strikes in the master, stops capturing the
           real band and drops the strategy back to the feed. A factor-10 mis-scale collapses the
           window the same way. Both are positive, finite numbers that pass guard 1.

        Either way ATM is left exactly as it was (unset, if it never resolved) and ``_spot`` is
        not touched: an ATM of 0 would subscribe garbage strikes and aggregate 0 OI, and that is
        how a wrong trade gets placed.

        The bound is the exchange's own listed strike range, not a distance from the last
        accepted spot: a jump bound would refuse a genuine circuit-day gap -- precisely when ATM
        must follow -- and, with nothing re-anchoring it, would then refuse every level after it.

        Rejections are THROTTLED (first, then every tenth consecutive): the future feed drives
        this at ~1.8 ticks/s per underlying, so an unthrottled warning is an outage of its own.
        ``spot_rejections`` counts them all regardless.

        Values reaching here are already parsed by ``kotak_client._positive_decimal``; the
        contract is re-asserted because one caller derives its level arithmetically
        (``future ltp - basis``) instead of reading it off the wire.
        """
        if not isinstance(ltp, Decimal) or not ltp.is_finite() or ltp <= 0:
            self._refuse_spot("chain_spot_rejected", source, ltp,
                              "an absent/zero/non-finite spot never sets ATM")
            return False
        new_atm = self._resolver.atm_strike(self._underlying, ltp, self._step)
        bounds = self._resolver.strike_bounds(self._underlying)
        if bounds is None or not (bounds[0] <= new_atm <= bounds[1]):
            listed = f"{bounds[0]}..{bounds[1]}" if bounds is not None else "none listed"
            self._refuse_spot(
                "chain_spot_implausible", source, ltp,
                f"resolved ATM {new_atm} is outside this underlying's listed strikes ({listed}); "
                "a sub-strike or mis-scaled level would snap the window onto the deepest strikes",
            )
            return False
        self._spot_reject_streak = 0
        self._spot = ltp
        if self._atm is None or new_atm != self._atm and abs(ltp - self._atm) > (self._step / 2 + self._hysteresis):
            self._set_atm(new_atm)
        return True

    def _refuse_spot(self, event: str, source: str, ltp: object, detail: str) -> None:
        """Count a refused level and log it on the first and every tenth consecutive one."""
        self.spot_rejections += 1
        self._spot_reject_streak += 1
        n = self._spot_reject_streak
        if n == 1 or n % 10 == 0:
            log.warning(event, underlying=self._underlying.value, source=source, value=str(ltp),
                        atm=str(self._atm) if self._atm is not None else None,
                        consecutive=n, total=self.spot_rejections, detail=detail)

    def _set_atm(self, atm: Decimal) -> None:
        self._atm = atm
        self._rewindow()

    def _rewindow(self) -> None:
        if self._atm is None:
            return
        desired = self._resolver.chain(self._underlying, self._atm, self._window, self._step)
        desired_by_token = {i.instrument_token: i for i in desired}
        new_tokens = [t for t in desired_by_token if t not in self._chain]
        for token in new_tokens:
            inst = desired_by_token[token]
            self._chain[token] = inst
            self._subscribe(token, inst.exchange_segment)
        # drop tokens that left the window (stop tracking; leave any position feeds alone)
        for token in list(self._chain):
            if token not in desired_by_token:
                self._chain.pop(token, None)
                # The QUOTE goes with it. An untracked token can never tick again, so a quote
                # left here is frozen data that would answer for its leg if the band ever
                # returned to that strike -- coverage asks "is the leg there?", and a frozen
                # leg would answer yes forever. `_vwap`/`_last_volume` deliberately STAY: an
                # open short's VWAP-cross exit reads them, and that is the "leave any position
                # feeds alone" half of this prune.
                self._quotes.pop(token, None)
        if new_tokens:
            log.info("chain_rewindowed", atm=str(self._atm), subscribed=len(new_tokens),
                     window_size=len(self._chain))

    def _atm_forward(self, r: float, T: float) -> float | None:
        """Parity forward from the ATM CE/PE quotes currently held (None until both have ticked)."""
        if self._atm is None or T <= 0:
            return None
        ce = pe = None
        for q in self._quotes.values():
            if q.instrument.strike == self._atm and q.ltp > 0:
                if q.instrument.option_type is OptionType.CE:
                    ce = float(q.ltp)
                else:
                    pe = float(q.ltp)
        if ce is None or pe is None:
            return None
        return implied_forward(ce, pe, float(self._atm), r, T)

    def _greeks_for_tick(self, inst: Instrument, tick: Tick) -> Greeks | None:
        """Greeks for the just-ticked option; None whenever any input is unavailable."""
        try:
            if tick.ltp is None or tick.ltp <= 0:
                return None
            r = float(self._settings.risk_free_rate)
            T = year_fraction(tick.timestamp, inst.expiry)
            F = self._atm_forward(r, T)
            if F is None:
                return None
            return compute_greeks(float(tick.ltp), F, float(inst.strike), r, T, inst.option_type)
        except Exception:  # noqa: BLE001 - greeks must never break the feed loop
            log.warning("greeks_compute_failed", token=tick.instrument_token)
            return None

    # -- Option quotes -----------------------------------------------------------------

    def on_option_tick(self, tick: Tick) -> None:
        inst = self._chain.get(tick.instrument_token)
        if inst is None:
            return  # not a chain contract we're tracking
        greeks = self._greeks_for_tick(inst, tick)
        self._quotes[tick.instrument_token] = ChainQuote(
            instrument=inst, oi=tick.oi, ltp=tick.ltp, volume=tick.volume, greeks=greeks
        )
        # volume-weighted VWAP by per-tick volume delta (fallback: equal weight)
        weight: Decimal | None = None
        if tick.volume is not None:
            prev = self._last_volume.get(tick.instrument_token)
            self._last_volume[tick.instrument_token] = tick.volume
            if prev is not None:
                weight = Decimal(max(0, tick.volume - prev))
        vwap = self._vwap.setdefault(tick.instrument_token, TickVWAP())
        vwap.update(tick.ltp, weight)

        if self._writer is not None:
            self._writer.add(
                {
                    "underlying": inst.underlying.value, "strike": str(inst.strike),
                    "option_type": inst.option_type.value, "instrument_token": tick.instrument_token,
                    "oi": tick.oi, "ltp": str(tick.ltp), "volume": tick.volume,
                    "vwap": str(vwap.value) if vwap.value is not None else None,
                    "expiry": inst.expiry,
                    "iv": str(greeks.iv) if greeks else None,
                    "delta": str(greeks.delta) if greeks else None,
                    "gamma": str(greeks.gamma) if greeks else None,
                    "theta": str(greeks.theta) if greeks else None,
                    "vega": str(greeks.vega) if greeks else None,
                    "timestamp": tick.timestamp,
                }
            )

    # -- Accessors ---------------------------------------------------------------------

    @property
    def atm(self) -> Decimal | None:
        return self._atm

    def chain_state(self) -> list[ChainQuote]:
        return list(self._quotes.values())

    def _band_strikes(self) -> list[Decimal]:
        if self._atm is None:
            return []
        return [self._atm + k * self._step for k in range(-self._oi_band, self._oi_band + 1)]

    def _covers_band(self, oi: dict[tuple[Decimal, OptionType], int]) -> bool:
        """Every strike in the CURRENT band is present on both sides."""
        strikes = self._band_strikes()
        return bool(strikes) and all(
            (k, t) in oi for k in strikes for t in (OptionType.CE, OptionType.PE)
        )

    def apply_chain_snapshot(self, rows: list[dict]) -> bool:
        """Adopt a REST ``option_chain`` snapshot as the OI source for strategy evaluation.

        Accepted only when it is the expected expiry (an unknown expected expiry, or rows without
        one, are REJECTED, not skipped) and covers every strike of the strategy band on both sides.
        Anything else is rejected (logged) and the feed-derived chain keeps driving -- a partial
        REST chain must never replace a fuller feed one. Returns whether it was adopted.

        Every rejection carries a DISTINCT ``reason``, and ``last_rejection`` holds it for the
        caller's own counter. The no-ATM case used to return False with no line of any level, and
        every other cause -- empty, expiry mismatch, unknown expected expiry, unreadable OI, a
        half-covered band -- was reported identically. On day one those must be separable inside
        the first minute: no ATM yet is ordinary startup, "every row is another expiry" is a
        resolver bug, and a hole in the band is a degraded but working chain.
        """
        want = self._resolver.current_week_expiry(self._underlying)
        usable = {
            (r["strike"], OptionType(r["option_type"])): int(r["oi"]) for r in rows
            if r.get("oi") and want is not None and r.get("expiry") == want
        }
        expiry_mismatch = sum(1 for r in rows if want is None or r.get("expiry") != want)
        reason, extra = self._snapshot_rejection(rows, usable, want, expiry_mismatch)
        if reason is not None:
            self.last_rejection = reason
            log.warning("option_chain_snapshot_rejected", underlying=self._underlying.value,
                        reason=reason, rows=len(rows), usable=len(usable),
                        expiry_mismatch=expiry_mismatch, expected_expiry=str(want),
                        atm=str(self._atm) if self._atm is not None else None, **extra)
            return False
        self.last_rejection = None
        self._rest = (time.monotonic(), usable)
        self._drift_consecutive = 0
        return True

    def _snapshot_rejection(
        self,
        rows: list[dict],
        usable: dict[tuple[Decimal, OptionType], int],
        want: date | None,
        expiry_mismatch: int,
    ) -> tuple[str | None, dict]:
        """``(reason, extra log fields)`` for a snapshot, or ``(None, {})`` when it is adoptable.

        Ordered most-fundamental first, so the reason names the cause nearest the root rather
        than the symptom it produces downstream (no ATM makes the band unknowable, an unknown
        expiry makes every row a mismatch, and a mismatch makes the OI unreadable).
        """
        if self._atm is None:
            return "no_atm", {}
        if not rows:
            return "empty", {}
        if want is None:
            return "expiry_unknown", {}
        if not usable and expiry_mismatch:
            return "expiry_mismatch", {}
        if not usable:
            return "no_usable_oi", {}
        strikes = self._band_strikes()
        if not strikes:
            return "band_unknown", {}
        missing_ce = sum(1 for k in strikes if (k, OptionType.CE) not in usable)
        missing_pe = sum(1 for k in strikes if (k, OptionType.PE) not in usable)
        if missing_ce or missing_pe:
            return "band_incomplete", {
                "band_strikes": len(strikes),
                "missing_ce": missing_ce,
                "missing_pe": missing_pe,
            }
        return None, {}

    def _rest_state(self) -> str:
        """``fresh`` (usable now), ``stale``, ``drifted`` (live band no longer covered) or ``none``."""
        if self._rest is None:
            return "none"
        if time.monotonic() - self._rest[0] > self._rest_max_age:
            return "stale"
        return "fresh" if self._covers_band(self._rest[1]) else "drifted"

    @property
    def oi_source(self) -> str:
        """``rest`` only while a fresh snapshot covers the live band, else ``feed``."""
        return "rest" if self._rest_state() == "fresh" else "feed"

    def aggregate_oi(self) -> tuple[int, int]:
        """(total CE OI, total PE OI) across the strategy's ATM ±strike_window band. The capture
        window may be wider (for the chain view); OI aggregation stays on the central band.

        Uses the latest REST chain only while it is fresh AND still covers every strike of the live
        band on both sides (re-asserted on every read: ATM moves after adoption). Otherwise falls
        back to the per-strike feed quotes.

        On that FALLBACK the sums are not self-describing: a strike the feed never ticked
        contributes nothing and the totals come back looking exactly like a complete band. The
        sums are deliberately left as they are -- an aggregate is not the place to invent a
        sentinel -- and the completeness of the band is reported SEPARATELY by
        :meth:`band_coverage`, which the entry decision goes through via
        :meth:`check_entry_coverage` (Task 11)."""
        state = self._rest_state()
        if state == "fresh" and self._rest is not None and self._atm is not None:
            band = self._oi_band * self._step
            hits = [(t, oi) for (k, t), oi in self._rest[1].items() if abs(k - self._atm) <= band]
            return (sum(oi for t, oi in hits if t is OptionType.CE),
                    sum(oi for t, oi in hits if t is OptionType.PE))
        if state == "drifted":
            self.band_drift_fallbacks += 1
            self._drift_consecutive += 1
            n = self._drift_consecutive
            if n == 1 or n % 10 == 0:  # visible, not per-evaluation noise
                log.warning("chain_snapshot_band_drifted", underlying=self._underlying.value,
                            atm=str(self._atm), consecutive=n, total=self.band_drift_fallbacks)
        elif state == "stale" and self._rest is not None:
            log.warning("option_chain_snapshot_stale", underlying=self._underlying.value,
                        age_s=round(time.monotonic() - self._rest[0], 1))
            self._rest = None  # announce once; the feed drives until the next good snapshot
        band = self._oi_band * self._step
        in_band = [
            q for q in self._quotes.values()
            if self._atm is not None and abs(q.instrument.strike - self._atm) <= band
        ]
        ce = sum(q.oi or 0 for q in in_band if q.instrument.option_type is OptionType.CE)
        pe = sum(q.oi or 0 for q in in_band if q.instrument.option_type is OptionType.PE)
        return ce, pe

    # -- Band coverage (Task 11) -------------------------------------------------------

    @staticmethod
    def _leg_label(strike: Decimal, option_type: OptionType) -> str:
        """``23150PE``. Integral strikes print as integers (a bare ``normalize()`` would render
        Decimal("23000") as ``2.3E+4``, which nobody can grep for)."""
        shown = strike.quantize(Decimal(1)) if strike == strike.to_integral_value() else strike
        return f"{shown}{option_type.value}"

    def _expected_expiry(self) -> date | None:
        """The current-week expiry, cached per calendar day.

        ``current_week_expiry`` rescans the whole scrip master, and coverage is read on every
        evaluation and every health render, so the answer is memoised against ``date.today()``.
        Keying the cache on the date is also what makes it re-resolve across a weekly roll
        without anything having to invalidate it.
        """
        today = date.today()
        if self._expiry_cache is None or self._expiry_cache[0] != today:
            self._expiry_cache = (today, self._resolver.current_week_expiry(self._underlying))
        return self._expiry_cache[1]

    def _feed_oi_legs(self) -> set[tuple[Decimal, OptionType]]:
        """The (strike, side) legs the feed holds a READABLE OI for, ON THE EXPECTED EXPIRY.

        ``oi is None`` -- a tick that carried no OI field at all, which this broker does send --
        is an ABSENT value, not a zero, so that leg does not count as held. A genuine ``0``
        does: a quiet strike is data, and refusing to trade on it would be a different bug.

        The expiry is part of the leg's identity, not decoration. ``_quotes`` is keyed by token
        while coverage is keyed by (strike, side), so without this a weekly roll in a
        restart-free process lets LAST week's expired contracts answer for this week's band:
        the gate would pass on entirely dead data and the aggregate would sum a dead expiry's
        open interest. ``_rewindow`` and ``reset_session`` both prune ``_quotes`` as well, but
        this makes the verdict correct by construction rather than correct because something
        remembered to prune. An unresolvable expected expiry FAILS CLOSED -- nothing counts as
        held -- matching ``apply_chain_snapshot``, which rejects rather than skips.
        """
        want = self._expected_expiry()
        if want is None:
            return set()
        return {
            (q.instrument.strike, q.instrument.option_type)
            for q in self._quotes.values()
            if q.oi is not None and q.instrument.expiry == want
        }

    def band_coverage(self) -> BandCoverage:
        """Does the source ``aggregate_oi`` currently reads cover the whole expected band?

        PURE -- no counters, no logs -- so ``chain_health`` and the dashboard can ask on every
        render. :meth:`check_entry_coverage` is the counted, throttled gate for the decision.

        On ``rest`` this is complete by construction (a snapshot is adopted only when it covers
        the band, and ``_rest_state`` re-asserts it), so the primary path is never gated here.
        With no ATM the expected band is unknown, which is reported as NOT covered rather than
        as vacuously complete.
        """
        source = self.oi_source
        held: set[tuple[Decimal, OptionType]] | frozenset[tuple[Decimal, OptionType]]
        if source == "rest" and self._rest is not None:
            held = frozenset(self._rest[1])
        else:
            held = self._feed_oi_legs()
        expected = [
            (k, t) for k in self._band_strikes() for t in (OptionType.CE, OptionType.PE)
        ]
        missing = [self._leg_label(k, t) for k, t in expected if (k, t) not in held]
        return BandCoverage(
            source=source,
            complete=bool(expected) and not missing,
            expected=len(expected),
            present=len(expected) - len(missing),
            missing=tuple(missing[:MISSING_LEGS_REPORTED]),
        )

    def check_entry_coverage(self) -> BandCoverage:
        """The gate a new ENTRY goes through: the same verdict, counted and logged when short.

        Short coverage BLOCKS new entries (the caller refuses the signal): the primary path is
        complete by construction, so a fallback is already an exceptional state -- stalling an
        entry through a degraded window costs an opportunity, while a wrong-side short costs
        money.

        EXITS, square-off and the kill switch never call this. Gating an exit would trap a live
        position behind a data problem, which is strictly worse than the disease.

        The warning is throttled to the first and every tenth consecutive refusal, matching the
        other chain counters: the OI timer fires every few seconds, and a warning per cycle
        becomes wallpaper. ``feed_coverage_blocks`` counts every one regardless.
        """
        coverage = self.band_coverage()
        if coverage.complete:
            self.coverage_short_streak = 0
            return coverage
        self.feed_coverage_blocks += 1
        self.coverage_short_streak += 1
        n = self.coverage_short_streak
        if n == 1 or n % 10 == 0:
            log.warning(
                "chain_feed_coverage_short", underlying=self._underlying.value,
                source=coverage.source, atm=str(self._atm) if self._atm is not None else None,
                expected=coverage.expected, present=coverage.present,
                missing=list(coverage.missing), consecutive=n,
                total=self.feed_coverage_blocks,
                detail="the OI band is short of legs, so the CE-vs-PE comparison is biased by "
                       "what is absent; NEW ENTRIES are refused until it is covered again. "
                       "Exits, square-off and the kill switch are unaffected",
            )
        return coverage

    def vwap_for(self, instrument_token: str) -> Decimal | None:
        v = self._vwap.get(instrument_token)
        return v.value if v else None

    def greeks_for(self, instrument_token: str) -> Greeks | None:
        q = self._quotes.get(instrument_token)
        return q.greeks if q else None

    def reset_session(self) -> None:
        # The quotes go too. A weekly expiry roll happens overnight, and this runs again at each
        # market open, so carrying yesterday's OI into a new session is how a DEAD expiry's open
        # interest would be summed into today's entry decision.
        self._quotes.clear()
        for v in self._vwap.values():
            v.reset()
        self._last_volume.clear()
