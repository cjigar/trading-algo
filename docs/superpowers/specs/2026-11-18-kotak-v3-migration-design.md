# Migrate to Kotak Neo SDK v3 (kotakneoapi 3.x) — restore the market feed

**Date:** 2026-11-18
**Status:** Design — awaiting approval
**Retires:** `vendor/neo_api_client-2.0.0-py3-none-any.whl` and its README (v3 ships on PyPI
under the *same* import name `neo_api_client`, so the two cannot coexist).
**Related:** `2026-11-18-broker-positions-tab-design.md` (REST-sourced LTP, the stop-gap this
replaces for live pricing).

## Problem

Kotak decommissioned the legacy HS market feed on 2026-09-15. `wss://mlhsm.kotaksecurities.com`,
hard-coded at `neo_api_client/urls.py:4` in the vendored v2 SDK, is NXDOMAIN. Consequences:

- No index ticks -> no candles -> no VWAP/ORB/RSI -> **the strategy cannot produce a signal**.
- No option-chain ticks -> `option_chain_snapshots` stays empty -> the OI strategy has no data.
- Live position pricing was restored over REST as a stop-gap, but it is 5s-cadence polling, not
  a feed.

The v2 SDK cannot be fixed by changing the URL: Kotak's own guidance is that the replacement
feed uses a different protocol.

## Verified by spike (2026-11-18, from the whitelisted production IP)

Everything below was confirmed against the live account, read-only, no orders:

| Fact | Result |
|---|---|
| Package | `kotakneoapi==3.0.13`, imports as `neo_api_client` (same name as v2 — they conflict) |
| Auth constructor | **`NeoAPI(consumer_key=<KOTAK_ACCESS_TOKEN>, neo_fin_key="neotradeapi", environment="prod")`** |
| v2 -> v3 auth change | **NONE.** `broker/auth.py:_build_client` already passes `consumer_key=<access token>` and documents that the SDK's naming is misleading. The spike's first failure (`400 Missing required field 'Authorization'`) came from the throwaway script passing `access_token=`, not from this codebase. Confirmed: `consumer_key` is correct on both v2 and v3. |
| `totp_login` / `totp_validate` | Same names, same arguments (`mobile_number`, `ucc`, `totp`; `mpin`). ACCEPTED |
| Feed URL | `wss://sfeed.kotaksecurities.com/apifeed` |
| `create_websocket()` | Returns `SFeedWebSocket` with `user`/`auth`/`ucc`/`sid` populated post-auth |
| Connect + subscribe | `connect()` -> `is_connected=True`; `subscribe_index([WsToken(seg, tok)])` -> `subscription_count=2` |
| Messages | **4 messages in 20s with the market CLOSED**, typed `SFeedScripLite` |
| Subscription cap | `max_subscriptions=3000` (v2's cap was ~200) |
| REST surface | `positions`, `order_report`, `trade_report`, `limits`, `quotes`, `place_order`, `modify_order`, `cancel_order`, `scrip_master`, `search_scrip` — all same names as v2 |
| New REST | `option_chain(exchange, underlying, expiry, ...)`, `historical_data`, `expiries`, `whatsmyip` |
| Resilience | `timeout` on the constructor; built-in `reconnect_delay`, `max_reconnect_attempts`, `ping_interval`, circuit breaker, rate limiter |
| Typed errors | `AuthenticationError`, `AuthorizationError`, `RateLimitError`, `NetworkError`, `TimeoutError`, `ValidationError`, `WebSocketError` |

**The defining constraint:** `SFeedWebSocket` is **async/await** (`async with`, `await
subscribe_*`, `async for message in ws`, `asyncio.Queue` internally). The trading loop is
synchronous and threaded.

## Goal

Restore a live market feed so the strategy can signal again, and retire the vendored wheel —
adopting the capabilities v3 adds where they simplify existing code.

## Non-goals / anti-goals

- **Not** converting the trading loop to async. That is a large, risky change to live-money
  code for no gain; the feed is bridged into the existing sync loop instead.
- **Not** changing strategy logic, risk limits, or order placement.
- **Anti-goal:** a silent feed. The 2026-09-15 outage ran undetected until 2026-11-18 because
  nothing alerted on "no ticks". Staleness must be loud.
- **Anti-goal:** leaking credentials to logs (see Risks).

## Approaches

| Approach | Verdict |
|---|---|
| Convert the trading loop to async | **Rejected** — rewrites the orchestrator, scheduler and execution path around a feed change. Unjustifiable risk on a live-money loop. |
| Poll REST `quotes()` instead of a feed | **Rejected as the primary path** — already shipped as the stop-gap. 5s polling cannot build 5-minute candles accurately or capture OI movement. |
| **Run the async feed on a dedicated thread with its own event loop, bridged to the sync loop by a thread-safe queue** | **Chosen** — confines async to one module. `LiveFeedCoordinator`'s existing `on_tick`/`on_order_event` callback contract is preserved, so the orchestrator is untouched. |

## Design

### The bridge

A `SFeedThread` owning `asyncio.new_event_loop()` in a daemon thread, running the `async for`
drain and invoking the existing sync `on_tick` callback (via the SDK's `on_message` callback or
the iterator, whichever proves more robust under reconnect). Subscriptions are requested from
the sync side by submitting coroutines with `asyncio.run_coroutine_threadsafe`.
`LiveFeedCoordinator`'s public surface (`start`, `reconnect`, `subscribe_option`) is unchanged.

### Tick normalisation

`SFeedScrip`/`SFeedScripLite`/`SFeedIndex` are typed models carrying `last_traded_price`,
`open_interest`, `volume_traded_today`, `average_trade_price`, `instrument_token`,
`exchange_segment`. Most of `normalize_tick`'s key-guessing against raw dicts disappears.
**Open question for the builder:** the spike's `subscribe_index` delivered `SFeedScripLite`, not
`SFeedIndex`, so message type does not map 1:1 to the subscribe call — handle by message type,
not by what was subscribed.

### Adopted capabilities (the "full modernisation" scope)

1. **`option_chain()` REST** replaces per-strike subscription for chain capture where it can —
   decided against live data during implementation, not assumed here.
2. **`historical_data()`** backfills candles on start so indicators are not cold after a
   restart.
3. **Typed exceptions** replace `KotakClient`'s `_AUTH_FRAGMENTS`/`_RETRYABLE_FRAGMENTS` string
   matching.
4. **`timeout`** set on the constructor — closes the unbounded-`requests.get` hazard that can
   block the 1s loop, and with it the operator's manual square-off path.
5. **Built-in reconnect** supersedes parts of `LiveFeedCoordinator`'s own reconnect and the
   off-hours gating; whatever becomes redundant is deleted, including the two clock-dependent
   tests in `tests/test_live_feed.py` if their behaviour moves into the SDK.
6. **`max_subscriptions=3000`** removes the reason `chain_feed_window` is capped at 20.
   Widening it is a *follow-up decision with the operator*, not part of this change.

### Units changed

`broker/market_data.py` (rewrite), `broker/live_feed.py` (rewrite + thread bridge),
`broker/auth.py` (typed errors only — the `consumer_key` mapping is already correct), `broker/kotak_client.py` (typed errors,
timeout), `instruments/scrip_master.py` (verify loader against v3 `scrip_master`),
`strategy/candle_builder.py` + OI path (tick shape), `pyproject.toml` (add `kotakneoapi`,
drop the wheel), `Dockerfile`, `Makefile`, and deletion of `vendor/`.

## Risks

- **Credential leakage to logs.** The v3 SDK logs full request bodies on API errors at ERROR
  level — the spike printed the account's mobile number and UCC. In production these reach
  container logs. Logging MUST be configured to suppress or scrub `neo_api_client.rest` request
  bodies before this runs live. Treated as a release blocker.
- **Silent unauthenticated reads.** `positions()` returned `0 rows` without raising when called
  before auth. An empty position list is indistinguishable from a flat account, so the auth
  state must be asserted rather than inferred.
- **Off-hours behaviour.** The spike received messages with the market closed, so "ticks are
  arriving" is not evidence the feed is healthy during a session. Staleness detection must stay
  keyed on market hours.
- Only index subscription was exercised. Option-scrip subscription at ~170 tokens, order-feed
  integration, and reconnect under load are unproven.

## Verification

`make check` + `pytest apps/api/tests` + `tsc --noEmit`. Then, in this order: a read-only
capture-mode session against the live account during market hours (`run_capture` places no
orders) proving ticks -> candles -> chain snapshots; then paper mode for a full session; then
live. Deploy after 15:30 IST per the standing rule.
