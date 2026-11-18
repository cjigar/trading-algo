# Kotak Neo SDK v3 Migration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Restore a live market feed by moving to `kotakneoapi` 3.x, bridging its async WebSocket into the existing synchronous trading loop, and retiring the vendored v2 wheel.

**Architecture:** The REST surface is name-compatible, so `KotakClient`/`SessionManager` largely survive. The feed is a rewrite: `SFeedWebSocket` is async, so it runs on a dedicated thread with its own event loop and pushes ticks through a thread-safe queue into the existing sync `on_tick` callback. `LiveFeedCoordinator`'s public surface is preserved so the orchestrator is untouched.

**Tech Stack:** Python 3.11, `kotakneoapi` 3.0.13, asyncio + threading bridge, pytest.

**Spec:** `docs/superpowers/specs/2026-11-18-kotak-v3-migration-design.md`

## Global Constraints

- The trading loop stays synchronous. Async is confined to the feed module.
- `LiveFeedCoordinator`'s public surface (`start`, `reconnect`, `subscribe_option`, `is_stale`) must not change — the orchestrator depends on it.
- v3 imports as `neo_api_client`, the same name as the vendored wheel: they CANNOT coexist. `vendor/` is deleted in Task 1 or nothing works.
- Auth already passes `consumer_key=<access token>`; do NOT "fix" it.
- Keep `sqlmodel==0.0.39` / `SQLAlchemy<2.1`.
- Bare `pytest` excludes `apps/api/tests`; run it explicitly.
- Deploy after 15:30 IST — a rebuild restarts the live loop.
- No task may place, modify or cancel an order.

## Review Focus

1. **Credential leakage to logs** — the SDK logs full request bodies at ERROR, including mobile number and UCC. In production these reach container logs. Release blocker. (Task 2)
2. **Ticks arrive off-hours** — the spike received 4 messages with the market closed, so "ticks flowing" does not mean "feed healthy". Staleness must stay keyed on market hours or the 15-Sep-style silent outage repeats. (Task 6)
3. **Unauthenticated REST returns empty, not an error** — `positions()` gave `0 rows` pre-auth; an empty list is indistinguishable from a flat account, which is the dangerous direction for anything acting on positions. (Task 3)
4. **Message type does not match the subscribe call** — `subscribe_index` delivered `SFeedScripLite`, not `SFeedIndex`. Dispatch on message type, never on what was subscribed. (Task 5)
5. **Resubscribe after reconnect at ~170 option tokens** — only 2 index tokens were proven. A reconnect that silently drops subscriptions looks identical to a quiet market. (Task 6)

---

### Task 1: Swap the dependency, delete the vendored wheel

**Files:** Modify `pyproject.toml`, `Dockerfile`, `Makefile`; Delete `vendor/`; Test `tests/test_broker.py`

**Interfaces:** Produces an environment where `import neo_api_client` resolves to v3 (`neo_api_client.__version__` 3.x).

- [ ] **Step 1:** Write a failing test asserting the installed SDK is v3 and the wheel is gone.

```python
def test_sdk_is_v3_and_vendored_wheel_is_retired():
    import neo_api_client, pathlib
    assert neo_api_client.__version__.startswith("3."), neo_api_client.__version__
    assert not list((pathlib.Path(__file__).parents[1] / "vendor").glob("*.whl"))
```

- [ ] **Step 2:** Run it. Expected: FAIL (v2 installed, wheel present).
- [ ] **Step 3:** Add `"kotakneoapi>=3.0.13,<4"` to `pyproject.toml` dependencies; restore the Dockerfile's pip step to a plain `pip install ".[postgres]"` (no `COPY vendor`); point `make install-broker` at the normal install; delete `vendor/`. Reinstall the venv.
- [ ] **Step 4:** Run it. Expected: PASS. Also run the full suite — `test_no_operator_instruction_points_at_the_blocked_repo` must still pass.
- [ ] **Step 5:** Commit.

---

### Task 2: Stop the SDK logging credentials (release blocker)

**Files:** Modify `src/algo_trading/observability/logging.py`; Test `tests/test_alerts.py` or a new `tests/test_sdk_logging.py`

**Interfaces:** Produces `configure_sdk_logging()`, called from the logging setup, which prevents `neo_api_client.*` records from emitting request bodies.

- [ ] **Step 1:** Write the failing test — a record shaped like the SDK's error log must not reach a handler with `mobileNumber`/`ucc`/`mpin`/`totp` values in it.
- [ ] **Step 2:** Run it. Expected: FAIL (the body is emitted verbatim).
- [ ] **Step 3:** Implement `configure_sdk_logging()` — raise the `neo_api_client.rest` logger's level and/or attach a scrubbing filter over the known sensitive keys. Prefer dropping the body wholesale: nothing in it is needed for diagnosis beyond status and request id.
- [ ] **Step 4:** Run it. Expected: PASS.
- [ ] **Step 5:** Commit.

---

### Task 3: Typed errors, constructor timeout, and an asserted auth state

**Files:** Modify `src/algo_trading/broker/kotak_client.py`, `src/algo_trading/broker/auth.py`; Test `tests/test_broker.py`

**Interfaces:** `KotakClient._call` maps v3's `AuthenticationError`/`AuthorizationError` -> `AuthError`, `RateLimitError`/`NetworkError`/`TimeoutError` -> retryable `BrokerError`, replacing `_AUTH_FRAGMENTS`/`_RETRYABLE_FRAGMENTS`. `SessionManager` constructs `NeoAPI(..., timeout=<settings.broker_timeout_seconds>)`.

- [ ] **Step 1:** Write failing tests: each v3 exception maps to the right internal error; a read issued before `totp_validate` raises rather than returning `[]`; the constructor receives a non-None timeout.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Add `broker_timeout_seconds: int = 10` to settings. Keep the string-fragment path as a fallback only if v3 still raises bare exceptions anywhere.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit.

---

### Task 4: The async→sync feed bridge

**Files:** Create `src/algo_trading/broker/sfeed_thread.py`; Test `tests/test_sfeed_thread.py`

**Interfaces:** Produces
`SFeedThread(ws_factory: Callable[[], Any], on_message: Callable[[Any], None], on_error: Callable[[Exception], None])`
with sync methods `start()`, `stop()`, `is_running() -> bool`,
`submit(coro_factory) -> None` (fire-and-forget via `run_coroutine_threadsafe`), and
`subscribe(tokens: list[tuple[str, str]], intent: str) -> None`.

Runs `asyncio.new_event_loop()` in a daemon thread; drains the SDK's async iterator and invokes the **sync** `on_message` for each message. Exceptions in the drain go to `on_error` and must never kill the thread silently.

- [ ] **Step 1:** Write failing tests against a FAKE async websocket (no network): messages reach the sync callback in order; `stop()` joins the thread and closes the loop; an exception in the drain reaches `on_error` and the thread stays alive; `subscribe` from the sync side reaches the fake's `subscribe_*`.
- [ ] **Step 2:** Run. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS, with no "coroutine was never awaited" or pending-task warnings — the output must be pristine.
- [ ] **Step 5:** Commit.

---

### Task 5: Normalise typed v3 messages into `Tick`

**Files:** Modify `src/algo_trading/broker/market_data.py`; Test `tests/test_broker.py`

**Interfaces:** `normalize_tick` accepts a v3 model (`SFeedScrip`, `SFeedScripLite`, `SFeedIndex`) and returns the existing `Tick`. Dispatch on the MESSAGE TYPE, not on what was subscribed (review focus 4). Fields: `instrument_token`, `exchange_segment`, `last_traded_price`, `open_interest`, `volume_traded_today`.

- [ ] **Step 1:** Write failing tests: each of the three model types yields a correct `Tick`; a model whose `last_traded_price` is 0/None yields `None` rather than a zero-priced tick (the same hazard fixed in the REST path); `open_interest` survives for the OI strategy.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Delete the raw-dict key-guessing that the typed models make dead.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit.

---

### Task 6: Rewire `LiveFeedCoordinator` onto the bridge

**Files:** Modify `src/algo_trading/broker/live_feed.py`, `src/algo_trading/broker/market_data.py` (`FeedHandler`); Test `tests/test_live_feed.py`

**Interfaces:** Consumes `SFeedThread` (Task 4) and `normalize_tick` (Task 5). `LiveFeedCoordinator.start/reconnect/subscribe_option/is_stale` keep their current signatures and semantics.

Delete whatever the SDK now owns: the hand-rolled reconnect loop in `FeedHandler.reconnect` and its `_resubscribe_all`, if `reconnect_delay`/`max_reconnect_attempts` cover them. Keep `in_feed_window` gating — the SDK reconnecting off-hours is exactly the leak it was added to stop.

- [ ] **Step 1:** Write failing tests: a reconnect resubscribes ALL previously subscribed tokens including ~170 option tokens (review focus 5); staleness is reported during market hours when no tick has arrived, and NOT reported off-hours even though messages may still arrive (review focus 2); `subscribe_option` is idempotent.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Where SDK behaviour replaces project code, delete the project code rather than leaving it unreachable. If the two clock-dependent tests in this file become obsolete, delete them; if they survive, give them `@freeze_time` — they currently pass only during market hours.
- [ ] **Step 4:** Run. Expected: PASS, at any time of day.
- [ ] **Step 5:** Commit.

---

### Task 7: Backfill candles with `historical_data`

**Files:** Modify `src/algo_trading/strategy/candle_builder.py` or `core/orchestrator.py` (whichever owns warm-up); Test `tests/test_orchestrator_indicator_candles.py`

**Interfaces:** Produces `backfill_candles(underlying, timeframe_minutes, lookback) -> int` seeding the candle store from `NeoAPI.historical_data` so indicators are not cold after a restart.

- [ ] **Step 1:** Write failing tests: a cold start with history available yields a populated indicator panel; a `historical_data` failure degrades to the current cold-start behaviour and never blocks startup; backfilled candles are not duplicated on a second call.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement, reusing `upsert_nifty_candle`'s existing idempotency.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit.

---

### Task 8: Source the option chain from `option_chain()`

**Files:** Modify `src/algo_trading/feed/option_chain.py`, `src/algo_trading/broker/kotak_client.py`; Test `tests/test_option_chain.py`

**Interfaces:** Produces `KotakClient.option_chain(underlying, expiry) -> list[dict]` normalised to the existing snapshot row shape (`strike`, `option_type`, `instrument_token`, `oi`, `ltp`, `volume`).

**Decide against live data during implementation, not from this plan:** whether `option_chain()` fully replaces per-strike subscription or only seeds it. If per-strike ticks carry OI the REST call lacks, keep both and say so in the ledger.

- [ ] **Step 1:** Write failing tests: the response maps to snapshot rows; a missing/partial response yields no rows rather than rows with zeroed OI; the existing aggregation over `strike_window` is unchanged.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run. Expected: PASS. Then `make check` + `pytest apps/api/tests`.
- [ ] **Step 5:** Commit.

---

## Final verification (not a task — do this before calling the branch done)

1. `make check`, `pytest apps/api/tests`, `tsc --noEmit`.
2. **Capture mode against the live account during market hours** (`run_capture` wires a PaperBroker and cannot order): confirm ticks -> candles -> `option_chain_snapshots` rows, and that `mtm_pending_count` reaches 0.
3. Grep the container logs for the account's mobile number and UCC. Finding either means Task 2 regressed and the branch does not ship.
4. Only then paper mode for a full session, then live.

---

### Task 9: Close the duplicate-entry window after an ambiguous order failure

**Added 2026-11-18 after Task 3's review.** MUST land before the feed is armed.

**Files:** Modify `src/algo_trading/core/orchestrator.py`, `src/algo_trading/risk/risk_manager.py`; Test `tests/test_oi_orchestrator.py`, `tests/test_risk.py`

**The defect (confirmed, pre-existing):** `orchestrator.py:617-622` catches a submit failure and
`return`s *before* `self._risk.register_entry()` — deliberately, "do not count a failed submit as
an entry". But `KotakClient` now refuses to retry an ambiguous write because the order may already
have reached the broker. So after a timeout: `_entries_today` is unmoved, `open_position_count()`
is still 0 (no fill event yet), `OISellingStrategy.evaluate` is stateless and re-emits the
identical signal on the next `chain_eval_seconds` tick (30s), and `RiskManager.check_entry` —
which gates only on `open_position_count()` and `_entries_today` — allows it. Result: a SECOND
live short for the same leg. `max_positions=1` only blocks after the first fill arrives.
`_handle_signal` (the VWAP path, `:654`) calls `submit` with no try/except at all and leaks the
same hazard through the loop's broad `except`.

**Interfaces:** Produces a way to distinguish "submit definitely failed" from "submit outcome
unknown". An unknown outcome must block further entries for that instrument until a
`refresh_broker_account` reconcile against `order_report` proves whether the order exists.

- [ ] **Step 1:** Write the failing test — an ambiguous (non-terminal) submit failure followed by
      a re-emitted identical signal must NOT produce a second `place_order`, until a reconcile
      shows no such order at the broker.
- [ ] **Step 2:** Run it. Expected: FAIL (a second order is placed).
- [ ] **Step 3:** Implement. A terminal `OrderRejected` may still leave entries open (nothing was
      executed); only an ambiguous failure arms the block. Cover the VWAP path too.
- [ ] **Step 4:** Run it. Expected: PASS.
- [ ] **Step 5:** Commit.

---

### Task 10: Restore the order feed on v3 (BLOCKS LIVE MODE)

**Added 2026-11-18 after Task 6.** Like Task 9, this MUST land before live arming. Unlike Task 9
this is a NEW regression introduced by the migration itself: v2 had a working order feed.

**The defect (verified by the controller against the installed SDK):**
- `NeoAPI.subscribe_to_orderfeed()` raises `NotImplementedError("Always. The legacy WebSocket has
  been removed.")` (`neo_api.py:978`). Task 6 made `start()` survive this with a loud
  `order_feed_unavailable` error rather than taking the market feed down with it.
- The replacement is `NeoAPI.create_order_feed() -> OrderFeedWebSocket`, an ASYNC client that
  bridges through the existing `SFeedThread` with no changes to the bridge.
- **The real blocker:** `OrderData` has 18 fields and NONE of them is a client tag, remark or
  `rmk` equivalent. `execution/order_manager.py` keys every fill on `OrderEvent.client_tag`
  (`:56` `_pending: dict[str, OrderRequest]  # client_tag -> request`, `:79`, `:85`).

**Why it blocks live mode:** with no order feed, fills are invisible between
`broker_refresh_seconds` (5s) reconciles, so `ExitManager` never arms — a live position would
carry no stop-loss, no target and no trailing stop in that window.

**Interfaces:** a persisted `client_tag <-> broker_order_id` map established at submit time (the
place-order response already returns the broker order id, and `record_new_order` already persists
the PENDING order with its tag before submitting — the anchor exists). The order-feed handler
then resolves `OrderData.order_id` back to the originating `client_tag`.

- [ ] **Step 1:** Write the failing test — an order-feed fill carrying only `order_id` is
      attributed to the right `OrderRequest` and arms the exit.
- [ ] **Step 2:** Run it. Expected: FAIL (no mapping exists; the fill is unattributable).
- [ ] **Step 3:** Implement the map + the `OrderFeedWebSocket` bridge. An unattributable fill must
      be reported loudly, never silently dropped — an unseen fill is an unmanaged position.
- [ ] **Step 4:** Run it. Expected: PASS.
- [ ] **Step 5:** Commit.

**Interaction with Task 9:** Task 9 blocks re-entry after an ambiguous submit until a reconcile
proves whether the order exists. A working order feed is the faster, more precise signal for
that, so Task 9 should not assume reconcile-only.

---

### Task 11: Assert option-chain coverage (silent incomplete data -> loud)

**Added 2026-11-18 after Task 6's re-review, which called this "the single highest-value
follow-up on this branch".** Gates live arming alongside Tasks 9 and 10.

**The defect (pre-existing, verified):** `src/algo_trading/feed/option_chain.py:172-182`
(`aggregate_oi`) sums over whatever `_quotes` happens to hold. A strike that never ticks
contributes **0 OI** to the CE-vs-PE ratio the OI strategy trades on — with no log, no count
check and no staleness. Nothing anywhere compares the expected chain-window size against the
tokens that have actually ticked, so incomplete coverage is invisible to the running system.

**Why this gates live:** it is not merely an observability gap. A missing strike silently biases
the aggregate the entry decision is made from, so the strategy can trade on a chain it believes
is complete and is not. It is also what makes every remaining subscription-loss path SILENT
rather than loud — including Task 6's accepted residual (a token the SDK rejects mid-reconnect
stays unsubscribed until the next ATM drift).

**Interfaces:** a coverage check comparing the expected window size (per `chain_rewindowed`) with
the count of distinct option tokens that have produced snapshots in the interval. Short coverage
must be reported loudly and must be visible to the strategy path, not only to logs.

- [ ] **Step 1:** Write the failing test — an aggregate computed over a window where N strikes
      never ticked is flagged as short-coverage rather than silently summing them as 0 OI.
- [ ] **Step 2:** Run it. Expected: FAIL (the aggregate is returned as if complete).
- [ ] **Step 3:** Implement. Decide, and record, whether short coverage should *block* an entry
      or merely annotate the decision — blocking is safer but can stall a session on one dead
      strike; annotating keeps trading but needs the operator to see it.
- [ ] **Step 4:** Run it. Expected: PASS.
- [ ] **Step 5:** Commit.
