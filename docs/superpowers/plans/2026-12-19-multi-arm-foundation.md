# Multi-Arm Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let two strategy arms share one IBKR account without either one
corrupting the other's book, its fill attribution, or its kill switch.

**Architecture:** Each arm keeps its own SQLite book, as it does today.
What changes is that an arm now knows its box-mates: it reads their
position tables read-only, reconciles the *sum* of all arms' books
against the single quantity per symbol the broker reports, and tags its
orders with its own name so two arms buying the same symbol on the same
day no longer emit identical client order ids. No arm ever writes to
another arm's database.

**Tech Stack:** Python 3.12, standard library only (`runner/` has no
third-party dependencies and no virtualenv on the box), `sqlite3`,
`unittest`.

**Spec:** `docs/superpowers/specs/2026-12-19-four-arm-comparison-design.md`

## Global Constraints

- `runner/` is **stdlib-only**, Python 3.12. No new dependencies.
- **Verify on Python 3.12 before trusting a green local suite.** The dev
  machine runs 3.15, where PEP 649 defers annotation evaluation and hides
  a class of import-time error that already reached `main` once:
  `python3.12 -m unittest discover -s tests`.
- **Nothing in `runner/supervise.py` may place an order, write a book,
  set state, or clear a halt.** `tests/test_supervise.py` asserts this
  structurally by reading the file.
- **No arm writes to another arm's database.** Peer books are opened
  `mode=ro` through a SQLite URI, so this is enforced by the connection,
  not by convention.
- A reconciliation failure reports `status="halted"` and **does not** call
  `killswitch.trip`. It does not heal on its own, the next run re-detects
  it, and a human should fix the cause rather than also clear a flag.
- The existing arms keep their current **decisions and side effects** when
  `ROBOFOLIO_PEER_DB_PATHS` is unset.

  Amended 2026-12-19 after Task 3's review, which correctly found this and
  the mandated three-part halt detail cannot both hold literally: a
  single-arm mismatch now reads `... this arm believes {'AAPL': 5}, its
  peers believe {}`. The detail wins. What must not change is what the run
  *does* — which orders it places, whether it halts, whether it trips the
  sticky flag. `deploy/daily_digest.py` classifies these halts on the
  substring `"reconciliation failed"`, which is preserved, and nothing else
  reads that string.

## Review Focus

1. **A configured peer database that does not exist yet.** On the first
   deploy the box-mate has never run, so its file is absent. Missing must
   mean "no peer positions", not a halt — the alternative bricks both arms
   on day one. Pinned in Task 2.
2. **A peer database that exists but is locked or corrupt.** Must fail
   closed as a *halt*, not as an unhandled traceback that kills the run
   before the kill switch has marked the book. Pinned in Task 2.
3. **`ROBOFOLIO_PEER_DB_PATHS` containing the arm's own `db_path`.** A
   copy-paste error that double-counts the arm's own positions and halts
   every run forever, with a message that looks like a broker
   disagreement. Pinned in Task 4.
4. **Two arms on one account both with an empty `ROBOFOLIO_BOOK`.** Their
   order refs are byte-identical and `broker.fills_by_ref` cross-attributes
   the executions, silently corrupting both arms' cost data. Pinned in
   Task 4.
5. **One symbol held by two arms.** The believed quantity must be the
   *sum*, and the halt message must distinguish what this arm believes
   from what its peers do, or a human cannot act on it. Pinned in Task 3.

---

## File Structure

| File | Responsibility |
|---|---|
| `runner/config.py` (modify) | new `book`-aware fields: `peer_db_paths` |
| `runner/store.py` (modify) | `peer_positions` — read-only sum across peer books |
| `runner/run.py` (modify) | `order_ref` gains the arm; `_preflight` reconciles the sum |
| `runner/supervise.py` (modify) | hourly reconciliation and config checks become arm-aware |
| `deploy/install.sh`, `deploy/*.cron` (modify) | per-arm env file sourcing |
| `tests/test_store.py`, `tests/test_run.py`, `tests/test_supervise.py` | the tests for each of the above. `load_config` is already tested in `tests/test_run.py`; there is no `tests/test_config.py` and this plan does not add one |

---

### Task 1: Arm-scoped order refs

**Files:**
- Modify: `runner/run.py:154-157` (`order_ref`), and its five call sites at
  `runner/run.py:724, 847, 849, 871, 1058`
- Test: `tests/test_run.py`

**Interfaces:**
- Produces: `order_ref(run_date: datetime.date, symbol: str, side: str, book: str) -> str`.
  Returns `f"{date}-{book}-{symbol}-{side}"` when `book` is non-empty, and
  the current `f"{date}-{symbol}-{side}"` when it is empty.

- [ ] **Step 1: Write the failing tests**

```python
def test_order_ref_carries_the_arm_when_one_is_named(self):
    ref = run.order_ref(datetime.date(2026, 12, 19), "AAPL", "BUY", "value")
    self.assertEqual(ref, "2026-12-19-value-AAPL-BUY")

def test_order_ref_is_unchanged_when_no_arm_is_named(self):
    ref = run.order_ref(datetime.date(2026, 12, 19), "AAPL", "BUY", "")
    self.assertEqual(ref, "2026-12-19-AAPL-BUY")

def test_two_arms_buying_one_symbol_do_not_collide(self):
    day, sym = datetime.date(2026, 12, 19), "AAPL"
    self.assertNotEqual(
        run.order_ref(day, sym, "BUY", "quant"),
        run.order_ref(day, sym, "BUY", "value"),
    )

def test_every_order_ref_call_in_run_py_passes_a_book(self):
    """Structural, like test_supervise's. A missed call site makes the
    placement ref and the lookup ref disagree inside one run, which
    presents as a limit_fallback rather than as an error."""
    source = Path(run.__file__).read_text()
    calls = re.findall(r"order_ref\(([^)]*)\)", source)
    for call in calls:
        if call.startswith("run_date"):   # the definition itself
            continue
        self.assertIn("book", call, f"order_ref call without a book: {call}")
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python3.12 -m unittest tests.test_run -v`
Expected: FAIL — `order_ref()` takes 3 positional arguments but 4 were given.

- [ ] **Step 3: Add the `book` parameter and thread `cfg.book` through all five call sites**

The parameter is required, not defaulted. A default is what lets a call
site be missed, and the structural test above exists because missing one
is silent rather than loud.

- [ ] **Step 4: Run the full suite**

Run: `python3.12 -m unittest discover -s tests`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add runner/run.py tests/test_run.py
git commit -m "feat: order refs carry the arm that placed them"
```

---

### Task 2: Read peer books, read-only and fail-closed

**Files:**
- Modify: `runner/store.py`, `runner/config.py`
- Test: `tests/test_store.py`, `tests/test_run.py`

**Interfaces:**
- Consumes: `store.connect`, `store.init_schema`, the `positions` table.
- Produces:
  - `Config.peer_db_paths: tuple[str, ...]`, parsed from
    `ROBOFOLIO_PEER_DB_PATHS` as a comma-separated list, empty tuple when
    unset.
  - `store.peer_positions(paths: Iterable[str]) -> dict[str, int]` — the
    summed `{symbol: quantity}` across every peer book. A path that does
    not exist contributes nothing. A path that exists but cannot be read
    raises `sqlite3.Error`.

- [ ] **Step 1: Write the failing tests**

```python
def test_peer_positions_sums_the_same_symbol_across_books(self):
    a, b = self.write_book({"AAPL": 5, "MSFT": 3}), self.write_book({"AAPL": 7})
    self.assertEqual(store.peer_positions([a, b]), {"AAPL": 12, "MSFT": 3})

def test_a_peer_book_that_does_not_exist_yet_contributes_nothing(self):
    """First deploy: the box-mate has never run, so its file is absent."""
    a = self.write_book({"AAPL": 5})
    self.assertEqual(
        store.peer_positions([a, str(Path(self.tmp) / "never-ran.db")]),
        {"AAPL": 5},
    )

def test_an_unreadable_peer_book_raises_rather_than_returning_a_partial_sum(self):
    a = self.write_book({"AAPL": 5})
    corrupt = Path(self.tmp) / "corrupt.db"
    corrupt.write_bytes(b"this is not a database")
    with self.assertRaises(sqlite3.Error):
        store.peer_positions([a, str(corrupt)])

def test_peer_positions_cannot_write_to_a_peer_book(self):
    a = self.write_book({"AAPL": 5})
    store.peer_positions([a])
    with sqlite3.connect(f"file:{a}?mode=ro", uri=True) as ro:
        with self.assertRaises(sqlite3.OperationalError):
            ro.execute("DELETE FROM positions")

def test_zero_quantity_rows_are_dropped(self):
    """`broker.live_positions` filters q != 0; the believed side must match
    or every reconciliation compares different shapes."""
    a = self.write_book({"AAPL": 5, "DEAD": 0})
    self.assertEqual(store.peer_positions([a]), {"AAPL": 5})

def test_peer_db_paths_defaults_to_empty(self):
    self.assertEqual(load_config({}).peer_db_paths, ())

def test_peer_db_paths_splits_on_commas_and_strips(self):
    cfg = load_config({"ROBOFOLIO_PEER_DB_PATHS": "/a/x.db, /b/y.db"})
    self.assertEqual(cfg.peer_db_paths, ("/a/x.db", "/b/y.db"))
```

`write_book(positions)` is a new helper on the test case: creates a temp
database, runs `init_schema`, inserts the rows, returns the path.

- [ ] **Step 2: Run them to verify they fail**

Run: `python3.12 -m unittest tests.test_store tests.test_config -v`
Expected: FAIL — `module 'runner.store' has no attribute 'peer_positions'`.

- [ ] **Step 3: Implement `peer_positions` and `Config.peer_db_paths`**

Open each peer with `sqlite3.connect(f"file:{path}?mode=ro", uri=True)`.
That URI is the whole no-write guarantee, so it is not an implementation
detail to vary. Check existence with `os.path.exists` before connecting —
`mode=ro` on a missing file raises the same `OperationalError` a corrupt
file does, and the two must not be conflated.

- [ ] **Step 4: Run the full suite**

Run: `python3.12 -m unittest discover -s tests`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add runner/store.py runner/config.py tests/test_store.py tests/test_run.py
git commit -m "feat: read peer arms' books read-only, failing closed on an unreadable one"
```

---

### Task 3: Reconcile the sum of books against the account

**Files:**
- Modify: `runner/run.py:471-498` (`_preflight`)
- Test: `tests/test_run.py`

**Interfaces:**
- Consumes: `store.peer_positions`, `Config.peer_db_paths` from Task 2.
- Produces: no new signature. `_preflight` keeps
  `(deps, cfg, bk, today) -> RunOutcome | None`.

- [ ] **Step 1: Write the failing tests**

```python
def test_a_symbol_split_across_two_arms_reconciles_against_their_sum(self):
    """Own book holds 5 AAPL, peer holds 7, broker reports 12. Not a mismatch."""
    outcome = run._preflight(deps_reporting({"AAPL": 12}), cfg_with_peer, book_of({"AAPL": 5}), TODAY)
    self.assertIsNone(outcome)

def test_a_broker_quantity_short_of_the_sum_halts(self):
    outcome = run._preflight(deps_reporting({"AAPL": 9}), cfg_with_peer, book_of({"AAPL": 5}), TODAY)
    self.assertEqual(outcome.status, "halted")

def test_the_halt_message_separates_this_arm_from_its_peers(self):
    outcome = run._preflight(deps_reporting({"AAPL": 9}), cfg_with_peer, book_of({"AAPL": 5}), TODAY)
    self.assertIn("this arm", outcome.detail)
    self.assertIn("peer", outcome.detail)

def test_an_unreadable_peer_book_halts_rather_than_raising(self):
    """Fail closed, but as a halt -- a traceback here kills the run before
    the kill switch has marked the book."""
    outcome = run._preflight(deps_reporting({"AAPL": 5}), cfg_with_corrupt_peer, book_of({"AAPL": 5}), TODAY)
    self.assertEqual(outcome.status, "halted")

def test_reconciliation_still_does_not_trip_the_sticky_halt(self):
    run._preflight(deps_reporting({"AAPL": 9}), cfg_with_peer, book_of({"AAPL": 5}), TODAY)
    self.assertFalse(killswitch.is_halted(self.conn))

def test_behaviour_is_identical_with_no_peers_configured(self):
    outcome = run._preflight(deps_reporting({"AAPL": 5}), cfg_no_peers, book_of({"AAPL": 5}), TODAY)
    self.assertIsNone(outcome)
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python3.12 -m unittest tests.test_run -v`
Expected: FAIL — the split-symbol case halts, because `believed` is still
this arm's book alone.

- [ ] **Step 3: Sum the peer books into `believed` in `_preflight`**

Wrap the `peer_positions` call so a `sqlite3.Error` becomes a `_stop(...,
"halted", ...)` naming the unreadable path, rather than propagating. The
halt detail reports three things — what the broker holds, what this arm
believes, and what its peers believe — because a bare combined total tells
a human nothing about which arm to look at.

- [ ] **Step 4: Run the full suite on 3.12**

Run: `python3.12 -m unittest discover -s tests`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add runner/run.py tests/test_run.py
git commit -m "feat: reconcile the sum of all arms' books against the account"
```

---

### Task 4: Make the hourly supervisor arm-aware

**Files:**
- Modify: `runner/supervise.py:95-119` (`check_config`), `:153-171`
  (`check_reconciliation`), and `run_checks`'s wiring
- Test: `tests/test_supervise.py`

**Interfaces:**
- Consumes: `store.peer_positions`, `Config.peer_db_paths`.
- Produces: `check_reconciliation(book, live, peers)` — `peers` is the
  already-summed `dict[str, int]`, so the check stays a pure comparison and
  the supervisor's no-I/O-in-checks shape is preserved.

Without this the hourly check compares one arm's book to the whole
account and fails every hour from day one, putting `N CHECK(S) FAILED` in
the subject line of every digest.

- [ ] **Step 1: Write the failing tests**

```python
def test_reconciliation_passes_when_the_arms_sum_to_the_broker(self):
    check = supervise.check_reconciliation({"AAPL": 5}, {"AAPL": 12}, {"AAPL": 7})
    self.assertEqual(check.status, "ok")

def test_reconciliation_fails_when_the_sum_is_short(self):
    check = supervise.check_reconciliation({"AAPL": 5}, {"AAPL": 9}, {"AAPL": 7})
    self.assertEqual(check.status, "fail")

def test_config_rejects_an_arm_listing_its_own_database_as_a_peer(self):
    cfg = config_with(db_path="/x/quant.db", peer_db_paths=("/x/quant.db",), book="quant")
    check = supervise.check_config(cfg)
    self.assertEqual(check.status, "fail")
    self.assertIn("its own", check.detail)

def test_config_rejects_peers_configured_without_an_arm_name(self):
    """Two arms with an empty ROBOFOLIO_BOOK emit identical order refs and
    cross-attribute each other's fills."""
    cfg = config_with(db_path="/x/a.db", peer_db_paths=("/x/b.db",), book="")
    check = supervise.check_config(cfg)
    self.assertEqual(check.status, "fail")
    self.assertIn("ROBOFOLIO_BOOK", check.detail)

def test_the_supervisor_still_writes_nothing(self):
    """Already asserted structurally; re-run because this task touched it."""
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python3.12 -m unittest tests.test_supervise -v`
Expected: FAIL — `check_reconciliation()` takes 2 arguments but 3 were given.

- [ ] **Step 3: Add the `peers` argument and the two config guards; sum peers in `run_checks`**

`run_checks` is where the read happens, so the checks themselves stay
pure. An unreadable peer there becomes a `fail` Check named
`reconciliation`, not an exception — the supervisor's contract is to
report, and an abort at `load_config` already prints `supervise aborted`
with no per-check detail.

- [ ] **Step 4: Run the full suite on 3.12**

Run: `python3.12 -m unittest discover -s tests`
Expected: PASS, including the structural no-write assertion.

- [ ] **Step 5: Commit**

```bash
git add runner/supervise.py tests/test_supervise.py
git commit -m "feat: the supervisor reconciles arms against the account, and guards the new config"
```

---

### Task 5: Per-arm environment files on the boxes

**Files:**
- Modify: `deploy/install.sh`, `deploy/robofolio.cron`, `deploy/robofolio-quant.cron`
- Create: `deploy/env.arm.example`
- Modify: `README.md`, `HANDOFF.md`

**Interfaces:**
- Consumes: everything above.
- Produces: a cron entry shape of `. ~/.env && . ~/.env.<arm> && python3 -m
  runner.<entrypoint>`, where `~/.env` keeps the shared secrets and
  `~/.env.<arm>` carries only what distinguishes one arm — `ROBOFOLIO_BOOK`,
  `ROBOFOLIO_DB_PATH`, `ROBOFOLIO_PEER_DB_PATHS`, `ROBOFOLIO_ALLOCATION_USD`,
  `ROBOFOLIO_PER_POSITION_USD`, `ROBOFOLIO_MAX_POSITIONS`,
  `ROBOFOLIO_DRAWDOWN_LIMIT`.

- [ ] **Step 1: Update both cron files and `install.sh`**

Each box keeps its own marker lines — `install.sh` reads the markers back
out of the file it was given, which is what stops deploying one box from
deleting the other's crontab block. Do not unify them.

- [ ] **Step 2: Write `deploy/env.arm.example`**

Every variable above with a commented value, and a one-line note that
`ROBOFOLIO_PEER_DB_PATHS` must never list this arm's own `db_path` —
`check_config` now fails on that, and the example is where someone will
copy the mistake from.

- [ ] **Step 3: Verify on the quant box with throwaway paths**

```bash
ssh ubuntu@192.18.155.102 'cd ~/robofolio && set -a && . ~/.env && set +a && \
  ROBOFOLIO_DRY_RUN=true \
  ROBOFOLIO_DB_PATH=/tmp/arm-a.db \
  ROBOFOLIO_PEER_DB_PATHS=/tmp/arm-b.db \
  ROBOFOLIO_BOOK=throwaway \
  python3 -m runner.runquant --once'
```

**Throwaway `ROBOFOLIO_DB_PATH`, always.** A dry run *writes* a book, and
a hand-run dry run against the real path polluted the quant experiment
once already — that is what produced `quant.db.manualtest-20261120`.
Expected: the run reaches its normal degraded/ok exit, and `/tmp/arm-b.db`
is still absent, proving the missing-peer path (Review Focus 1) on the
real box rather than only in a test.

- [ ] **Step 4: Confirm the supervisor is clean under the new config**

```bash
ssh ubuntu@192.18.155.102 'cd ~/robofolio && set -a && . ~/.env && set +a && \
  ROBOFOLIO_DB_PATH=/tmp/arm-a.db ROBOFOLIO_PEER_DB_PATHS=/tmp/arm-b.db \
  ROBOFOLIO_BOOK=throwaway python3 -m runner.supervise; echo "exit=$?"'
```

Expected: `exit=0`, and no `reconciliation` FAIL.

- [ ] **Step 5: Commit**

```bash
git add deploy/ README.md HANDOFF.md
git commit -m "feat: each arm gets its own environment file on the box"
```

---

## Out of scope, and where it goes

This plan deliberately stops before any new arm exists. The three gates in
the design (`whatif` on TQQQ/QQQ, live SEC coverage from the box,
box-to-box SSH) run **before** the plans that depend on them are written,
because each can kill the thing it gates. The remaining subsystems get
their own plans once those results are in:

- `trend` — the first consumer of the peer machinery built here.
- `value`, including the monthly SEC fetch and its staleness guard.
- The collected scoreboard email and the signal box's dead-man channel.

And the whole sequence is still behind design step 1: the cash guard on
`fix/quant-entries-cash-guard` is unmerged and the quant book has been
halted since 2026-12-14.
