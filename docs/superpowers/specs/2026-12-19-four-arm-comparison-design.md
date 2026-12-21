# Four arms on two accounts — design

Written 2026-12-19. Supersedes nothing; extends
`2026-11-16-quant-strategy-design.md` and
`2026-12-04-continuous-improvement-design.md`.

## Intent

Run four strategies at once and let the numbers pick the winner.

The user's words: find the strategy that *works*, where working means
"actual profits" and "it knows which stock is the best to buy at the
best prices." Today there are two strategies on two accounts, and
comparing them means comparing two things. Four arms, each keeping its
own holdings, cash and equity inside our own accounting, gives four
comparable tracks without asking IBKR for more accounts.

The user's framing, kept verbatim because it sets the bar for every
decision below: **"we speak by metrics."**

## Goals

- Four independently attributable books, each with its own holdings,
  cash, equity curve and kill switch.
- Four arms visible side by side in **one** daily email.
- No new IBKR accounts, no new paid services, `runner/` stays
  stdlib-only.
- Each arm's result readable without disentangling it from another's.

## Non-goals

- Real money. Both accounts are paper (`DUR304183`, `DUR349510`); the
  parent live accounts are unfunded and stay that way.
- Proving any arm has an edge before it trades — see "The gate the user
  declined".
- Changing arms 3 and 4's decision logic. They are the reference arms;
  changing them destroys the comparison.

## Anti-goals

- A human approval gate anywhere on the trading path.
- An email that looks complete when an arm is missing.
- Four variations on one idea dressed up as four strategies. Arms 3, 5
  and 6 must differ in *kind*, not in parameters.
- Shared state between arms that makes a day's result ambiguous.

---

## The arms

Named for the `ROBOFOLIO_BOOK` label they will carry, because that label
already drives the digest's subject and header and the email's column
budget is tight.

### `quant` — short-horizon reversal (exists, unchanged)

Lookback 5, hold 10 **calendar days**, 20 positions, sector-neutral, 15%
stop. `runner/runquant.py` + `runner/quant.py`, already live.

The hold is calendar days, not sessions — `decide.held_days` returns
`(today - opened).days`. So 10 is roughly 7 sessions, and every
"hold N" in this document means calendar days.

**Kept as the reference arm precisely because it is measured at zero.**
`research/nullrun.py` put its selection at the 53rd percentile of random
20-name draws on corpus v1 and the 14th on v2 — statistically identical
to drawing names out of a hat. A divergence between this arm and the
others is therefore information about the others, not noise about this
one.

### `signal` — near-support entry on narrative/fundamental screening (exists, unchanged)

`runner/run.py`. Buys within 2.5% of nearest support on names the
monorepo's Worker assesses, 5 positions, 5% take-profit, 90-day maximum
hold. The only arm with non-price input and the only one with completed
real round trips.

### `value` — fundamentals cross-section (new)

The one arm built on data this project has never traded on. The
144-cell feature screen's own conclusion was that the next move needs
**different data — fundamentals, highs, intraday — not another cut of
price/volume/lows**, and the SEC EDGAR companyfacts are already cached
locally at
`~/Developer/finance-monorepo/backtesting/cache/sec_edgar/companyfacts/`.
`research/edgar_coverage.py` exists to measure how usable they are
(and note its own history: it reported 0/4,573 coverage until #70 fixed
the `CIK<cik>.json` filename form).

Shape, **my call**, mirroring `quant` so the two are comparable:

- 20 positions, sector-neutral composite score, and the **live** `quant`
  arm's eligibility filters — `min_share_price` $20 and
  `quant_min_dollar_volume` $5M median over 20 sessions. Not
  `research/backtest.py`'s `MIN_PRICE` of $100, which is a backtest
  constant the live book does not use; comparability with `quant` is the
  whole reason this arm has filters at all.
- **Hold 21 calendar days — not 10.** Fundamentals restate quarterly; a
  10-day hold would re-rank the same unchanged numbers three times a
  month and pay commission for the privilege. 21 calendar days reuses
  `decide.held_days` and needs no trading-day counter.
- **The whole book matures on one session, once a month**, because every
  position opens together. That is the same full-book rollover that
  produced the 2026-12-14 halt — but the cash guard from step 1 makes it
  a drag rather than a failure: opens size against actual uninvested cash
  and the book simply reopens fewer names. Staggered entry (a quarter of
  the book a week) would remove the drag and is deliberately **not** in
  v1: this is an unmeasured arm, and the first version of it should be
  the one whose behaviour is easiest to read.
- Composite from the four tags `edgar_coverage.py` already checks for:
  revenue, net income, assets, diluted EPS. Earnings yield and return on
  assets, each cross-sectionally ranked then averaged, is the plainest
  version. The exact composite is left to the builder.

**Where the data comes from: the box fetches it itself.** Measured
2026-12-19, on the machines involved rather than reasoned about:

| | result |
|---|---|
| quant box → `data.sec.gov` companyfacts (AAPL) | **200, 3.86 MB, 0.325 s** |
| this MacBook → same | 200, 3.86 MB, 0.514 s |
| same request with no `User-Agent` | **403** |
| 3.86 MB reduced to the tags this arm ranks on | **2.7 KB — 1,411× smaller** |
| quant box free disk / available RAM | 35 GB / 489 MB |

So the trading box is the *fastest* place to fetch from, not a
compromise, and SEC access is a declared User-Agent rather than a key or
an account. A full refresh of ~435 names is ~1 GB of download reduced to
a **~1.2 MB snapshot**, streamed one company at a time so peak memory is
one file (~4 MB) — a short-lived monthly cron process, not a daemon.

What the arm reads at 10:50 is therefore a local ~1.2 MB file. The thing
that has to be fast is that daily read, and it is already as fast as it
can be; the monthly fetch does not need to be fast, it needs to not fail
silently.

**The 2.7 GB raw cache on the MacBook is not in this arm's path at all**,
and must not be: it is five months stale (every file fetched 13–18 July
2026, against AAPL's real latest filing of 2026-11-03), and it sits on a
machine that is not part of the trading path. The Mac mini is a fine
place to *archive* it — reachable as `mini-home`, macOS 12.7.6, 312 GB
free, confirmed 2026-12-19 — but not a place to serve an unattended
trading arm from: it depends on the laptop being on the tailnet to be
addressed at all, and it adds home power, network and ISP to the path.
That cache is the input
to finance-monorepo's own SEC pipeline (`sec_edgar_cache.py`,
`build_sec_fundamental_feature_dataset.py`, `train_continuous_feature_
model.py` and ten more modules), so it is that repo's dataset rather than
an orphan, and whether it stays on the laptop is a finance-monorepo
decision, not this one.

**Staleness guard.** The snapshot carries each value's `filed` date, so
the arm can measure its own data's age. If the median filing age crosses
a threshold, the arm reports `degraded` and opens nothing — the same
shape as `MIN_RANKED`, which makes `quant` refuse to trade a bad bars
day rather than rank whatever happened to load. Without this the arm
would keep trading confidently on a refresh that quietly stopped
running, which is the failure mode of every by-hand dataset in this
project.

The point-in-time hazard is real and must be handled, not assumed away:
a filing is known to the market on its **filing date**, not its fiscal
period end. Ranking on a period that had not yet been filed on the
decision day is lookahead, and it is the one bug here that would
manufacture an edge out of nothing — the same class of bug
`features.py` guards against with
`test_no_feature_reads_beyond_the_decision_day`. An equivalent test is
required for this arm.

### `trend` — the TQQQ/QQQ 200-day band (new)

Hold TQQQ while SPY closes more than 4% above its 200-day SMA; rotate to
QQQ when SPY closes more than 3% below it; hold the current position in
between. One instrument at a time, 100% allocated, never cash.
`research/tqqq_band.py` already implements and prices this.

**Included because it is the only arm that does not pick stocks at
all.** If every stock-selection arm lands in the same place, a regime
filter on an index is the one result in the set that could come out
somewhere else. Its failure mode has nothing in common with the other
three.

Two consequences of its shape, both **my calls**:

- **No per-position stop.** The band *is* the exit. A 15% stop on a 3x
  ETF would fire inside normal weekly noise.
- **A rotation completes inside one run.** The project's standing rule is
  that opens are funded from settled cash only, so a close decided today
  does not fund a buy today — `run._confirmed_quantity` refuses to credit
  the proceeds. For the three stock arms that is a drag spread across
  twenty positions. For `trend` it is the entire book: every regime
  switch would park 100% of the arm in cash for a session, and those
  switches cluster at exactly the turning points the band exists to
  catch. That is not the strategy `research/tqqq_band.py` priced, which
  assumes the switch happens at one close.

  So this arm sells, waits for `_confirm_fills` to report the real
  execution, and sizes the buy from the **confirmed** proceeds — in its
  own module, calling the existing shared helpers twice rather than
  changing them, so nothing on the signal book's path moves. The
  conservative behaviour is the fallback, not the default: if the sell
  does not confirm, the arm holds cash and retries next session, which is
  exactly where the settled-cash rule would have left it anyway.
- **Its drawdown limit must not be 10%.** This is the arm's single
  biggest unmeasured number. A 10% kill switch on a leveraged ETF trips
  almost immediately and sticks — there is no programmatic un-halt, by
  design — which would leave the arm dead and waiting on a human, the
  one thing this project refuses. Set `ROBOFOLIO_DRAWDOWN_LIMIT=0.35`
  for this arm and record it as chosen, not measured. Real TQQQ drew
  down ~80% in 2022 and BestFolio's own -95.5% headline comes from a
  synthetic pre-2010 series; the band is supposed to cut that, and
  whether 35% is the right place to give up on it is exactly what the
  unrun robustness grid would have told us.

---

## The gate the user declined

The user was offered a choice: backtest each new arm against a
random-selection null before it trades, or switch it on and watch. They
chose **switch on**, consistent with how `quant` itself went live —
labelled, with no measured edge.

Recorded, with the cost stated once and not re-litigated:

- `value` and `trend` go live **unmeasured**. Neither has a backtest,
  neither has a null, and the project's own history is four strategies
  tested and none beating its own universe.
- The arms hold 10–21 sessions, so a year is ~25 independent
  observations per arm. Three months is ~6. **The email will show a
  ranking long before it shows a result**, and the scoreboard must not
  imply otherwise — hence the period count in the email's footer.

The user also declined the two control arms offered (passive
buy-and-hold, and a live random-20 null). They remain the cheapest way
to make the other four legible and can be added later as arms 5 and 6
without touching anything in this design; the per-arm mechanism below is
what makes that a configuration change rather than a rebuild.

---

## Arrangement

### Two boxes, two arms each

IBKR permits one session per *username*, so arms are bound to boxes:

| box | account | arms | why |
|---|---|---|---|
| `autotrade-quant-ca` 192.18.155.102 | `DUR349510` | `quant`, `value` | both need the daily-bars pipeline and SEC sector labels, which only `runquant` has |
| `autotrade-signal-ca` 40.233.110.191 | `DUR304183` | `signal`, `trend` | `trend` reads three symbols a day and costs this box almost nothing |

### One SQLite book per arm

Each arm gets its own `ROBOFOLIO_DB_PATH`. This is not a convention, it
is the mechanism: the halt flag, the halt reason and the high-water mark
all live in that database's `state` table, so **one DB per arm gives each
arm its own kill switch and its own drawdown clock with no new code**. An
arm that halts does not halt its box-mate.

The handoff's existing rule — "it must never share a DB path with the
signal book — one book per strategy, or position reconciliation halts
both" — now applies four ways.

**Each arm also needs its own environment file.** Both cron files
deliberately carry no `VAR=` lines and source one `~/.env`, which is
what makes the deployed configuration readable in one place. Two arms per
box breaks that, because allocation, position cap, DB path, drawdown
limit and book label now differ *within* a box. The cron entry becomes
`. ~/.env && . ~/.env.<arm>`: the shared secrets stay in one file, and
each arm's file carries only what distinguishes it.

### The collision this creates, and how it is handled

Two arms on one account can hold the same symbol, and the broker reports
one merged position. `quant` and `value` both rank the same ~435-name
universe, so this is routine, not an edge case.

- **The per-arm order tag does not exist yet and must be added.**
  `run.order_ref` is `f"{date}-{symbol}-{side}"` with no book component,
  so two arms on one account buying the same name on the same day would
  emit byte-identical `cOID`s and `broker.fills_by_ref` would
  cross-attribute the executions. The arm name goes into the ref.
- **Reconciliation becomes sum-of-books against the account**, not
  book-against-account. `broker.live_positions` returns one quantity per
  symbol; the check is that it equals the sum across the arms on that
  box.

  **Each arm computes that sum itself and fails its own `_preflight`.**
  No arm writes into another arm's database. That follows the existing
  precedent exactly: a reconciliation mismatch returns
  `status="halted"` *without* calling `killswitch.trip`, because neither
  that condition nor an account-assertion failure heals on its own and a
  human should fix the cause rather than also having to clear a flag.
  Cross-writing a sticky halt would mean the 10:20 arm could kill the
  10:50 arm with a flag only a human can clear — which is both the
  shared-state anti-goal and a human-in-the-loop gate in disguise. Both
  arms halt because both independently fail the same check, not because
  one told the other to.
- An arm learns its box-mates from a new `ROBOFOLIO_PEER_DB_PATHS`, and
  **fails closed on a peer database that exists but cannot be read** —
  locked, corrupt, mid-write. A sum it cannot compute is a sum it cannot
  verify, and the kill switch already treats unreadable state as halted
  rather than as safe.

  **A peer database that does not exist yet is the exception**, and
  contributes nothing. On the first deploy the box-mate has never run, so
  its file is legitimately absent; failing closed there would halt both
  arms on day one, permanently, before either had traded. Nothing is lost
  by allowing it: if the absent peer really does hold broker positions,
  the sum comes up short against the account and the same reconciliation
  halt fires for the right reason. Missing and unreadable must therefore
  not be conflated in the implementation — `mode=ro` raises the same
  `OperationalError` for both.
- **`runner/supervise.py` is in scope for this step.** Its hourly
  `check_reconciliation` reads the single `ROBOFOLIO_DB_PATH` from
  `~/.env` and compares it to the whole account, so with two arms per
  account it would fail every hour from day one and put
  `N CHECK(S) FAILED` in the subject line every single day — the
  looks-broken-when-it-isn't failure this design has an anti-goal about,
  in a different costume.
- Per-arm attribution inside an account is **ours alone to maintain**.
  The broker cannot be asked to confirm it. This is a real reduction in
  the independence the 2026-11-16 design was built around, and it is the
  price of the user's "without IBKR knowing" framing.

### Capital

**$100,000 per arm, not quarters of the existing allocations.** Each
paper account holds ~$1,000,000 of paper cash and the allocation is
enforced only by our own sizing logic, so splitting an account does not
have to mean shrinking an arm. It must not: twenty $500 positions pay
the $1.00 commission minimum as 0.2% a side, which is the cost structure
`research/backtest.py` found fatal.

`signal` is the exception. Changing its allocation from $10,000 mid-flight
would break the continuity of the one arm with live round trips, so it
stays at $10,000 / 5 positions and the email reports it as a percentage,
never as dollars next to the others.

### Schedule

One Finnhub key, 60 calls/minute, already shared across both boxes and
already carrying 42 rate-limit responses in the signal box's log. A
rate-limited quote returns `None`, and a `None` quote silently drops a
candidate — so a collision does not look like an error, it looks like a
book that quietly opened fewer positions than it chose to.

| arm | run time (ET) | quote budget |
|---|---|---|
| `signal` | 10:00 | ~435 |
| `quant` | 10:20 | 60–80 |
| `trend` | 10:30 | 3 |
| `value` | 10:50 | 60–80 |

`value` is placed last and 30 minutes clear of `quant` because it is the
new arm; if the budget breaks, it breaks on the arm whose absence costs
the least.

---

## The one email

### Where the four numbers come from

Each arm already writes everything the scoreboard needs to its own
`runs` table: `run_date`, `status`, `equity`, `high_water_mark`,
`uninvested`, `positions`, `actions_taken`. The scoreboard needs no new
instrumentation, only transport.

`deploy/daily_digest.py` is strictly box-local — fixed paths under
`~/robofolio`, its own localhost gateway — so one email needs one box to
see all four.

**My call: the quant box collects, over SSH with a forced command.** It
already mails last (16:25 ET), and the transport is a key on the quant
box whose entry in the signal box's `authorized_keys` is pinned with
`command="..."` to a single script that prints its two arms' summary rows
as JSON and can do nothing else. Zero new services, no new vendor, no
credentials beyond one restricted key, and `subprocess` + `json` are
stdlib.

Rejected: R2 (SigV4 signed by hand from stdlib), a write endpoint on the
monorepo Worker (new auth in another repo), and the Mac mini as
collector (home power, network and ISP added to the mail path).

**The cost, and the deliverable it creates.** Today a dead box costs one
of two emails. After this, a dead *quant* box costs the only email.
healthchecks.io is supposed to cover exactly that and **has never
delivered an alert on either box** — the single largest hole in the
monitoring, still open.

That hole cannot be closed by whoever builds this: the three things that
would discriminate its cause are the check's Events log, Send Test
Notification, and the Spam folder, and **all three are browser-only and
unreachable from the API**. It stays a user-owned task, as the handoff
already records.

So the requirement is restated as something a builder can actually
finish and verify: **an independent dead-man channel on the signal box**,
a cron'd Resend ping that mails if the quant box's digest has not been
seen. It uses the mail path already proven to deliver, it is the one
thing that notices a dead collector, and it gives the signal box a
reason to keep a working mail path after it stops mailing the digest.
This is its own step in the list below, before the scoreboard — not a
footnote on it.

### What it looks like

The existing digest is built to a **31-column budget** so it reads on a
phone; a two-character footer overflow has already made it wrap twice.
Four arms therefore go in rows, not columns, and arm names are short for
that reason.

```
robofolio · Fri 19 Dec 2026
all four ran

  SCOREBOARD
  arm     equity    since
  quant  103,458   +3.46%
  signal   9,902   -0.98%
  value   99,120   -0.88%
  trend  104,002   +4.00%
  ----------------------
  periods: 6 · 6 · 1 · 2

  QUANT          20 pos
  ...
```

- `since` is equity against that arm's own allocation, which is why
  `signal`'s $10,000 does not need to sit next to the others' $100,000.
- **`periods` is not decoration.** It is each arm's count of completed
  non-overlapping holding periods, and it is the number that says
  whether the row above it means anything yet.
- A missing or stale arm prints its `run_date` in place of its equity and
  **puts the word STALE in the subject line**. The subject is the only
  part of this mail that is read every day, and the anti-goal is an email
  that looks complete when an arm is missing.
- Each arm keeps a per-arm detail block below the scoreboard, in the
  current digest's shape. The scoreboard is an addition, not a
  replacement.
- The signal box stops mailing. Its supervisor and probe output moves
  into the quant box's collected summary, or it stops being read.

---

## Constraints (measured, carried from the handoff)

- `secdef/search` returns the wrong contract first and **its order is not
  stable** — 37 of 435 equity tickers resolved to futures roots before
  the currency fix, and EQR/MMC/BK still fail intermittently. Nothing in
  this project has ever resolved an **ETF**.
- `tif: DAY` means `CLOSE` on this gateway, and there is no verified
  route to the overnight session.
- Opens are funded from settled cash only, so a fully-invested book takes
  **two runs to rotate**. This is a systematic drag that applies to every
  arm and must not be read as a difference between them.
- No fractional shares on `DUR349510`.
- ~450–490 MB free RAM per box. Arms must stay short-lived processes.
- No auto-deploy. `git push` and "the box is running that code" are
  unrelated events.
- The corpus stops 2026-07-10 and cannot see the live period.

## The blocker in front of all of this

**The `quant` book has been halted since 2026-12-14** — 19 positions
reopened against ~$1,900 of real uninvested cash, caught only by the
end-of-run solvency check after the orders had filled, 37/37 positions
out of reconciliation, unpersisted. The cash-guard fix is committed on
`fix/quant-entries-cash-guard` and **not merged**.

Nothing in this design may land before that is merged, deployed, and the
quant book reconciled against a verified-flat account. Building a
four-arm comparison on top of a halted book would mean the first thing
the new email reports is the old bug.

## Order of work — riskiest first, not easiest first

1. **Merge and deploy the cash guard; restore the `quant` book.** Until
   this is done the reference arm is dead.
2. **`whatif` TQQQ and QQQ on `DUR304183`.** 20 minutes. Confirms the
   ETFs resolve to the right USD instrument and that no leveraged-product
   permission blocks the order. If this fails, `trend` is dead before it
   is built and the user picks a replacement arm.
3. **Fetch the universe from SEC *on the box* and measure coverage
   there.** Not `edgar_coverage.py` against the July cache — that
   measures a dataset this arm will not read. The gate is: of the ~435
   names, how many resolve to a CIK, carry the four tags, and have a
   filing inside the last ~15 months, *as fetched live*. If that comes
   back thin, `value` has no input and the user picks a replacement arm.
   One SEC request already succeeded from the box, so this is a loop
   around a proven call rather than an unknown.
4. **SSH from the quant box to the signal box, forced command and all.**
   Also 20 minutes, also a gate: if the boxes cannot reach each other,
   the one-email design needs a different transport and that is better
   known before the scoreboard is written than during it.
5. **Per-arm books, per-arm order refs, and sum-of-books
   reconciliation** — including `supervise.py` — proven on the existing
   two arms before a third exists.
6. **`trend`**, the cheaper new arm, end to end in dry-run.
7. **`value`**, including its lookahead test.
8. **The dead-man channel on the signal box**, with a real send proving
   it fires.
9. **The collected scoreboard email**, and a real send to
   `ryan.xu282@gmail.com` — the user asked for the actual email, not a
   mockup, and a configured mail path is not proof. A received email is.

Steps 2, 3 and 4 are gates that can kill an arm or a transport, which is
why they come before any building. Step 1 comes before them because it is
already broken. Step 8 comes before step 9 because step 9 is what makes
one box a single point of failure for the only email.

**Amendment, 2026-12-21: steps 8 and 9 moved ahead of steps 6 and 7, not
after them as written above.** `docs/superpowers/plans/2026-12-21-one-email-scoreboard.md`
built the dead-man and the collected scoreboard against today's two arms
(`signal`, `quant`) before either `trend` or `value` existed, and only
then. The reason is structural, not a reprioritisation: `daily_digest.py`
renders exactly one book per run (`gather` reads a single `cfg.db_path`,
and its cron line sources exactly one `~/.env.<arm>`). Sequenced as
written, a third arm landing before the scoreboard existed would have
had to either get its own digest cron line — a fourth email, which the
user explicitly rejected — or run with no email at all, trading
unobserved until the scoreboard caught up. Building the scoreboard
against the two arms that already exist removes that window entirely,
and makes `trend` and `value` pure additions — new rows, not new mail
paths — once they land.

## Left to the builder

- `value`'s exact composite, and how point-in-time filing dates are
  enforced.
- Whether the per-arm `cOID` prefix needs to be recoverable from the
  broker's trade list, or only from our own `fills` table.
- Whether `trend` rotates on the signal day's close or the next open, and
  how that interacts with `tif: DAY`.
- Where the supervisor's output lands once the signal box stops mailing.
- Whether the scoreboard's `periods` count comes from `runs` or from
  closed positions in `fills`.
