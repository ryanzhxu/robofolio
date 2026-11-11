# Daily paper trading runner — design

Date: 2026-11-11
Status: complete, pending approval

## Intent

Run the signal-based strategy unattended against its own paper account, once
per trading day, with no human in the loop. The point is to find out whether
finance-monorepo's deterministic entry signals produce something worth
trading, measured against a fixed notional capital, with a hard stop if it
goes badly.

This is an experiment, not a product. Its real output is evidence about
whether the signals work — not returns. A run that trades nothing and logs
why is a successful run.

The quant strategy is deliberately out of scope here. It gets its own
design once this one has produced evidence. The runner built here should be
reusable for it, but we are not designing for that yet.

## Goals

- One automated run per trading day, start to finish, with no human input.
- Every decision is reconstructable after the fact from logs alone: what was
  considered, what the signal said, what was decided, what happened.
- A 10% drawdown halts the strategy permanently until a human clears it.
- Runs on existing free-tier infrastructure with no new paid services.

## Non-goals

- Real money. Paper only. Going live is a separate decision with its own gate.
- The quant strategy.
- Intraday trading, reacting to live price moves, or any sub-daily cadence.
- LLM involvement anywhere in the decision path. Deliberately deferred.
- Optimising returns. v1 exists to produce evidence, not performance.

## Anti-goals

These would make the project a failure even if the code works:

- **Trading beyond its allocation.** The paper account holds 1,000,000 CAD.
  The strategy is allocated 10,000. If a bug lets it trade the account
  balance instead of its allocation, the experiment is void and the result
  tells us nothing.
- **A kill switch that does not fire.** If drawdown protection fails open —
  trades anyway when it cannot determine its own equity — the entire safety
  premise is gone.
- **Unexplainable trades.** A fill with no logged reason makes the experiment
  worthless, because we cannot tell a working signal from a lucky one.
- **Silent failure.** A runner that stops running and nobody notices produces
  a misleading track record full of invisible gaps.

## Constraints

**Infrastructure.** `autotrade-signal-ca` (40.233.110.191), Oracle Always
Free `VM.Standard.E2.1.Micro`: 2 vCPU burst, 954MB RAM, 45GB disk. IBeam
already holds ~500MB, leaving roughly 450MB. A background task was already
OOM-killed on this box once. The runner must be short-lived — start, work,
exit — not a daemon.

**Oracle reclamation.** Always Free instances may be reclaimed when CPU and
network both sit below 20% for 7 days. A once-daily short script does not
meaningfully change that exposure. Out of scope here, but the box may vanish
and the design should not assume permanence.

**No IBKR market data.** These paper accounts have no market-data
entitlement. Order previews return warning 20, "submitting an order without
having market data for this instrument." This is confirmed, not suspected.
Consequences:
  - Prices for decisions come from finance-monorepo, which has its own feed.
  - Limit prices must be derived from that feed, not from IBKR.
  - Position marks from IBKR may be stale or absent.
  - `NetLiquidation` does update and is usable (verified repeatedly).

**Fractional shares.** Available on `DUR304183` (signal). Not available on
`DUR349510` (quant) — confirmed by an explicit permission error. The sizing
logic must not assume fractional support, so it stays reusable for quant.

**Session.** IBeam maintains authentication and self-heals, verified over 11
days including an unattended re-auth with no 2FA prompt. The runner consumes
the session; it does not manage it.

## Accounts and capital

| | Value |
|---|---|
| Box | `autotrade-signal-ca` (40.233.110.191) |
| Paper username | `ryanzhxu8paper` |
| Paper account | `DUR304183` |
| Account balance | ~1,000,000 CAD (paper default, not the allocation) |
| **Strategy allocation** | **10,000 USD** |
| Kill switch | 10% drawdown from high-water mark |

**The strategy's book is denominated in USD.** Every instrument in the
screener universe is US-listed and quoted in USD, so keeping the book in USD
removes FX from the experiment's accounting entirely — no rate to source, no
conversion step in sizing, no drift between the budget's unit and the
price's unit.

The account's CAD base currency is therefore irrelevant to strategy
accounting. It is not irrelevant to *settlement*: `autoFx` is `false` on
these accounts, so IBKR may convert or borrow to fund USD purchases from a
CAD cash balance. That affects the account, not the strategy's measured
equity, but the builder should confirm the first live buy settles cleanly
rather than rejecting for want of USD cash.

The gap between account balance and allocation is the single most dangerous
thing in this design. The account has a hundred times the capital the
strategy is allowed to use, and nothing in IBKR enforces the difference. It
is enforced entirely by our own sizing logic.

### Measuring strategy equity

**The strategy tracks its own book. It must not derive equity from account
NAV.**

An earlier draft used `strategy_equity = 10_000 + (NAV_now - NAV_baseline)`,
reasoning that since the strategy is the only thing trading the account, NAV
movement is strategy P&L. That is wrong, and the observed data disproves it.
`NetLiquidation` on `DUR304183` moved across successive checks with **zero
positions held**:

```
1,000,044 → 1,000,388 → 1,000,547 → 1,000,763
```

That is roughly 700 of drift over about two weeks on an untouched account —
paper cash interest on the ~990,000 that is *not* allocated to the strategy,
plus FX revaluation. Against a 10,000 allocation, that drift is ~7%, against
a kill switch that trips at 10%. The unallocated balance would have
continuously lifted the high-water mark and masked real losses. That is
anti-goal #2 arriving through the front door.

The NAV-delta approach is only valid when account balance ≈ allocation. Here
it is 100x the allocation, so it is invalid.

Instead:

```
strategy_equity = uninvested_allocation + Σ(position_qty × current_price)
```

- `uninvested_allocation` starts at the allocation and is decremented by
  (fill cost + commission) on buys, incremented by proceeds on sells.
- `current_price` comes from the finance-monorepo feed, since IBKR market
  data is unavailable.
- Account NAV is never an input to the kill switch.

This is self-contained, immune to interest on the unallocated balance, and
unit-testable without a broker. It also makes the dry-run shadow portfolio
(below) nearly free, since the same book is maintained either way.

Account NAV is still worth *logging* each run as an independent sanity
reference, but it must not drive any decision.

## Decision logic

Candidates come from finance-monorepo's screener. Each candidate gets an
`/entry` call. The response's `entry_assessment` drives the action:

| Assessment | Action |
|---|---|
| `buy_now` | Open a position if not held and capacity allows |
| `avoid` | Close the position if held |
| `wait_for_pullback` | No action |
| `wait_for_breakout_confirmation` | No action |
| `short_term_trade_only` | No action in v1 |
| `long_term_investment_candidate` | No action in v1 |

Held positions are **always** assessed, whether or not they appear in the
day's screen. Otherwise a holding that drops out of the screener is never
re-evaluated and is held forever. The assessed set is `held ∪ screened`.

Only two assessments act. The rest are recorded and ignored. This is
deliberate: v1 should be easy to reason about when reading a log, and the
ignored cases can be promoted later once there is evidence about how often
they appear and what follows them.

**Map these strings in one place.** The six values above are byte-identical
between `shared/shared/enums.py` and the deployed Worker — verified, not
assumed. (An earlier draft of this document claimed they had drifted; that
was wrong, caused by reading Python enum *member names* as values.) The two
implementations do diverge, but behaviourally — scoring, universe slicing,
freshness labels — not in naming. An unrecognised assessment must be
treated as "no action" and logged loudly, never as a default-to-trade.

## Position sizing

- Maximum 5 concurrent positions.
- Target allocation per position: `10_000 / 5 = 2_000`.
- Share count: `floor(allocation / price)` — never fractional, so the logic
  works unchanged on the quant account.
- A candidate whose price exceeds its per-position allocation is skipped and
  logged. Do not round up to one share.
- Price comes from the `/entry` response, not from IBKR.

## Kill switch

The central safety mechanism. Requirements:

- Checked **before every order**, not once per run.
- Compares `strategy_equity` against its high-water mark. At a drawdown of
  10% or more, trip.
- **Sticky.** Tripping writes a halt flag to persistent state. Every
  subsequent run exits immediately while that flag is set. Only a human
  clears it.
- **Fail-closed.** If NAV cannot be read, or the session is not
  authenticated, or state is unreadable — do not trade. Absence of evidence
  that things are fine is not evidence that they are.
- Tripping should attempt to flatten open positions, but a failure to flatten
  must not prevent the halt from persisting.

## Execution

- Order type: **limit, always**. Market orders are rejected as a design
  choice — with no human watching, an unbounded order is the wrong default.
- **Time in force: DAY.** An order must never rest overnight. A resting
  order that fills the next morning creates a position the strategy did not
  decide to open on that day, and divergence between believed and actual
  positions is a halt condition. DAY orders make each run self-contained.
- An unfilled or partially-filled order at end of day is a **normal
  outcome**, not an error. It is logged, the believed book is updated to
  match what actually filled, and the next run re-decides from scratch.
- Orders carry a client-side identifier derived from `(date, symbol, side)`
  so a re-run cannot duplicate them.
- IBKR order submission returns confirmation prompts (we have observed
  warnings 4 and 20 on these accounts). The runner must handle the reply
  flow explicitly rather than assuming submission succeeded. A warning is
  not a failure; an unhandled prompt is.

### Limit pricing source

Depends on whether IBKR market data is actually available at run time, which
is currently unsettled (see Status note at the end):

- **If IBKR quotes are available**, price from the quote. Nearest to truth.
- **If not**, price from `/entry.current_price` — but note this is the
  **last daily close**, not a live quote. At a 10:00 ET run time, a limit
  derived from yesterday's close will frequently sit away from the market
  and simply not fill.

The runner must detect which case it is in at run time rather than assuming,
and log which source it used for every order. An unfilled-because-stale-price
day is acceptable; silently not knowing why nothing filled is not.

### Position exits

Beyond `avoid`, each position carries the `invalidation_level` returned by
`/entry` at the time it was opened. If price breaches it, the position is
closed on the next run.

This is deliberate: without it, the only exit is `avoid` or a 10% *portfolio*
drawdown, which means a single bad position can run essentially unbounded
before anything intervenes. `/entry` already returns both
`stop_loss_suggestion` and `invalidation_level`, so this costs almost
nothing to honour.

There is no take-profit and no time-based exit in v1. Stated choice, not an
oversight.

## Scheduling

- Once per trading day via `cron` on the box.
- Proposed time: **10:00 ET**, roughly 30 minutes after the US open. Late
  enough that opening noise has settled, early enough to act on the day.
- Weekends and US market holidays must be skipped. The runner should
  determine this itself rather than relying on the cron expression, since a
  holiday run that places orders into a closed market is a silent failure
  mode.
- A missed day is acceptable and must not be made up by double-trading.

## State

A single SQLite file on the box holding:

- `nav_baseline` — recorded once, never recomputed
- `high_water_mark`
- `halt_flag` and the reason it tripped
- open positions as the strategy believes them to be
- a full decision log: timestamp, symbol, assessment, reason text, action,
  order result

Positions as the strategy believes them should be reconciled against IBKR's
actual positions at the start of each run. A mismatch is a halt condition,
not something to silently correct — divergence means a prior run did
something unexpected.

## Dry-run mode

A flag that runs the entire pipeline — signals, decisions, sizing, equity,
kill switch, logging — and stops short of submitting orders.

**Dry-run maintains a full shadow portfolio.** It records simulated fills at
the limit price it would have used, and carries those positions forward
across runs. It does not merely log intentions and forget them.

This matters because the obvious alternative is broken. If dry-run recorded
nothing, then for its entire duration the strategy would never hold a
position — so the `avoid` exit path, the 5-position cap, "open if not held",
and **the kill switch itself** would never execute even once. The dry-run
would tell us what the signals say and nothing about the position-management
logic it exists to validate.

The shadow portfolio is nearly free given the equity model above: the
strategy already maintains its own book independent of the broker, so
dry-run differs from live only in whether orders are actually submitted and
whether fills are simulated or real.

**Reconciliation against IBKR applies in live mode only.** In dry-run the
broker holds nothing by definition, so comparing against it is meaningless
and would halt on day two.

Simulated fills are optimistic — they assume the limit filled at its price.
That is a known bias and must be stated alongside any dry-run results, not
quietly forgotten when the numbers look good.

**v1 ships in dry-run** and stays there until its logs have been read and
the decisions look sane. This is not a debugging convenience; it is how we
find out whether the strategy does anything reasonable before it is allowed
to act. The duration is a human judgement call, not a timer.

## Account assertion

Before any order, the runner asserts that the account it is about to act on
matches the single account it is configured for. If `/iserver/accounts`
returns anything other than the expected account, or returns more than one,
the run halts.

Each box currently sees only its own account (verified: the signal box sees
only `DUR304183`, the quant box only `DUR349510`), so this should never
fire. It is cheap insurance against the worst version of anti-goal #1 —
sending the signal strategy's orders to the quant account, or to a live
account.

## Failure handling

- Signal endpoint unreachable or slow: skip the run, log it. Do not trade on
  stale signals.
- Session unauthenticated: skip the run, log it. Do not attempt to log in —
  that is IBeam's job, and competing with it risks the 5-attempt auth limit.
- Partial run failure: the idempotency key prevents duplicate orders on
  retry; there is no automatic retry within a run.
- Any unhandled exception: exit non-zero without trading.

## What is left to the builder

- How many of the screener's 20 ranked results to take as candidates before
  applying the 5-position cap.
- Limit price offset and its bounds.
- SQLite schema.
- Reconciliation specifics between believed and actual positions, including
  tolerance for partial fills.
- Market-holiday determination (the runner needs it; the monitor does not).
- Log format, as long as a human can read a day's decisions without tooling.
- Whether the first dry-run period needs a daily summary written anywhere
  the user will actually see it.

## What this experiment can and cannot conclude

The runner calls the deployed Worker at `finance-api.rxlab.workers.dev`,
because it is the only reachable deployment. The Python `analyst_service` /
`screener_service` are local-run only and hosting them would be a larger
project than this runner, on a box with ~450MB free, against a "no new paid
services" constraint.

The Worker is a **reimplementation**, and its own screen response says so:
"Edge screen uses finance-query price data and heuristic scoring because the
legacy backend runtime is retired." The `entry_assessment` values are
identical to the Python engine, but the scoring behind them is not
guaranteed to be.

So results support a claim about **the deployed signal service**, not about
the Python engine. That is an accepted limitation, consistent with the
decision to use what exists today while keeping the integration thin enough
to repoint later.

## Monitoring

"Silent failure" is an anti-goal, and a notification sent *by the runner*
structurally cannot report the runner **not running** — which is the failure
mode that matters most, given Oracle may reclaim the box.

This needs a **dead-man's switch**, not a notifier.

### What "dead" means

Three states, only one of which is death:

| State | Meaning | Detected by |
|---|---|---|
| **Halted** | Kill switch tripped. Deliberate. | The runner reports it |
| **Degraded** | Ran but declined to act — session down, signals unreachable | The runner reports it |
| **Dead** | **Silence when speech was expected** | Absence of a check-in |

Operationally: **no check-in received by a deadline on a day one was due.**
Scheduled for 10:00 ET, nothing by 11:00 ET → dead. This catches exactly
what self-reporting cannot: box reclaimed, cron never fired, VM wedged,
process died before reaching any logging.

### Implementation: healthchecks.io

Free tier verified adequate: 20 checks (we need 2, one per box) and 100 log
entries per check, which at one run per day is roughly 100 days of history.
Email notification is included; SMS and phone calls are paid extras we do
not need. Feasibility is trivial — the runner needs an outbound HTTPS
request, nothing more.

Mapping:
- **start ping** when the run begins
- **success ping** on any clean exit, including "did nothing"
- **fail ping** on halt or degraded exit, so those arrive as explicit
  signals rather than inferred from silence
- **no ping** → healthchecks.io alerts on the missed window

**The runner pings on every exit path, including days it deliberately does
nothing.** This is what keeps the monitor from needing a market calendar: on
a weekend or US holiday the runner still wakes, determines there is nothing
to do, pings success with that reason, and exits. The schedule can then be a
plain daily cron with no holiday logic on the monitoring side, and a missed
holiday ping is still a real alert rather than a false one.

A ping failing must never prevent the run from completing or block an exit.
Monitoring is observation, not control.

Healthchecks is also open source and self-hostable if the third-party
dependency becomes unwanted later; not worth doing for v1.

## Candidate universe

`POST /screen/opportunities` with `universe: "SP500"`, taking the top-ranked
results by `opportunity_score`.

**The universe is 20 mega-caps, not the S&P 500.** Verified: requesting 100
results returns exactly 20, the entire list in
`screener_service/config/universes.yaml`:

```
BRK-B COST LLY HD PEP MA KO PG V AMZN
AVGO AAPL JPM UNH MRK MSFT META XOM GOOGL NVDA
```

Accepted for v1 as a deliberate choice. The consequence must be stated
whenever results are discussed: this experiment measures the signals'
behaviour **on large-cap US equities**, re-ranked daily from a fixed basket
of twenty. It cannot support a general claim about the signals, and it
cannot surface anything about small caps, or about names entering and
leaving a universe.

Swapping to a custom list later is a one-line change to the request body
(`/screen/custom` accepts explicit tickers), which is why accepting the
narrow version now costs little.

The screener self-reports its own provenance, which should be recorded with
each run: *"Edge screen uses finance-query price data and heuristic scoring
because the legacy backend runtime is retired."*

## Status note — market data

The user enabled "share real-time market data subscriptions with paper
trading account" on both accounts on 2026-11-11. Immediately afterwards the
two accounts were in **contradictory** states:

- `DUR304183`: order-preview warning 20 ("no market data") **cleared**, but
  the snapshot endpoint returns **no price fields at all**.
- `DUR349510`: snapshot **returns prices**, but warning 20 is **still
  present**, and availability reads `DPB` (leading `D` = delayed).

Both sessions were restarted to re-bind entitlements; the contradiction
persisted. IBKR market data changes commonly take effect on a later session
or the next day, and sharing only propagates what the parent live account
actually subscribes to — a live account with no subscription has nothing to
share, leaving the free delayed feed.

**Re-test before writing the pricing layer.** Treat delayed data as the
likely steady state unless proven otherwise.
