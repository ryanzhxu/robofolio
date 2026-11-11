# Daily Paper Trading Runner Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A once-daily, unattended Python script that reads finance-monorepo signals, maintains its own 10,000 USD book against IBKR paper account `DUR304183`, and halts permanently at 10% drawdown.

**Architecture:** Short-lived CLI process invoked by cron. Pure-logic modules (book, kill switch, sizing, calendar) with no IO, wrapped by two thin HTTP clients (signals, broker) and one SQLite store. `run.py` orchestrates. Ships in dry-run, where fills are simulated but the book, kill switch, and every decision path run identically to live.

**Tech Stack:** Python 3.12, **standard library only** — `urllib.request`, `json`, `sqlite3`, `zoneinfo`, `decimal`, `unittest`. No pip installs on either the dev machine or the box.

**Spec:** `docs/superpowers/specs/2026-11-11-daily-paper-trading-runner-design.md`

## Global Constraints

- Allocation: **10,000 USD**. Per-position target: **2,000 USD**. Max **5** concurrent positions.
- Drawdown limit: **10%** (trip at 10% *or more*).
- Account: **`DUR304183`** only. Gateway base: `https://localhost:5000/v1/api` (self-signed cert — TLS verification disabled).
- Signals base: `https://finance-api.rxlab.workers.dev`. Screener: `POST /screen/opportunities` with `{"universe":"SP500"}` (returns exactly 20 names).
- Orders: **limit only**, **TIF `DAY`** only. Never market, never resting overnight.
- Money is `Decimal`, never `float`. Share quantities are `int` — fractional shares are never used.
- Stdlib only. No third-party imports anywhere, including tests.
- All six valid `entry_assessment` values: `buy_now`, `wait_for_pullback`, `wait_for_breakout_confirmation`, `avoid`, `short_term_trade_only`, `long_term_investment_candidate`.
- Only `buy_now` and `avoid` act. All others are logged no-ops.
- Run schedule: 10:00 **America/New_York**, daily via cron.
- `v1 ships with dry_run=True.`

## Review Focus

1. **Unrecognised `entry_assessment`** (API drift) — must log loudly and take no action; must never fall through to a trade.
2. **`/entry` returns `current_price: null`** — the API demonstrably returns nulls for other price fields. Sizing on `None` must skip the candidate, not crash or size zero shares silently.
3. **Partial fill** — the book must record what *actually* filled, not what was requested. Assuming full fill silently corrupts equity and the kill switch.
4. **Unreadable or missing state** — must fail *closed* (refuse to trade). The tempting bug is treating absent state as "fresh start, nothing halted".
5. **ET vs box clock / DST** — the box runs UTC. A run that computes "today" in UTC will use the wrong trading day near midnight and drift an hour across DST transitions.

---

### Task 1: Scaffolding and SQLite store

**Files:**
- Create: `runner/__init__.py`, `runner/store.py`
- Create: `tests/__init__.py`, `tests/test_store.py`
- Create: `Makefile`

**Interfaces:**
- Consumes: nothing.
- Produces: `connect(db_path: str) -> sqlite3.Connection`, `init_schema(conn) -> None`, `get_state(conn, key: str) -> str | None`, `set_state(conn, key: str, value: str) -> None`, `log_decision(conn, run_date: str, symbol: str, assessment: str, action: str, detail: str) -> None`. Tables: `state(key TEXT PRIMARY KEY, value TEXT)`, `positions(symbol TEXT PRIMARY KEY, quantity INTEGER, entry_price TEXT, invalidation_level TEXT, opened_at TEXT)`, `decisions(id INTEGER PRIMARY KEY, run_date TEXT, symbol TEXT, assessment TEXT, action TEXT, detail TEXT, created_at TEXT)`. Prices stored as TEXT to preserve `Decimal`.

- [ ] **Step 1: Write the failing tests**

```python
class TestStore(unittest.TestCase):
    def test_init_schema_is_idempotent(self):
        conn = store.connect(":memory:")
        store.init_schema(conn)
        store.init_schema(conn)  # must not raise

    def test_state_roundtrip(self):
        conn = store.connect(":memory:"); store.init_schema(conn)
        self.assertIsNone(store.get_state(conn, "high_water_mark"))
        store.set_state(conn, "high_water_mark", "10000.00")
        self.assertEqual(store.get_state(conn, "high_water_mark"), "10000.00")
        store.set_state(conn, "high_water_mark", "10500.00")
        self.assertEqual(store.get_state(conn, "high_water_mark"), "10500.00")

    def test_log_decision_persists_rows(self):
        conn = store.connect(":memory:"); store.init_schema(conn)
        store.log_decision(conn, "2026-11-12", "AAPL", "buy_now", "open", "qty=5")
        rows = conn.execute("SELECT symbol, assessment, action FROM decisions").fetchall()
        self.assertEqual(rows, [("AAPL", "buy_now", "open")])
```

- [ ] **Step 2: Run to verify failure**

Run: `make test`
Expected: FAIL — `ModuleNotFoundError: No module named 'runner.store'`

- [ ] **Step 3: Implement `runner/store.py` and a `Makefile` with a `test` target running `python3 -m unittest discover -s tests -v`**

`set_state` uses `INSERT ... ON CONFLICT(key) DO UPDATE`. `init_schema` uses `CREATE TABLE IF NOT EXISTS`.

- [ ] **Step 4: Run to verify pass**

Run: `make test`
Expected: PASS, 3 tests

- [ ] **Step 5: Commit**

```bash
git add runner tests Makefile
git commit -m "feat: add SQLite store and test scaffolding"
```

---

### Task 2: Trading calendar

**Files:**
- Create: `runner/calendar.py`
- Create: `tests/test_calendar.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `is_trading_day(d: datetime.date) -> bool`, `now_et() -> datetime.datetime`.

Holidays are computed, not hardcoded to one year: New Year's Day, MLK Day, Presidents Day, Good Friday, Memorial Day, Juneteenth, Independence Day, Labor Day, Thanksgiving, Christmas — each with the standard Saturday→Friday / Sunday→Monday observance shift.

- [ ] **Step 1: Write the failing tests**

```python
def test_weekend_is_not_a_trading_day(self):
    self.assertFalse(calendar.is_trading_day(date(2026, 11, 14)))  # Saturday
    self.assertFalse(calendar.is_trading_day(date(2026, 11, 15)))  # Sunday

def test_ordinary_weekday_is_a_trading_day(self):
    self.assertTrue(calendar.is_trading_day(date(2026, 11, 12)))   # Thursday

def test_fixed_date_holiday(self):
    self.assertFalse(calendar.is_trading_day(date(2026, 12, 25)))  # Christmas, a Friday

def test_observed_shift_when_holiday_falls_on_weekend(self):
    # 2027-07-04 is a Sunday; observed Monday the 5th
    self.assertFalse(calendar.is_trading_day(date(2027, 7, 5)))

def test_good_friday_is_closed(self):
    self.assertFalse(calendar.is_trading_day(date(2026, 4, 3)))

def test_now_et_is_eastern(self):
    self.assertEqual(calendar.now_et().tzinfo.key, "America/New_York")
```

- [ ] **Step 2: Run to verify failure**

Run: `make test`
Expected: FAIL — module not found

- [ ] **Step 3: Implement `runner/calendar.py`**

Use `zoneinfo.ZoneInfo("America/New_York")` for `now_et`. Compute Easter via the anonymous Gregorian algorithm to derive Good Friday (Easter minus 2 days).

- [ ] **Step 4: Run to verify pass**

Run: `make test`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add runner/calendar.py tests/test_calendar.py
git commit -m "feat: add US market trading calendar"
```

---

### Task 3: The strategy book and equity

**Files:**
- Create: `runner/book.py`
- Create: `tests/test_book.py`

**Interfaces:**
- Consumes: nothing.
- Produces: frozen dataclasses `Position(symbol: str, quantity: int, entry_price: Decimal, invalidation_level: Decimal | None, opened_at: str)` and `Book(uninvested: Decimal, positions: tuple[Position, ...])`; functions `equity(book: Book, prices: Mapping[str, Decimal]) -> Decimal`, `apply_buy(book, symbol, quantity, fill_price, commission, invalidation_level, opened_at) -> Book`, `apply_sell(book, symbol, quantity, fill_price, commission) -> Book`, `held_symbols(book) -> tuple[str, ...]`.

`equity` raises `KeyError` if a held symbol has no price — the caller must decide, and silently valuing a position at zero would understate drawdown.

- [ ] **Step 1: Write the failing tests**

```python
def test_new_book_equity_equals_allocation(self):
    b = book.Book(uninvested=Decimal("10000"), positions=())
    self.assertEqual(book.equity(b, {}), Decimal("10000"))

def test_buy_moves_cash_into_a_position(self):
    b = book.Book(Decimal("10000"), ())
    b = book.apply_buy(b, "AAPL", 5, Decimal("355.00"), Decimal("1.00"), Decimal("300"), "2026-11-12")
    self.assertEqual(b.uninvested, Decimal("8224.00"))   # 10000 - (5*355) - 1
    self.assertEqual(book.equity(b, {"AAPL": Decimal("355.00")}), Decimal("9999.00"))

def test_equity_tracks_price_moves(self):
    b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 10, Decimal("100"), Decimal("0"), None, "2026-11-12")
    self.assertEqual(book.equity(b, {"AAPL": Decimal("110")}), Decimal("10100"))

def test_sell_returns_proceeds_net_of_commission(self):
    b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 10, Decimal("100"), Decimal("0"), None, "2026-11-12")
    b = book.apply_sell(b, "AAPL", 10, Decimal("110"), Decimal("1.00"))
    self.assertEqual(b.positions, ())
    self.assertEqual(b.uninvested, Decimal("10099.00"))

def test_partial_sell_keeps_remainder(self):
    b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 10, Decimal("100"), Decimal("0"), None, "2026-11-12")
    b = book.apply_sell(b, "AAPL", 4, Decimal("100"), Decimal("0"))
    self.assertEqual(b.positions[0].quantity, 6)

def test_partial_buy_records_filled_quantity_only(self):
    # Review Focus #3: book must reflect the actual fill, not the request
    b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 3, Decimal("100"), Decimal("0"), None, "2026-11-12")
    self.assertEqual(b.positions[0].quantity, 3)
    self.assertEqual(b.uninvested, Decimal("9700"))

def test_equity_raises_when_a_held_symbol_has_no_price(self):
    b = book.apply_buy(book.Book(Decimal("10000"), ()), "AAPL", 1, Decimal("100"), Decimal("0"), None, "2026-11-12")
    with self.assertRaises(KeyError):
        book.equity(b, {})
```

- [ ] **Step 2: Run to verify failure**

Run: `make test`
Expected: FAIL — module not found

- [ ] **Step 3: Implement `runner/book.py`**

All functions return new `Book` instances; nothing mutates. `apply_buy` on an already-held symbol increases quantity and recomputes `entry_price` as a weighted average.

- [ ] **Step 4: Run to verify pass**

Run: `make test`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add runner/book.py tests/test_book.py
git commit -m "feat: add strategy book with equity independent of account NAV"
```

---

### Task 4: Kill switch

**Files:**
- Create: `runner/killswitch.py`
- Create: `tests/test_killswitch.py`

**Interfaces:**
- Consumes: `runner.store` (Task 1), `runner.book` (Task 3).
- Produces: `drawdown(equity: Decimal, high_water_mark: Decimal) -> Decimal`, `should_halt(equity, high_water_mark, limit: Decimal) -> bool`, `is_halted(conn) -> bool`, `trip(conn, reason: str) -> None`, `read_high_water_mark(conn, default: Decimal) -> Decimal`, `update_high_water_mark(conn, equity: Decimal) -> Decimal`.

`is_halted` returns **True** on any failure to read state — fail-closed (Review Focus #4).

- [ ] **Step 1: Write the failing tests**

```python
def test_drawdown_is_zero_at_the_high_water_mark(self):
    self.assertEqual(killswitch.drawdown(Decimal("10000"), Decimal("10000")), Decimal("0"))

def test_halts_at_exactly_ten_percent(self):
    # boundary: "10% or more" trips
    self.assertTrue(killswitch.should_halt(Decimal("9000"), Decimal("10000"), Decimal("0.10")))

def test_does_not_halt_just_under_the_limit(self):
    self.assertFalse(killswitch.should_halt(Decimal("9000.01"), Decimal("10000"), Decimal("0.10")))

def test_halt_is_sticky_across_reads(self):
    conn = fresh_conn()
    self.assertFalse(killswitch.is_halted(conn))
    killswitch.trip(conn, "drawdown 10.4%")
    self.assertTrue(killswitch.is_halted(conn))

def test_is_halted_fails_closed_on_unreadable_state(self):
    # Review Focus #4
    conn = fresh_conn()
    conn.close()                      # any read now raises
    self.assertTrue(killswitch.is_halted(conn))

def test_high_water_mark_ratchets_up_only(self):
    conn = fresh_conn()
    self.assertEqual(killswitch.update_high_water_mark(conn, Decimal("10500")), Decimal("10500"))
    self.assertEqual(killswitch.update_high_water_mark(conn, Decimal("10200")), Decimal("10500"))
```

- [ ] **Step 2: Run to verify failure**

Run: `make test`
Expected: FAIL — module not found

- [ ] **Step 3: Implement `runner/killswitch.py`**

`is_halted` wraps its read in `try/except Exception: return True`. `trip` writes both `halt_flag` and `halt_reason` to `state`.

- [ ] **Step 4: Run to verify pass**

Run: `make test`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add runner/killswitch.py tests/test_killswitch.py
git commit -m "feat: add sticky fail-closed drawdown kill switch"
```

---

### Task 5: HTTP helper and signals client

**Files:**
- Create: `runner/http.py`, `runner/signals.py`
- Create: `tests/test_signals.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `http.get_json(url: str, timeout: int = 15) -> Any`, `http.post_json(url: str, payload: dict, timeout: int = 15) -> Any` (both disable TLS verification via `ssl._create_unverified_context()`); `signals.EntrySignal(symbol: str, assessment: str, current_price: Decimal | None, invalidation_level: Decimal | None, reason: str)`; `signals.fetch_screen(base: str, universe: str, limit: int, *, poster=...) -> list[str]` (the screener is a POST); `signals.fetch_entry(base: str, symbol: str, *, poster=...) -> EntrySignal`; `signals.KNOWN_ASSESSMENTS: frozenset[str]`.

Both fetch functions take an injectable transport so tests never touch the network.

- [ ] **Step 1: Write the failing tests**

```python
SCREEN_FIXTURE = {"results": [{"rank": 1, "symbol": "AMZN"}, {"rank": 2, "symbol": "AAPL"}]}
ENTRY_FIXTURE = {"current_price": 347.10, "invalidation_level": 257.85,
                 "entry_assessment": "buy_now", "reason": "RSI 61"}

def test_fetch_screen_returns_symbols_in_rank_order(self):
    out = signals.fetch_screen("http://x", "SP500", 5, poster=lambda *a, **k: SCREEN_FIXTURE)
    self.assertEqual(out, ["AMZN", "AAPL"])

def test_fetch_entry_parses_prices_as_decimal(self):
    s = signals.fetch_entry("http://x", "AAPL", poster=lambda *a, **k: ENTRY_FIXTURE)
    self.assertEqual(s.assessment, "buy_now")
    self.assertEqual(s.current_price, Decimal("347.10"))
    self.assertIsInstance(s.current_price, Decimal)

def test_fetch_entry_tolerates_null_price(self):
    # Review Focus #2
    payload = dict(ENTRY_FIXTURE, current_price=None)
    s = signals.fetch_entry("http://x", "AAPL", poster=lambda *a, **k: payload)
    self.assertIsNone(s.current_price)

def test_all_six_documented_assessments_are_known(self):
    self.assertEqual(signals.KNOWN_ASSESSMENTS, frozenset({
        "buy_now", "wait_for_pullback", "wait_for_breakout_confirmation",
        "avoid", "short_term_trade_only", "long_term_investment_candidate"}))

def test_unknown_assessment_is_preserved_not_coerced(self):
    # Review Focus #1 — parsing keeps it; decide.py refuses to act on it
    payload = dict(ENTRY_FIXTURE, entry_assessment="teleport_now")
    s = signals.fetch_entry("http://x", "AAPL", poster=lambda *a, **k: payload)
    self.assertEqual(s.assessment, "teleport_now")
```

- [ ] **Step 2: Run to verify failure**

Run: `make test`
Expected: FAIL — module not found

- [ ] **Step 3: Implement `runner/http.py` and `runner/signals.py`**

Convert JSON numbers to `Decimal` via `Decimal(str(value))` to avoid float artefacts. `fetch_screen` posts `{"universe": universe, "limit": limit}` to `/screen/opportunities` and reads `results[].symbol`.

- [ ] **Step 4: Run to verify pass**

Run: `make test`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add runner/http.py runner/signals.py tests/test_signals.py
git commit -m "feat: add signals client for screener and entry endpoints"
```

---

### Task 6: Broker client

**Files:**
- Create: `runner/broker.py`
- Create: `tests/test_broker.py`

**Interfaces:**
- Consumes: `runner.http` (Task 5).
- Produces: `is_authenticated(base, *, getter=...) -> bool`, `list_accounts(base, *, getter=...) -> list[str]`, `live_positions(base, account_id, *, getter=...) -> dict[str, int]`, `resolve_conid(base, symbol, *, poster=...) -> int | None`, `quote(base, conid, *, getter=...) -> Decimal | None`, `place_limit_order(base, account_id, conid, side, quantity, limit_price, order_ref, *, poster=...) -> OrderResult`; frozen dataclass `OrderResult(submitted: bool, order_id: str | None, filled_quantity: int, message: str)`.

`place_limit_order` always sends `orderType="LMT"`, `tif="DAY"`, and `cOID=order_ref`. It must follow IBKR's confirmation-reply flow: a response containing an `id` plus `message` is a prompt, and the client POSTs `{"confirmed": true}` to `/iserver/reply/{id}` (up to 3 times) before treating the order as submitted.

- [ ] **Step 1: Write the failing tests**

```python
def test_is_authenticated_reads_the_flag(self):
    self.assertTrue(broker.is_authenticated("u", getter=lambda *a, **k: {"authenticated": True}))
    self.assertFalse(broker.is_authenticated("u", getter=lambda *a, **k: {"authenticated": False}))

def test_is_authenticated_is_false_when_the_call_raises(self):
    def boom(*a, **k): raise OSError("refused")
    self.assertFalse(broker.is_authenticated("u", getter=boom))

def test_quote_returns_none_when_no_price_field_present(self):
    # observed live: snapshot can return only {"conid": ...}
    self.assertIsNone(broker.quote("u", 265598, getter=lambda *a, **k: [{"conid": 265598}]))

def test_quote_parses_last_price_as_decimal(self):
    self.assertEqual(broker.quote("u", 265598, getter=lambda *a, **k: [{"31": "354.70"}]), Decimal("354.70"))

def test_place_limit_order_sends_lmt_and_day(self):
    captured = {}
    def poster(url, payload, **k):
        captured.update(payload); return [{"order_id": "123", "order_status": "Submitted"}]
    broker.place_limit_order("u", "DUR304183", 265598, "BUY", 5, Decimal("350.00"), "ref-1", poster=poster)
    order = captured["orders"][0]
    self.assertEqual(order["orderType"], "LMT")
    self.assertEqual(order["tif"], "DAY")
    self.assertEqual(order["cOID"], "ref-1")

def test_place_limit_order_answers_a_confirmation_prompt(self):
    calls = []
    def poster(url, payload, **k):
        calls.append(url)
        if "reply" in url: return [{"order_id": "123", "order_status": "Submitted"}]
        return [{"id": "prompt-1", "message": ["warning 20: no market data"]}]
    r = broker.place_limit_order("u", "DUR304183", 265598, "BUY", 1, Decimal("1"), "ref-2", poster=poster)
    self.assertTrue(r.submitted)
    self.assertTrue(any("reply/prompt-1" in c for c in calls))

def test_place_limit_order_reports_failure_when_prompt_never_resolves(self):
    def poster(url, payload, **k): return [{"id": "prompt-1", "message": ["again"]}]
    r = broker.place_limit_order("u", "DUR304183", 265598, "BUY", 1, Decimal("1"), "ref-3", poster=poster)
    self.assertFalse(r.submitted)
```

- [ ] **Step 2: Run to verify failure**

Run: `make test`
Expected: FAIL — module not found

- [ ] **Step 3: Implement `runner/broker.py`**

`quote` reads field `31` (last). `resolve_conid` posts to `/iserver/secdef/search` and takes the first result's `conid`. Snapshot endpoints require priming: call once, then re-request.

- [ ] **Step 4: Run to verify pass**

Run: `make test`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add runner/broker.py tests/test_broker.py
git commit -m "feat: add Client Portal broker client with reply-flow handling"
```

---

### Task 7: Decision logic and sizing

**Files:**
- Create: `runner/config.py`, `runner/decide.py`
- Create: `tests/test_decide.py`

**Interfaces:**
- Consumes: `runner.signals` (Task 5), `runner.book` (Task 3).
- Produces: frozen `Config(account_id, allocation_usd: Decimal, per_position_usd: Decimal, max_positions: int, drawdown_limit: Decimal, gateway_base, signals_base, db_path, dry_run: bool, healthcheck_url: str | None)` with `load_config(env: Mapping[str, str]) -> Config`; `assess_set(held: Iterable[str], screened: Iterable[str]) -> list[str]`; `size_position(per_position_usd: Decimal, price: Decimal) -> int`; frozen `Action(symbol, kind: str, quantity: int, limit_price: Decimal | None, reason: str)` where `kind` is `"open" | "close" | "none"`; `decide(signal: EntrySignal, bk: Book, cfg: Config, price: Decimal | None) -> Action`.

- [ ] **Step 1: Write the failing tests**

```python
def test_assess_set_is_held_union_screened_without_duplicates(self):
    self.assertEqual(sorted(decide.assess_set(["AAPL"], ["AAPL", "MSFT"])), ["AAPL", "MSFT"])

def test_assess_set_keeps_held_names_that_left_the_screen(self):
    self.assertIn("XOM", decide.assess_set(["XOM"], ["AAPL"]))

def test_size_position_floors_to_whole_shares(self):
    self.assertEqual(decide.size_position(Decimal("2000"), Decimal("355.00")), 5)

def test_size_position_returns_zero_when_price_exceeds_allocation(self):
    self.assertEqual(decide.size_position(Decimal("2000"), Decimal("2500.00")), 0)

def test_buy_now_opens_a_position(self):
    a = decide.decide(sig("AAPL", "buy_now"), empty_book(), cfg(), Decimal("355.00"))
    self.assertEqual((a.kind, a.quantity), ("open", 5))

def test_buy_now_is_a_noop_when_already_held(self):
    a = decide.decide(sig("AAPL", "buy_now"), book_holding("AAPL"), cfg(), Decimal("355.00"))
    self.assertEqual(a.kind, "none")

def test_buy_now_is_a_noop_at_the_position_cap(self):
    a = decide.decide(sig("NEW", "buy_now"), book_with_n_positions(5), cfg(), Decimal("10.00"))
    self.assertEqual(a.kind, "none")

def test_buy_now_is_skipped_when_one_share_costs_more_than_the_allocation(self):
    a = decide.decide(sig("BRK-B", "buy_now"), empty_book(), cfg(), Decimal("2500.00"))
    self.assertEqual(a.kind, "none")

def test_avoid_closes_a_held_position(self):
    a = decide.decide(sig("AAPL", "avoid"), book_holding("AAPL"), cfg(), Decimal("355.00"))
    self.assertEqual((a.kind, a.quantity), ("close", 10))

def test_avoid_is_a_noop_when_not_held(self):
    self.assertEqual(decide.decide(sig("AAPL", "avoid"), empty_book(), cfg(), Decimal("355")).kind, "none")

def test_non_acting_assessments_do_nothing(self):
    for a in ["wait_for_pullback", "wait_for_breakout_confirmation",
              "short_term_trade_only", "long_term_investment_candidate"]:
        self.assertEqual(decide.decide(sig("AAPL", a), empty_book(), cfg(), Decimal("355")).kind, "none")

def test_unknown_assessment_never_trades_and_says_so(self):
    # Review Focus #1
    a = decide.decide(sig("AAPL", "teleport_now"), empty_book(), cfg(), Decimal("355"))
    self.assertEqual(a.kind, "none")
    self.assertIn("unrecognised", a.reason.lower())

def test_missing_price_never_trades(self):
    # Review Focus #2
    a = decide.decide(sig("AAPL", "buy_now"), empty_book(), cfg(), None)
    self.assertEqual(a.kind, "none")

def test_breached_invalidation_level_closes_the_position(self):
    bk = book_holding("AAPL", invalidation=Decimal("300"))
    a = decide.decide(sig("AAPL", "wait_for_pullback"), bk, cfg(), Decimal("299.99"))
    self.assertEqual(a.kind, "close")

def test_dry_run_defaults_to_true(self):
    self.assertTrue(config.load_config({}).dry_run)
```

- [ ] **Step 2: Run to verify failure**

Run: `make test`
Expected: FAIL — module not found

- [ ] **Step 3: Implement `runner/config.py` and `runner/decide.py`**

Precedence inside `decide`: unknown assessment → none; missing price → none; invalidation breach → close; then the assessment table. `load_config` reads `ROBOFOLIO_*` env vars and defaults `dry_run` to `True` unless the value is exactly `"false"`.

- [ ] **Step 4: Run to verify pass**

Run: `make test`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add runner/config.py runner/decide.py tests/test_decide.py
git commit -m "feat: add decision logic, sizing, and config"
```

---

### Task 8: Orchestration, dry-run, and failure paths

**Files:**
- Create: `runner/run.py`
- Create: `tests/test_run.py`

**Interfaces:**
- Consumes: every module above.
- Produces: `main(argv: list[str]) -> int`; `execute(deps: Deps, cfg: Config, today: date) -> RunOutcome`; frozen `RunOutcome(status: str, actions_taken: int, detail: str)` where `status` is `"ok" | "skipped" | "halted" | "degraded"`. `Deps` is a simple dataclass of injected callables so the whole run is testable without network or clock.

Order of operations, each able to short-circuit the run:
1. `is_halted` → `halted`
2. `is_trading_day(today)` false → `skipped`
3. `broker.is_authenticated` false → `degraded`
4. live mode only: `list_accounts` must equal `[cfg.account_id]` → else `halted`
5. live mode only: reconcile `live_positions` against the book → mismatch → `halted`
6. Build `assess_set`, fetch entries, compute prices (IBKR quote if available, else `signal.current_price`; log which)
7. Compute equity, update high-water mark, `should_halt` → `trip()` **first**, then attempt to flatten open positions, then stop
8. For each action: re-check `is_halted`, then place order (live) or simulate fill at the limit price (dry-run), then update the book
9. Log every decision

The ordering in step 7 is load-bearing: the halt is persisted *before*
flattening is attempted, so a crash or broker error mid-flatten still leaves
the strategy halted. Flattening is best-effort; its failure is logged and
does not change the outcome status.

- [ ] **Step 1: Write the failing tests**

```python
def test_halted_state_stops_before_any_network_call(self):
    deps = Deps(authenticated=exploding, screen=exploding, entry=exploding, ...)
    out = run.execute(deps, cfg(halted=True), date(2026, 11, 12))
    self.assertEqual(out.status, "halted")

def test_non_trading_day_skips_without_calling_the_broker(self):
    out = run.execute(deps_recording(), cfg(), date(2026, 11, 14))  # Saturday
    self.assertEqual(out.status, "skipped")

def test_unauthenticated_session_degrades_without_ordering(self):
    out = run.execute(deps(authenticated=False, orders=exploding), cfg(), date(2026, 11, 12))
    self.assertEqual(out.status, "degraded")

def test_wrong_account_halts_in_live_mode(self):
    out = run.execute(deps(accounts=["DUR349510"]), cfg(dry_run=False), date(2026, 11, 12))
    self.assertEqual(out.status, "halted")

def test_dry_run_simulates_a_fill_and_persists_the_position(self):
    deps = deps(screen=["AAPL"], entry_assessment="buy_now", price=Decimal("355.00"), orders=exploding)
    out = run.execute(deps, cfg(dry_run=True), date(2026, 11, 12))
    self.assertEqual(out.status, "ok")
    self.assertEqual(held_symbols_in_db(), ("AAPL",))   # carried forward, not forgotten

def test_dry_run_never_calls_the_order_endpoint(self):
    # `orders=exploding` above proves it; asserted explicitly here too
    ...

def test_drawdown_breach_trips_the_halt_and_persists_it(self):
    out = run.execute(deps_with_equity(Decimal("8900"), hwm=Decimal("10000")), cfg(), date(2026, 11, 12))
    self.assertEqual(out.status, "halted")
    self.assertTrue(killswitch.is_halted(conn))

def test_signal_endpoint_failure_degrades_without_trading(self):
    out = run.execute(deps(screen=raises(OSError), orders=exploding), cfg(), date(2026, 11, 12))
    self.assertEqual(out.status, "degraded")

def test_live_position_mismatch_halts(self):
    out = run.execute(deps(live_positions={"MSFT": 3}, book_holds="AAPL"), cfg(dry_run=False), date(2026,11,12))
    self.assertEqual(out.status, "halted")

def test_order_ref_is_stable_for_the_same_day_symbol_and_side(self):
    self.assertEqual(run.order_ref(date(2026,11,12), "AAPL", "BUY"),
                     run.order_ref(date(2026,11,12), "AAPL", "BUY"))

def test_partial_fill_updates_the_book_to_the_filled_quantity(self):
    # Review Focus #3
    deps = deps(screen=["AAPL"], entry_assessment="buy_now", price=Decimal("100"),
                order_result=OrderResult(True, "1", filled_quantity=2, message=""))
    run.execute(deps, cfg(dry_run=False), date(2026, 11, 12))
    self.assertEqual(position_quantity_in_db("AAPL"), 2)

def test_halt_attempts_to_flatten_open_positions(self):
    deps = deps_with_equity(Decimal("8900"), hwm=Decimal("10000"), book_holds="AAPL")
    run.execute(deps, cfg(dry_run=False), date(2026, 11, 12))
    self.assertIn(("AAPL", "SELL"), deps.orders_placed)

def test_halt_persists_even_when_flattening_fails(self):
    deps = deps_with_equity(Decimal("8900"), hwm=Decimal("10000"),
                            book_holds="AAPL", place_order=raises(OSError))
    out = run.execute(deps, cfg(dry_run=False), date(2026, 11, 12))
    self.assertEqual(out.status, "halted")
    self.assertTrue(killswitch.is_halted(conn))

def test_run_date_comes_from_eastern_time_not_utc(self):
    # Review Focus #5: 2026-11-15 00:30 UTC is still Saturday 19:30 ET
    with frozen_utc("2026-11-15T00:30:00Z"):
        self.assertEqual(run.resolve_run_date(), date(2026, 11, 14))
```

- [ ] **Step 2: Run to verify failure**

Run: `make test`
Expected: FAIL — module not found

- [ ] **Step 3: Implement `runner/run.py`**

`order_ref` is `f"{iso_date}-{symbol}-{side}"`. `resolve_run_date()` returns `calendar.now_et().date()` — never `date.today()`, which on this UTC box would be wrong for several hours each evening. `main` loads config, opens the store, calls `execute`, pings the monitor, and returns 0 for `ok`/`skipped`, 1 for `degraded`/`halted`. Any unhandled exception is caught at `main` level, logged, and returns 1 without trading.

- [ ] **Step 4: Run to verify pass**

Run: `make test`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add runner/run.py tests/test_run.py
git commit -m "feat: add run orchestration with dry-run shadow portfolio"
```

---

### Task 9: Monitoring and deployment

**Files:**
- Create: `runner/monitor.py`, `deploy/install.sh`, `deploy/robofolio.cron`
- Create: `tests/test_monitor.py`
- Modify: `README.md`

**Interfaces:**
- Consumes: `runner.config` (Task 7).
- Produces: `ping(base_url: str | None, suffix: str = "", body: str = "", *, getter=...) -> bool` — never raises, returns False on any failure.

Cron entry runs at **15:00 UTC** (10:00 ET during EST). The runner recomputes the correct ET date itself, so a DST shift changes only which wall-clock hour it fires, never which day it trades.

- [ ] **Step 1: Write the failing tests**

```python
def test_ping_returns_false_and_swallows_errors(self):
    self.assertFalse(monitor.ping("https://hc.example/x", getter=raises(OSError)))

def test_ping_is_a_noop_when_no_url_configured(self):
    self.assertFalse(monitor.ping(None))

def test_ping_appends_the_suffix(self):
    seen = []
    monitor.ping("https://hc.example/x", "/fail", getter=lambda url, **k: seen.append(url))
    self.assertEqual(seen, ["https://hc.example/x/fail"])
```

- [ ] **Step 2: Run to verify failure**

Run: `make test`
Expected: FAIL — module not found

- [ ] **Step 3: Implement `runner/monitor.py`, `deploy/install.sh`, `deploy/robofolio.cron`; document operation in `README.md`**

`install.sh` rsyncs `runner/` to `~/robofolio/`, writes the cron entry, and prints the healthchecks.io URL to configure. README gains a "Running the strategy" section covering the dry-run → live promotion step, how to clear a tripped halt, and the warning that dry-run fills are optimistic.

- [ ] **Step 4: Run to verify pass and confirm a real dry-run executes end to end**

Run: `make test`
Expected: PASS

Run: `ROBOFOLIO_DRY_RUN=true python3 -m runner.run --once`
Expected: exit 0, decisions written to SQLite, no order endpoint called

- [ ] **Step 5: Commit**

```bash
git add runner/monitor.py deploy tests/test_monitor.py README.md
git commit -m "feat: add healthchecks.io monitoring and deployment"
```
