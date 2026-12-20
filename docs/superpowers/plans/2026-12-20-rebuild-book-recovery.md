# Rebuild-Book Recovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `tools/rebuild_book.py` able to actually repair the halted
quant book, which it currently cannot do for three independent reasons.

**Architecture:** Keep the tool's existing seams — `arm_executions`,
`replay_cash`, `entry_prices`, `arm_positions` all consume a
`dict[ref, broker.Fill]` and stay untouched. Add a second *source* of that
dict, read from the local `fills` table, used when the broker reports no
executions. Replace the unconditional signals-service stop lookup with the
stop rule the book being rebuilt actually uses. Ship the tool to the box.

**Tech Stack:** Python 3.12, standard library only, `sqlite3`, `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-19-four-arm-comparison-design.md`
(the multi-arm context this tool must respect) plus the incident below,
which is the thing being repaired.

## The incident this exists to fix

Measured on the live quant box, 2026-12-20:

- `quant.db` is halted. Its halt reason says **the book was not
  persisted**, so the `positions` table still holds the pre-trade state
  from 2026-12-02 while the broker holds what executed on 2026-12-14.
- Book 20 positions, broker 21. Two overlap (`AMAT` 15, `TSLA` 14), 18 are
  book-only (sold, unrecorded), 19 are broker-only (bought, unrecorded).
- **`broker.trades` returns 0 rows.** IBKR's trade window does not reach
  2026-12-14, so `main()` exits at "the broker reports no executions;
  refusing to rebuild from nothing" — correct, and a dead end.
- The local `fills` table holds **all 38 rows** for that session: 19 sells,
  19 buys, 34 with real broker prices and 4 `limit_fallback`.
- Three sells recorded `quantity 0`, which in this codebase means
  *unknown*, not *zero filled*. `SWKS` and `PNR` are gone from the account
  so they did sell; **`AMAT` is still held at 15, so its sell never
  filled.**
- `tools/` is not synced to the box by `deploy/install.sh`, and the tool
  needs the localhost gateway, so it has never been runnable where
  recovery happens.

## Global Constraints

- `runner/` is **stdlib-only**, Python 3.12. `tools/` imports from
  `runner/` and inherits that.
- **Verify on Python 3.12**: `python3.12 -m unittest discover -s tests`.
  The dev machine runs 3.15, where PEP 649 hides a class of import-time
  error that reached `main` once.
- **Dry run stays the default.** `--apply` writes, after a backup. Nothing
  in this plan changes that.
- **A quantity of 0 or None on a recorded fill means *unknown*, never
  *zero filled*.** Treating it as zero is the bug that emptied the book in
  #22.
- **`fill_source` first, always.** `limit_fallback` means the broker
  reported no execution and the limit was recorded instead. A limit is a
  worst case, not a price paid.
- The tool **never writes to a peer book** and refuses to rebuild when a
  peer book exists but cannot be read.
- The codebase explains *why* in comments, not *what*.

## Review Focus

1. **An unknown-quantity SELL whose symbol is no longer at the broker.**
   `SWKS` and `PNR` in this incident. Must resolve to a full close at the
   book's held quantity, or replayed cash is understated by roughly $9,800
   on this very repair. Pinned in Task 1.
2. **An unknown-quantity SELL whose symbol is still at the broker.**
   `AMAT`. Must be dropped entirely, or the rebuilt book sheds a position
   the account actually holds and the next run halts again. Pinned in
   Task 1.
3. **A `limit_fallback` row replayed as if it were a paid price.** Must be
   counted and reported in the output, so an operator reading the proposal
   knows which numbers are worst-case rather than actual. Pinned in Task 1.
4. **An unrecognised `ROBOFOLIO_BOOK`.** Must refuse to rebuild rather
   than defaulting to a stop rule. A wrong stop on an unattended book is
   silent until it fires or fails to. Pinned in Task 2.
5. **Both sources empty.** No broker trades *and* no local fills must
   still refuse, exactly as today. Pinned in Task 1.

---

## File Structure

| File | Responsibility |
|---|---|
| `tools/rebuild_book.py` (modify) | a local-fills execution source; the book's own stop rule |
| `deploy/install.sh` (modify) | sync `tools/` to the box |
| `tests/test_rebuild_book.py` (modify) | tests for both behaviours |
| `HANDOFF.md` (modify) | record that the tool was never on the box, and the incident |

---

### Task 1: Rebuild from the local fills table

**Files:**
- Modify: `tools/rebuild_book.py`
- Test: `tests/test_rebuild_book.py`

**Interfaces:**
- Consumes: `broker.Fill(quantity: Decimal, price: Decimal, commission: Decimal)`;
  the `fills` table's columns `run_date, symbol, side, ref, limit_price,
  fill_price, fill_source, quantity, commission`.
- Produces:
  - `store_executions(conn, held_before: dict[str, int], account: dict[str, int]) -> tuple[dict[str, broker.Fill], int]`
    — `(executions keyed by ref, count of limit_fallback rows)`. Same dict
    shape `broker.fills_by_ref` returns, so `arm_executions`,
    `replay_cash` and `entry_prices` consume it unchanged.
  - `resolve_unknown_sell(symbol, held_before, account) -> int` — the
    quantity a sell actually filled when the recorded quantity is unknown.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_sell_of_unknown_quantity_resolves_to_the_whole_holding_when_gone(self):
    """SWKS: book held 63, broker holds none, so it fully sold."""
    self.assertEqual(rebuild_book.resolve_unknown_sell("SWKS", {"SWKS": 63}, {}), 63)

def test_a_sell_of_unknown_quantity_resolves_to_zero_when_still_held(self):
    """AMAT: book held 15, broker still holds 15, so the sell never filled."""
    self.assertEqual(
        rebuild_book.resolve_unknown_sell("AMAT", {"AMAT": 15}, {"AMAT": 15}), 0
    )

def test_a_partially_filled_unknown_sell_resolves_to_the_difference(self):
    self.assertEqual(
        rebuild_book.resolve_unknown_sell("PNR", {"PNR": 71}, {"PNR": 20}), 51
    )

def test_an_unfilled_unknown_sell_is_dropped_from_the_executions(self):
    """A zero-quantity sell must not reach replay_cash, which would credit
    nothing and leave the position unpriced."""
    execs, _ = rebuild_book.store_executions(
        self.conn_with_fills([("AMAT", "SELL", 0, "306.84", "broker")]),
        {"AMAT": 15}, {"AMAT": 15},
    )
    self.assertEqual(execs, {})

def test_limit_fallback_rows_are_counted_and_still_replayed(self):
    execs, fallbacks = rebuild_book.store_executions(
        self.conn_with_fills([("SHAK", "BUY", 73, "67.57488", "limit_fallback")]),
        {}, {"SHAK": 73},
    )
    self.assertEqual(fallbacks, 1)
    self.assertEqual(len(execs), 1)

def test_no_broker_trades_and_no_local_fills_still_refuses(self):
    """Both sources empty must exit non-zero, as today."""
    execs, fallbacks = rebuild_book.store_executions(
        self.conn_with_fills([]), {}, {}
    )
    self.assertEqual((execs, fallbacks), ({}, 0))
    # main() turns that into the existing non-zero exit; assert the message
    # still names "refusing to rebuild from nothing".
```

`conn_with_fills(rows)` is a new helper on the test case: an in-memory
database with `store.init_schema` applied and one `fills` row per tuple of
`(symbol, side, quantity, fill_price, fill_source)`.

- [ ] **Step 2: Run them to verify they fail**

Run: `python3.12 -m unittest tests.test_rebuild_book -v`
Expected: FAIL — `module 'tools.rebuild_book' has no attribute 'store_executions'`.

- [ ] **Step 3: Implement both functions and wire the fallback into `main`**

`main` keeps the broker as the preferred source: it is authoritative for
price and commission. When `broker.fills_by_ref(trades)` is empty, read the
local table instead, and **print which source was used and how many rows
were `limit_fallback`** — an operator approving an `--apply` needs to know
whether the prices in front of them were paid or merely bid.

`held_before` is the book's current `positions` table, which in a
not-persisted halt is exactly the pre-trade state the unknown-quantity
sells have to be differenced against.

- [ ] **Step 4: Run the full suite on 3.12**

Run: `python3.12 -m unittest discover -s tests`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add tools/rebuild_book.py tests/test_rebuild_book.py
git commit -m "fix: rebuild the book from our own fills when the broker's trade window has closed"
```

---

### Task 2: Use the book's own stop rule

**Files:**
- Modify: `tools/rebuild_book.py` (`fetch_invalidation` and its caller)
- Test: `tests/test_rebuild_book.py`

**Interfaces:**
- Consumes: `Config.book`, `Config.quant_stop` (`Decimal`, default
  `0.15`), `Config.signals_base`.
- Produces: `invalidation_for(book: str, symbol: str, entry_price: Decimal, cfg, *, fetcher=fetch_invalidation) -> Decimal | None`,
  raising `ValueError` for a book whose stop rule is unknown.

Today `tools/rebuild_book.py:252` calls the signals service for every book.
The quant book's stop is `entry_price * (1 - quant_stop)` — a pure function
of the entry price — and that service fails on roughly 29% of names, so a
quant rebuild would come back with foreign stops on some positions and
**no stop at all** on others.

- [ ] **Step 1: Write the failing tests**

There is no `config_with` helper in this test file — it has `fill()` and
`trade()` only. Build the configs with `load_config({...})`, the way
`tests/test_decide.py::TestLoadConfig` already does, rather than adding a
parallel helper.

`invalidation_for` takes an injected `fetcher` defaulting to the module's
`fetch_invalidation`, so the service can be stubbed without a network
call — the same injection shape the rest of this codebase uses.

```python
def test_the_quant_book_derives_its_stop_from_the_entry_price(self):
    cfg = load_config({"ROBOFOLIO_BOOK": "quant", "ROBOFOLIO_QUANT_STOP": "0.15"})
    self.assertEqual(
        rebuild_book.invalidation_for("quant", "AMAT", Decimal("328.87"), cfg),
        Decimal("328.87") * Decimal("0.85"),
    )

def test_the_quant_book_never_calls_the_signals_service(self):
    """The service fails on ~29% of names; a price-derived stop cannot."""
    def explode(*_args, **_kwargs):
        raise AssertionError("the signals service must not be called for quant")
    cfg = load_config({"ROBOFOLIO_BOOK": "quant"})
    rebuild_book.invalidation_for(
        "quant", "AMAT", Decimal("328.87"), cfg, fetcher=explode
    )

def test_the_signal_book_still_fetches_from_the_service(self):
    cfg = load_config({"ROBOFOLIO_BOOK": "signal"})
    level = rebuild_book.invalidation_for(
        "signal", "AAPL", Decimal("100"), cfg,
        fetcher=lambda base, symbol: Decimal("82.50"),
    )
    self.assertEqual(level, Decimal("82.50"))

def test_an_unknown_book_refuses_rather_than_guessing(self):
    cfg = load_config({"ROBOFOLIO_BOOK": "experiment"})
    with self.assertRaises(ValueError):
        rebuild_book.invalidation_for("experiment", "AAPL", Decimal("100"), cfg)
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python3.12 -m unittest tests.test_rebuild_book -v`
Expected: FAIL — `no attribute 'invalidation_for'`.

- [ ] **Step 3: Implement `invalidation_for` and call it from `main`**

Two rules exist today and the mapping is explicit, not inferred: `quant`
derives from the entry price; `signal` and the empty book name fetch from
the service through the existing retry. Any other value raises — including
`trend`, which will need its own case (the band is its exit and it holds
no per-position stop) and does not exist yet.

- [ ] **Step 4: Run the full suite on 3.12**

Run: `python3.12 -m unittest discover -s tests`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add tools/rebuild_book.py tests/test_rebuild_book.py
git commit -m "fix: rebuild a book with the stop rule that book actually uses"
```

---

### Task 3: Ship the recovery tool to the box

**Files:**
- Modify: `deploy/install.sh`, `HANDOFF.md`

**Interfaces:**
- Consumes: nothing. Produces: `~/robofolio/tools/` on both boxes.

`install.sh` syncs `runner/`, `research/data/` and `deploy/`. The recovery
tool needs the IBKR gateway, which listens on each box's localhost, so the
box is the only place it can run — and it has never been there.

- [ ] **Step 1: Add `tools/` to the rsync set**

Follow the existing three blocks exactly: `ssh mkdir -p`, then `rsync -av`
with the `__pycache__`/`*.pyc` excludes. `tools/` is code, so it takes the
same excludes `runner/` and `deploy/` do, not `research/data/`'s bare copy.

- [ ] **Step 2: Record the gap in HANDOFF.md**

Two facts, in "Operating it" and "Where we left off": the recovery tool was
never deployed, and `broker.trades` returned 0 rows six days after the
session being recovered — so the local `fills` table, not the broker, is
what a late recovery reads.

- [ ] **Step 3: Verify the sync reaches the box**

```bash
./deploy/install.sh ubuntu@192.18.155.102 robofolio-quant.cron
ssh ubuntu@192.18.155.102 'ls ~/robofolio/tools/'
```

Expected: `rebuild_book.py` present. The cron file argument is not optional
— `install.sh` reads the block markers back out of the file it is given.

- [ ] **Step 4: Commit**

```bash
git add deploy/install.sh HANDOFF.md
git commit -m "fix: deploy the recovery tool to the box it has to run on"
```

---

## After the plan: the repair itself

Not a task, because it is an operational decision rather than a change.
Once the three tasks land and deploy:

1. Dry-run on the box: `python3 tools/rebuild_book.py`, with the output
   read by a human — including which execution source was used and how many
   `limit_fallback` prices are in it.
2. Only then `--apply`, which backs the database up first.
3. Clear the halt flag by hand. There is no programmatic un-halt, by
   design, and this plan does not add one.
4. Expect `AMAT` to sell on the first unhalted run: it was opened
   2026-12-02 and its sell never filled, so it is already past
   `quant_hold_days`. That is correct behaviour, not a regression.
