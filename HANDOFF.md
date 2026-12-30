# robofolio — handoff

Written 2026-11-13, revised **2026-12-06**. Read this before changing
anything; it records *why* things are the way they are, which the code
cannot tell you.

**If you are picking this up after a break, read "Where we left off"
at the bottom** — it carries the dated state and what is waiting on a
human. Everything above it is standing context.

Both books are now live on paper. The dry-run window described under
"The week ahead" **closed on 2026-12-01**; that section is kept as a
record of what the window did and did not prove, not as instructions.

The canonical design is
`docs/superpowers/specs/2026-11-11-daily-paper-trading-runner-design.md`
and the plan it produced is in `docs/superpowers/plans/`. This file covers
what happened *after* those: what was measured, what turned out to be
wrong, and what is still open.

---

## Where it stands

Both strategies are built, deployed, and placing real paper orders.

| | signal | quant |
|---|---|---|
| Box | `autotrade-signal-ca` 40.233.110.191 | `autotrade-quant-ca` 192.18.155.102 |
| Paper account | `DUR304183` | `DUR349510` |
| Paper username | `ryanzhxu8paper` | `ryanzhxupaperquant` |
| Parent live account | `U29789447` | `U26461109` |
| IBeam session | authenticated | authenticated |
| Runner deployed | yes | yes, 2026-11-20 |
| Entry point | `python3 -m runner.run` | `python3 -m runner.runquant` |
| Cron file | `deploy/robofolio.cron` | `deploy/robofolio-quant.cron` |
| Runs at | 10:00 ET daily | 10:20 ET weekdays |
| `ROBOFOLIO_DRY_RUN` | `false` — real paper orders | `false` since 2026-12-01 |
| Healthcheck UUID | `02c63f77…` | `0123759c…` (distinct, by design) |
| Allocation | $10,000, $2,000 a position | $100,000, $5,000 a position |
| Position limit | none since 2026-12-29; cash is the limit | none since 2026-12-29; cash is the limit |
| Market data | Finnhub (IBKR unentitled) | Finnhub (IBKR `DPB`, 15-min) |

Both parent live accounts are unfunded and unused. **Do not close them** —
a paper account is a mirror of a live one and dies with it.

**The signal book has traded.** The idle problem is solved: the cause was
`buy_now` being unreachable because the service compared price to its
*deepest* support level, corrected client-side in `runner/nearsupport.py`.
A full round trip is proven — four positions closed through the
maximum-hold exit on 2026-11-18, real sell orders, all four filled better
than their limits, with fill prices and commissions recorded from the
broker.

**The quant book is live and has placed real orders.** The flag flipped
2026-12-01 with the dry-run book moved aside in the same change
(`quant.db.dryrun`), and the first 20 real orders went in on 2026-12-02.

It remains a *labelled experiment with no measured edge*, and that is
not a formality — the configuration it runs was chosen for being
approximately flat in both halves of a split sample, and **that evidence
did not survive a fresh corpus draw** (see the refresh spec). Read the
module docstring in `runner/quant.py` and "The research, and what it
concluded" below before drawing any conclusion from its results. A good
week is not a result.

### The two systems

`robofolio` is the client; `finance-monorepo` is the server. The signal
book consumes the monorepo's deployed Worker (`/screen/opportunities`,
`/entry`) at `https://api.stock.ryanxu.dev`. The quant book consumes
**nothing** from it — daily bars from the Yahoo chart feed via
`runner/bars.py`, sector labels from a cached SEC SIC mapping. That
independence is the point: two decision processes, one execution path.

---

## Decisions, and why

Each of these cost something to arrive at. Reversing one is fine; doing it
without knowing the reason is not.

**A separate repo.** position-lens is contractually read-only with tests
asserting "no trading capability". A trading bot cannot live there.

**Client Portal Web API + IBeam, not IB Gateway + IBC.** IBC automates a
Java GUI and hung on an unreadable dialog that could not be diagnosed
without VNC. The Web API has no GUI to hang on.

**Two fully independent boxes and sessions.** An earlier finding held that
IBKR allows one session per *person*. Wrong — it is one per *username*.
Verified: both boxes authenticated simultaneously, `competing: false`,
different IBKR servers. The shared-session compromise was abandoned.

**Allocation denominated in USD.** Every instrument is US-listed; the
account's CAD base is irrelevant to strategy accounting and keeping the
book in USD removes FX from the experiment entirely.

**The 20-name universe accepted as-is.** `screener_service/config/universes.yaml`
is not real index membership — "SP500" is 20 hand-written mega-caps.
Requesting 100 results returns 20. Results therefore describe large-cap
behaviour re-ranked daily from a fixed basket, and cannot support a general
claim. Swapping to `/screen/custom` later is a one-line change.

**The strategy tracks its own book; account NAV never drives a decision.**
NAV drifts on interest over the ~990,000 the strategy does not control —
about 7% of a 10,000 allocation, against a kill switch that trips at 10%.
It would have masked real losses.

**Opens are funded from settled cash only.** A close decided today does not
fund a buy today, because a DAY limit sell priced off a stale quote often
does not fill. Consequence worth stating next to any result: a
fully-invested book takes **two runs to rotate**, which is a systematic
drag on re-entry.

**The broker is authoritative for live fill quantities.** The order
response carries no fill data, so `OrderResult.filled_quantity` is always 0
meaning *unknown*, not *zero filled*. Using it would record every buy as 0
shares and silently empty the book.

**Account-assertion and reconciliation halts are non-sticky; only drawdown
persists.** A transient session blip should not demand manual intervention
on an unattended box, and neither condition self-heals — the next run
re-detects and fail-pings.

**The cash guard lives in `run.py`, not `decide.py`.** It is cumulative
across a run; `decide` is pure per-symbol logic and should stay that way.

**Finnhub is the primary price source, IBKR second, last close third.**
See the measurements below — IBKR cannot see the market during trading.

**The speed-edge idea was abandoned on evidence, not opinion.** See below.

**One digest email, not per-job.** Eight a day stopped being readable, and
an alert nobody reads looks like coverage without being coverage.

**Diagnostics never touch the strategy database.** `order_path_test.py`
verifies broker-level facts and leaves no state to reset.

---

## Measured facts

Taken from the live boxes, not from documentation. Dates matter because
some of these will drift.

**Latency (2026-11-13, market open):**
- Order path (validate only, `/orders/whatif`): **p50 1150ms**, max 1271ms
- Same, market closed: p50 418ms — the broker's gateway roughly doubles under load
- Gateway round trip **to localhost**: p50 71–81ms

**Market data (2026-11-13, mid-session):**
- IBKR signal box (`DUR304183`): **no price fields at all** during trading
- IBKR quant box (`DUR349510`): flag `DPB` — **D for Delayed**, ~15 min, but ticking with bid/ask
- Finnhub free tier: **live**, ages 0.1–0.6 minutes
- AAPL spread: **2 cents**, ~0.56 bps

IBKR serves the last close when the market is *shut* and withholds live
quotes during it. That is the signature of having **no real-time
subscription** — not a bug, and not fixed by code.

**The quant ranking's last bar is the price now, not a settled close
(2026-11-30).** The chart feed serves a populated, still-moving bar for
the current session and `bars.parse_chart` keeps it. Measured: AMD's
Mon-30 bar changed between two calls 90 seconds apart (close 433.89 →
435.39, volume 13.61M → 13.72M). On Wed 25 AMD ranked at −0.2933, which
is its 10:22 quote over the 18 Nov close; the settled close gives
−0.2341.

`tests/test_bars.py` asserted the opposite — a test named "the
in-progress bar is dropped" whose comment read "the current session's
bar returns nulls until it closes". True before the open, false during
a session, and it read as an assurance that the ranking only ever sees
settled data. Renamed to the narrow claim it actually proves, with a
second test for the populated case.

**This is correct and must not be "fixed".** It matches what the
backtest measured: with `skip=0`, `research/backtest.py` sets
`signal_end == entry_day`, ranks on `close(entry_day)` and fills at that
same close, so signal endpoint and entry price are one number. Live,
both are the 10:20 quote. Truncating to settled bars would rank on the
previous close and buy a session later — an unmeasured convention, and
an algorithm change dressed as a bugfix. The review on 2026-11-30 very
nearly made exactly that change.

What it *does* leave is a hazard the backtest could not have found:
`close(t)` is a settled consolidated close, while the quote is one
venue's last trade, and it both selects a name and prices its order. A
bad tick is self-confirming, with only the 15% stop behind it. Nothing
in this window was a bad tick — AMD's and TER's entry and exit prices
all sit inside their days' real ranges — but the exposure is real and
is the strongest remaining argument for watching the first live
sessions closely.

**`secdef/search` returns the wrong contract first, and its order is not
stable (2026-12-01).** `_search_conid` took `body[0]`, so the live order
path resolved a ticker to whatever IBKR listed first. Audited across all
435 universe symbols: **37 resolved to the wrong contract.** Every one a
mega-cap whose ticker collides with a futures root —

    MCD -> EMicro CAD USD      PEP -> 1k Pepe Perp futures
    T   -> Wheat               C   -> Cocoa
    CL  -> Light Sweet Crude   MET -> Micro Ether
    ES  -> E-mini S&P 500      MMC -> Micro E-mini MidCap 400
    BA  -> Barley (ASX)        GE  -> Euro-Dollar

It had already fired: **`ZS` resolved to Soybean Futures on 2026-11-16**
and the order was rejected, logged as "unexpected response from order
endpoint" — which read like a transport glitch for two weeks. Nothing
worse happened because it failed closed.

Order is also not stable. `MCD` returned the CME contract first in one
audit and its NYSE listing an hour later, same request. **Position
carries no information**; the contract must be identified by what it is.

**Currency is the discriminator, and the exchange code is not.** The
first fix used an allowlist of exchange codes including `VALUE`, because
that is where the US listings of AES, DFS, K, X and WBD appear. It would
have resolved `MMC` to a **GBP-denominated UK company** — MANAGEMENT
CONSULTING GROUP — on a venue the allowlist called American. Measured:

    AES  VALUE -> USD     DFS  VALUE -> USD     MMC  VALUE -> GBP
    AAPL NASDAQ USD / MEXI MXN / TSE CAD / EBS CHF

`secdef/search` carries no currency, so resolution is now two calls:
search for `STK` sections, then one batched `trsrv/secdef` to take the
first `assetClass STK` with `currency USD`. After the fix: **432 of 435
resolve, 0 errors.** `MMC`, `BK` and `EQR` resolve to None and are
skipped — IBKR's symbol search does not surface their US listings at
all, and skipping a name is the correct failure. Validated with
`/orders/whatif`: MCD, T, PEP and AAPL all accepted as USD equity
orders.

**Re-run that audit after any universe change.** It is the acceptance
criterion README.md's gate item was asking for.

**Operational:**
- IBKR runs nightly maintenance ~23:45–00:45 ET. The session goes
  unauthenticated and IBeam's soft re-auth fails throughout it, then
  recovers on its own. Do not panic, do not restart the container.
- A cold snapshot subscription needs ~1.5–3s between subscribing and
  reading. An immediate retry returns the same empty row.
- `BRK-B` does not resolve at IBKR. It wants `BRK B` (space). Both
  `BRK-B` and `BRK.B` work at Finnhub.
- Cloudflare blocks urllib's default `Python-urllib` agent — this bit
  both the signals Worker (403) and Resend (403 error 1010).

---

## Where I was wrong

Recorded so the next session does not re-derive or repeat these.

**"The market-data sharing didn't take effect."** It partly did. I judged
it from checks run entirely outside market hours, where the behaviour is
inverted.

**"IBKR is the fresher feed, Finnhub is the delayed one."** Exactly
backwards. Both were showing the previous close at the time I compared
them, and I misread which was stale.

**"The calendar Dec-31 fold is harmless and unreachable."** Neither. It is
reachable (2027-12-31, 2032-12-31) and backwards — NYSE stays *open* on
the last business day of the year.

**The order path had never worked at all.** `place_limit_order` sent the
price as a JSON *string*; the gateway requires a *number* and returns 400.
239 tests and three review passes missed it, because the test transports
are injected and manual checks happened to use `curl` with bare numbers.
Only placing a real order found it.

### Added 2026-11-20

**Four rounds of backtest results were measured on untradeable names.** A
$100 price floor applied to *adjusted* closes admits former microcaps,
because a reverse split lifts their whole history over the threshold. The
tell sat in the output for days: an equal-weighted US equity universe
returning 2.61%/yr. With a dollar-volume filter the same benchmark reads
10.97%/yr, which is credible. **The benchmark is the first thing to check,
not the last** — and this is the *second* time that number exposed a bug.

**An annualised mean read as a positive result three times** while the
compounded path lost money. Shorting extreme winners showed +23% alpha and
−5% compounded. A mean is a claim about the average period; the account
earns the path.

**"Both controls made it worse, therefore idiosyncratic weakness
continues."** Wrong, and confidently argued from two independent controls
agreeing — which felt like strong evidence and was actually two readings
of the same polluted data. On a clean universe the controls differ by
inside-the-noise amounts.

**A `Deps` field named `bars` annotated with `bars.Bar` shadowed itself**
and raised at import, taking `runner.run` down with it. CPython assigns
`x` before evaluating the annotation in `x: ann = value`. It passed
locally because the dev machine's `python3` is 3.15, which defers
annotations under PEP 649. **I merged that PR with CI already red**,
having read the merge output instead of the check — the fix is to read
`gh pr checks` before `gh pr merge`, every time.

**"A parallel box proven over days, never a cutover."** Not possible for
the live path: IBKR allows one session per *username*, so a second
gateway authenticating as the same user signs the first one out. A
parallel box is a cutover in disguise.

**"The 954 MB envelope is tight."** Asserted, then measured: 469 MB and
494 MB available, zero OOM events, zero IBeam restarts in 3 weeks. The
stdlib-only invariant is not a cost being paid.

**One cron file with a `ROBOFOLIO_STRATEGY` switch.** Wrong shape — the
boxes differ in run *time* and in which probes apply, not just in which
module they invoke.

The pattern: **measure on the real system, during the conditions that
matter.** Every one of these came from asserting instead of checking —
and the 2026-11-20 batch adds a second pattern: **when a number is
implausible, chase it before building on it.**

---

## The week ahead — the quant dry-run window

**This section is dated and will go stale. Written 2026-11-20.**

The quant book runs at 10:20 ET on weekdays in dry-run. Four informative
sessions were wanted before deciding whether to go live.

**Fri 20 Nov fired correctly but told us nothing about entries**, and the
reason is worth recording. A manual verification run at 01:22 that same
morning had already filled the book to its 20-position cap, so when cron
ran at 10:20 there were no free slots and nothing matures for ten
sessions: `ranked 339 candidates; quoted 60; 0 actions`. Correct
behaviour, zero information. `quant.db` was moved aside to
`quant.db.manualtest-20261120` so the window starts from an empty book.

**A dry run writes a book, and a hand-run dry run pollutes the
experiment it was verifying.** Verify with a throwaway
`ROBOFOLIO_DB_PATH` next time.

| # | session | note |
|---|---|---|
| 0 | Fri 20 Nov | cron proven; book was full, no entries observed |
| 1 | Mon 23 Nov | first session from an empty book |
| 2 | Tue 24 Nov | |
| 3 | Wed 25 Nov | |
| — | Thu 26 Nov | Thanksgiving, `calendar.is_trading_day` skips it |
| 4 | Fri 27 Nov | half day, 13:00 close; the 10:20 run is clear of it |

So the earliest flip is **Mon 30 Nov**. Positions opened Mon 23 mature
around **Mon 7 Dec**, which is still after the window — see "What this
window will NOT prove".

### The window closed — what it showed (reviewed 2026-11-30)

| session | ranked | quoted | actions | equity |
|---|---|---|---|---|
| Mon 23 | 338 | 60 | 20 buys | 100,000.00 |
| Tue 24 | 339 | 65 | 0 | 100,910.36 |
| Wed 25 | 338 | 72 | 1 stop + 1 buy | 100,104.96 |
| Fri 27 | 341 | 72 | 0 | 102,982.43 |
| Mon 30 | 341 | 73 | 0 | 103,458.58 |

Every session `run ok`, Thu 26 correctly skipped, digests sent all five
weekdays, halt flag clear, 426/435 bars each day. The account was
re-verified **flat** on 2026-11-30 (`live_positions` → `{}`). Marking
the book independently gave 103,490 against the logged 103,458 — 0.03%
apart, so the kill switch is armed against a real number.

**The +3.49% is not a result.** −829 realised (the AMD stop) and +4,319
unrealised, and almost all of the unrealised is one bounce: the book
bought into a violent flush on Mon 23–Wed 25 (AMD 530→370, TER 235→191,
INTU 313→269) at prices near the intraday lows — TER at 192.33 against
that day's 190.91 low, now +23.9% — and the tape recovered into Fri 27.
n=1 on the most flattering possible week for a reversal book. The
split-sample test still says expect zero.

**The top 20 does rotate** — Tue 24 led with UNH/TER/CNC/ELV/INTU,
Wed 25 with TER/AMD/KLAC/CELH/URBN, and the sector mix moved from
insurance to semis/software. The 5-session lookback is not stuck. Read
that alongside the bar-convention note in "Measured facts", though: part
of the day-to-day movement comes from the window's endpoint being an
intraday price, so the rotation is real but livelier than a
settled-close ranking would be.

### What Fri 20 Nov did settle

The one risk that could not be tested beforehand, because both
verification runs were outside market hours when Finnhub is quiet:
**the quote budget holds under contention.** `quoted 60` of 60
shortlisted names, during the session, twenty minutes after the signal
book's own run on the same shared key. No rate limiting, no silently
dropped candidates.

### What to check in each session's log

```bash
ssh ubuntu@192.18.155.102 'grep -E "^20|ranked|equity|run " ~/robofolio/runner.log | tail -40'
```

- **`ranked` should stay near 339.** Below `MIN_RANKED` (50) the run does
  exits only and reports `degraded`. A sharp drop means the bars feed
  failed, not that the market changed.
- **`quoted N of M` should have `N == M`.** Corrected 2026-11-30: the
  rule here used to read "`quoted` should be 60", which is only true on
  a session that starts from an empty book. The quoted set is *held
  names ∪ the 60-name shortlist*, so it drifts between 60 and 80 as
  positions bounce out of the loser ranking — observed 60, 65, 72, 72,
  73 across the window, every one of them healthy. The old rule could
  not fire, and a genuine shortfall of 7 would have looked like a
  perfectly good day.

  The line logged successes only, with no denominator, so `quoted 73`
  read identically whether 73 or 80 were asked for. It now logs both.
  `N < M` means Finnhub returned `None` for some names — most likely
  rate limiting, which is the one risk only a live session can show. If
  it happens, lower `QUOTE_PER_MINUTE` (currently 50) or widen the
  stagger past 20 minutes. Note the budget is tighter than the old rule
  implied: a full book with no shortlist overlap needs 80 quotes, not
  60.
- **The top 20 should move day to day.** If it barely changes, a 5-session
  lookback is not doing what it is supposed to and the configuration is
  wrong rather than merely unprofitable.
- **`equity` and the high-water mark should track sensibly**, so the kill
  switch is armed against a real number rather than a stale one.

### What this window will NOT prove

**Superseded 2026-11-30 — an exit did run.** The reasoning below was
right about the *scheduled* exit and wrong about the exit path as a
whole.

AMD stopped out on Wed 25 Nov at 373.94 against a 388.29 floor (15% of
a 456.81 entry), on a real price — AMD gapped to a 382.89 open and
traded a 370.40 low that day. So `sell_limit` → place → book close →
cash release have all executed under this strategy, in dry-run. What
remains unexercised is only the `held_days >= quant_hold_days` trigger,
which is arithmetic over `opened_at`. The "wait to see an exit first"
argument is therefore much weaker than it reads below.

The original reasoning, kept because the distinction still matters:

The holding period is 10 sessions, so a position opened 20 Nov matures
around **4 Dec**. Four dry-run sessions show entries and no scheduled
exit. The exit path is shared with the signal book's proven exits and is
unit-tested, but it will not have *run* under this strategy.

That is the real decision at the end of the window:

- **Flip live after 4 sessions** — entry path and quote pacing proven,
  exit path trusted on shared code and tests.
- **Wait ~10 sessions, to around 4 Dec** — the full cycle including a
  dry-run exit proven before any real order.

### Before flipping to live — two steps, in one change

1. **Reset the book.** A dry run *writes* a book; simulated fills land in
   `quant.db` exactly as real ones would. By Wed 25 Nov it will hold
   positions opened across four different days, while the broker holds
   none — and `_preflight`'s reconciliation will halt the run. The halt
   is correct and does not self-heal.

   ```bash
   ssh ubuntu@192.18.155.102 'mv ~/robofolio/quant.db ~/robofolio/quant.db.dryrun'
   # then set ROBOFOLIO_DRY_RUN=false in ~/.env on that box
   ```

   The account was verified flat (zero positions) on 2026-11-20. Check it
   is still flat before flipping.

2. **Give it its own healthchecks.io check.** Reusing the signal box's
   URL would let a missed *signal* run look answered by a quant ping,
   which turns the dead-man's switch into a liability.

   **Done** — the two boxes carry distinct UUIDs and both ping. But the
   check still cannot notify anyone, which is a separate and larger
   problem; see "healthchecks.io has never delivered an alert"
   under Open questions.

---

## The research, and what it concluded

Four quant strategies were tested and none beat owning the universe.
Full detail lives in the `research/backtest.py` module docstring; the
transferable method is in `docs/research-findings-for-signal.md`, written
for the signal book.

| approach | verdict |
|---|---|
| short-horizon reversal, long-only | 11 of 12 grid cells negative; the positive cell moved when a data defect was fixed |
| same, sign-flipped | both tails lose |
| shorting extreme winners | +23% alpha but **−5% compounded**; worst position −200% of notional (AMC, 2021-05-25). Borrow is not the binding constraint, the squeeze tail is |
| 12-1 momentum, 1–3 month holds | right sign, controls help, costs negligible — and the entire edge sits in the final partial year |
| split-sample selection | **no cell positive in both halves** |

Three things worth carrying into any future work here:

1. **A price floor on an adjusted series does the opposite of its job.**
   It admits former microcaps, because a reverse split lifts their whole
   history over the threshold. One corpus name passed a $100 floor while
   really trading at $6 on five shares a day. Filter on dollar volume.
2. **An annualised mean is not what the account earns.** Three false
   positives in this project came from reading one. `research/backtest.py`
   now reports an `edge` column — compounded strategy path minus
   compounded passive path — because the two disagree in *sign* on these
   distributions.
3. **Sanity-check the benchmark before the strategy.** A 2.61%/yr
   equal-weighted US equity universe was the tell for the defect above,
   and it sat in the output for days before being chased.

The quant book's configuration (lookback 5, hold 10, 20 positions,
sector-neutral) is chosen for **consistency, not performance** — it was
the only cell approximately flat in both halves of the split sample
rather than swinging ten points. A consistent zero is a better control
arm than an inconsistent positive, because a divergence from the
backtest is then information about execution rather than noise about
alpha.

---

## Open questions

Closed since the first draft: the strategy is no longer idle (the
`buy_now` cause was found and corrected), `live_positions` field names
are verified (it reads `ticker` *or* `contractDesc` — the original only
read `ticker` and returned `{}`, which masked a second bug), and the
quant strategy now has both a design and a deployment.

### Carried, in rough order of how much they matter

**healthchecks.io has never delivered an alert, on either box.
Confirmed 2026-12-06 against the management API.** Both boxes have their
own distinct `ROBOFOLIO_HEALTHCHECK_URL` and both ping correctly.

**The first diagnosis of this was wrong about the cause**, and the
correction matters more than the original. It said no notification
channel was attached. An API read showed the opposite: a single `email`
integration `a8d12822…` exists and is attached to **every check on the
account**, including both robofolio checks. The channel is wired. It
does not deliver.

The evidence, from `GET /api/v3/checks/<uuid>/flips/` — healthchecks'
own record of state transitions:

    2026-12-06T05:17:21Z  up=1   restore ping
    2026-12-06T05:15:20Z  up=0   deliberate /fail, a clean up->down
    2026-12-06T04:36:06Z  up=1   restore ping
    2026-12-05T16:00:00Z  up=0   SCHEDULED, unprompted: 15:00 + 1h grace
    2026-12-01T04:41:34Z  up=1   first ever up

**Two genuine DOWN transitions with the email channel attached, and no
mail in the inbox**, while unrelated mail reached the same address
either side of both. The `degraded` signal session on 2026-11-16 pinged
`/fail` too (`_CLEAN_STATUSES` is only `("ok", "skipped")`), so this is
the third.

### Two hypotheses killed, and the cause is still open

- **"The integration is unconfirmed."** Wrong. Its status reads **Ready
  to deliver** (2026-12-06). It is confirmed and functional as far as
  healthchecks is concerned.
- **"It points at the wrong address."** Still open, because the address
  was never actually read. See below — the claim that it was the dotless
  variant came from a tool artifact, not from the integration.

### Gmail really does ignore dots, and the first evidence for it was bogus

Challenged and checked properly on 2026-12-06. The conclusion holds;
the reasoning behind it did not.

**Verified, three independent ways:**

1. Google's own help pages, twice: *"If your email is
   johnsmith@gmail.com, you own all dotted versions"* and
   *"johnsmith@gmail.com and j.o.h.n.s.m.i.t.h@gmail.com are the same
   address and go to one inbox."*
2. The documented exception, which does **not** apply here: *"If you
   use Gmail through work, school, or other organization… dots do
   change your address."* The account is `@gmail.com`, not Workspace.
3. A live send to the dotless form. Raw header
   `To: ryanxu282@gmail.com`, and the message landed with label
   `INBOX`. Subject `claude dot-test 06A4F2`, left in place so the
   result can be re-read.

**The retracted part. `toRecipients` from the Gmail connector strips
dots.** The digests were cited as proof that the dotless form delivers,
because the connector reported their recipient as `ryanxu282@gmail.com`.
The raw MIME says otherwise:

    Delivered-To: ryan.xu282@gmail.com
    To: ryan.xu282@gmail.com

and `ROBOFOLIO_RESEND_TO=ryan.xu282@gmail.com` on both boxes. So the
digests go to the **dotted** form; the dotless reading was the
connector normalising a field.

Two consequences:

- **Read `messageFormat=RAW` before asserting anything about an
  address.** The convenience field is normalised and will quietly agree
  with whatever you already believe.
- **The healthchecks integration's address is still unknown here.** It
  was inferred from the same artifact. If it is a dot variant it is
  harmless, per the above; if it is a different string — a dropped
  character, a wrong domain — it is the whole bug. Only the browser can
  say.

Also retract an unsupported claim made here earlier: "not in spam, not
in trash". **The Gmail connector cannot see spam** — it filters spam and
suspicious mail out before a search runs, so an empty result says
nothing about that folder. Spam is still a live hypothesis and has to be
checked by hand.

### What would discriminate

The check's own **Events log** in the browser, on the
`robofolio-quant` detail page, for the `2026-12-06T05:15:20Z` flip:

- it records a notification being sent → the failure is **delivery**
  (Gmail dropped or spam-filed it)
- it records nothing → the failure is **healthchecks-side**, and the
  attached-channel reading from the API is not the whole story

Plus **Send Test Notification** on the integration, which isolates "can
this channel deliver at all" from "do transitions trigger it". Neither
is exposed by the API.

### A methodological trap worth not repeating

The first `/fail` test was **void**, and it is not obvious why. It was
sent at ~04:30 on 2026-12-06, when the check had already been DOWN
since the 16:00 scheduled flip the previous day. **A `/fail` on an
already-down check notifies nothing, because notification follows a
state transition, not a ping.** The test looked conclusive and could
not have produced an email whatever the channel state.

The conclusion happened to survive, but on different evidence: the
unprompted 16:00 flip on 2026-12-05 was itself a valid natural
experiment that produced no mail. **Check `flips/` before trusting any
`/fail` test**, and confirm the check is `up` first.

**What to do — browser only:**

1. On the `robofolio-quant` check, read the **Events log** around
   `2026-12-06 05:15 UTC` and see whether a notification was sent.
2. Hit **Send Test Notification** on the email integration.
3. Check the Gmail **Spam** folder by hand, since the connector cannot.

The API exposes none of these three.

Both schedules are **already correct and need no attention**:

| check | schedule | why |
|---|---|---|
| `robofolio-signal` | cron `0 15 * * *` UTC, grace 3600 | runner is `0 15 * * *`, every day — was already right |
| `robofolio-quant` | cron `20 15 * * 1-5` UTC, grace 3600 | **set via the API 2026-12-06.** It was on `0 15 * * *` daily, which is what flipped it DOWN on the Saturday above and would have false-alarmed every weekend |

Then verify, in this order: read `flips/` to confirm the check is `up`,
send `/fail`, wait, check mail, restore with a plain ping. A configured
channel is not proof; a received email is.

**Until then the digest is the only channel known to deliver**, which is
why the supervisor now reports through it. The digest cannot cover the
case healthchecks exists for — Oracle reclaiming the box — as a dead box
sends no digest either.

**The hourly supervisor was failing into a log nobody read, and IBKR's
contract lookup is unstable.** `runner/supervise.py` runs `40 * * * *`
on both boxes and checks the invariants a run cannot see. Both cron
files claimed its exit code was "surfaced by the digest". Nothing read
that exit code — cron discards it — and the digest did not read its log
either, so for its first two days every result went nowhere.

Measured over the first 34 passes (2026-12-04 to 05): **8 failed.**
`conids` 7 times and `reconciliation` once, the latter on a bare
`HTTPError 500` from the gateway.

The important part is the shape of the conid failures. EQR, MMC and BK
each failed **three** passes and resolved correctly in others, and **the
last pass of each day was clean both days.** So the obvious design —
report the latest pass — would have printed "all ok" on both days while
hiding all of it. That is the same instability the cron file already
documented (MCD resolved to a CME futures contract in one audit and to
NYSE McDonald's an hour later), and it is why the check is hourly.

`checks_section` in `deploy/daily_digest.py` therefore aggregates the
whole day and prints a ratio per failing check: `conids 5/24` is an
unstable lookup, `24/24` is something broken. A failure also goes in the
subject line, because the subject is the only part of the mail that is
read every day.

**Not yet answered:** whether an intermittent conid failure can actually
reach an order. The supervisor only observes; `broker.resolve_conid` is
called again at run time, and whether it hit the bad ordering during the
10:20 window is not recorded anywhere.

What is known: all 20 rows in `fills` are 20 distinct symbols, and a
spot check on 2026-12-05 of NOW, HUBS, INTU and TJX had each resolving
to the right USD company on a US venue, at prices agreeing with Finnhub
to within the day's move. So no wrong-instrument fill has landed yet.
That is a sample of four, not an audit — **the run does not record the
conid it traded**, which is the gap worth closing, and it is one column
in `log_fill`.

**The signals service is still flaky, but one bad symbol no longer
costs the session.** 72 of 435 names were lost on 2026-11-19, and one
outage cost ADBE's stop during a recovery. There is still no retry or
backoff in `runner/signals.py`, so the frequency is unchanged — what
changed on 2026-11-30 is the blast radius.

A held symbol whose signal was unreachable used to abort the run, on
the reasoning that a position whose assessment is unknown cannot be
exited correctly. **That reasoning was wrong.** All three
price-and-date exits in `decide.position_exits` — stop, take-profit,
maximum hold — read only what is stored on the position plus a live
price, and the price comes from Finnhub, not from the signals service.
Aborting blocked exits it did not need to, for *every* position rather
than the one that failed. It cost 3 of 12 live sessions: CDNS 18 Nov
(503), IBM 25 Nov and MSFT 30 Nov (both `HTTP 429 from
finance-query.com`). On 30 Nov that meant ADBE and INTU were never
examined.

The session now degrades to **exits-only**: every exit is evaluated,
nothing is opened, and the run reports `degraded` so the monitor still
sees it. What an unreachable signal genuinely costs is the entry table
(`buy_now`, `add`) and the `avoid` exit, which is an assessment rather
than a property of the position.

One consequence worth knowing: a blind held name loses
`/entry.current_price` as a price fallback, so **Finnhub is its only
price source** — IBKR returns no price fields during trading on this
account. If both are down the run still stops, because `book.equity`
cannot mark the book and the kill switch would have no input. That is
correct and is tested.

Still open: retry with backoff in `runner/signals.py`. It would reduce
how often this triggers, but a 429 means we are already rate-limited,
so it needs care rather than a naive loop.

**The buy-zone hit rate drifted 1.0% → 36.8% over five days** and is
unexplained. `docs/research-findings-for-signal.md` proposes the test:
if the candidate count correlates with the index return, the entry rule
is measuring beta rather than opportunity — which is the same failure
mode that produced 60 qualifying candidates in a single market-wide
selloff.

**The quant book's exit path has never run live.** The dry-run window
did not exercise it, and nor has the live book yet — every position is
still inside its hold. It fires for the first time on **Mon 2026-12-14**,
when all 20 positions mature on the same session because they were all
opened 2026-12-02 and the hold counts calendar days. Twenty simultaneous
sells, first run, unattended. See "Where we left off".

**The USD margin debit is still there.** The account is CAD-base with
`autoFx` false, so FX was never actually removed from the experiment —
it was only made invisible. Converting CAD→USD once would remove it.

**IBKR Pro is still on Fixed, not Tiered.** This file says it is worth
~0.3 pp/yr at the quant book's turnover and ~0.1 pp at signal pace.
**`2026-11-16-quant-strategy-design.md` says Tiered ≈ Fixed for a
liquidity taker, which contradicts it**, and a `whatif` returned a $0.23
Tiered commission on 1 share — inconsistent with Fixed's $1.00 minimum
and never chased down. Resolve the contradiction before switching;
neither number has been verified against a real fill. User-owned task.

**The monorepo's `main` is ~264 files and 42k insertions behind the code
actually in production**, which lives on
`feature/technical-engine-hard-cutover`. Also unresolved: whether the
support fix belongs in `index.js` or Vincent's decision engine
(`CONSOLIDATED_DECISION = on`, `TECHNICAL_ENGINE_TIMEOUT = 8` in prod).

**A corpus refresh must write `full-us-common-v2`, not over `v1`.**
Adjusted prices are retroactively restated on every dividend (measured:
PFE 3.2%, KO 0.6%, AAPL 0.2%), so overwriting destroys the
reproducibility of every result measured against it. Whether the upload
path bumps the version is **unestablished and the failure is silent**.

**10 universe symbols no longer return bars** — `ANSS`, `DFS`, `CMA`,
`MMC`, `BK`, `K`, `SKX`, `CTRA`, `X`, `IPG`. Several look acquired or
renamed. `runner/universe.py` needs a prune.

**8 names are unlabelled by sector**, including `XOM` and `FDX`, because
`research/sectors.py` reads a single SEC quarter and a large annual
filer can miss it. Merging several quarters would fix it.

**The kill switch and `_flatten` have never executed live.** Both are
unit-tested; neither has fired in anger.

**Per-run NAV logging** from the design was never implemented, and
README.md's claim that it is remains wrong. The `runs` table added
2026-11-30 covers the strategy's own equity series but not the
*account* NAV, which is still the one independent cross-check on the
book.

### Execution metrics (added 2026-11-30)

Two additive tables, created by `init_schema` on every run, so a live
database picks them up with no migration. **Nothing in a decision
reads either one** — they are recording only, and any tuning they
inform is a human reading a number and setting an env var.

`fills`, one row per order: `quoted_price`, `limit_price`, `fill_price`,
`fill_source`, `quantity`, `commission`, and on closes `entry_price` and
`realized_pnl`.

`runs`, one row per session keyed by `run_date`: `status`,
`actions_taken`, `detail`, `equity`, `high_water_mark`, `uninvested`,
`positions`. Written in two halves that upsert, because the mark and the
outcome are known at different moments and a skipped day never computes
equity but must still leave a row — otherwise a deliberate no-op is
indistinguishable from a run that never happened.

Three things to know before reading these tables:

- **`fill_source` first, always.** `limit_fallback` means the broker
  reported no execution and the limit was recorded instead. A limit is
  a worst case, not a price paid; counting those rows as fills is the
  mistake that cost $31.75 on the first live day. `simulated` means
  dry-run.
- **`equity` is the pre-trade mark**, taken at step 7 at the same
  instant the kill switch reads it. So the series is comparable day to
  day at a fixed point in the session. `uninvested` and `positions` are
  from that same instant, not the end of the run.
- **`realized_pnl` is `(exit - entry) * qty - exit commission`.** The
  entry-side commission was already expensed against cash when the
  position opened; charging it again here would double-count it.

Why they exist: every performance number in this project had to be
reconstructed by hand from cash plus marks, because the quote, limit and
fill were only ever text in `runner.log`, the commission was applied to
cash and forgotten, and a closed position's row is *deleted* — which is
where realised P&L went. The run already held all of it.

**Auto-deploy, as of 2026-12-20.** This entry used to read "no
auto-deploy", and the reason it existed is the reason it changed: `git
push` and "the box is running that code" were unrelated events, which
already caused a scheduled run to use stale code.

`.github/workflows/deploy.yml` now runs `deploy/install.sh` against both
boxes on every merge to `main`, after re-running the suite on the merged
tree — a PR is only ever green against its own head, and `main` is what
ships. Deploying a *branch* is still a manual `deploy/install.sh`.

Three things to know:

- **It is inert until `ROBOFOLIO_DEPLOY_SSH_KEY` is set**, plus the
  `ROBOFOLIO_SIGNAL_HOST` and `ROBOFOLIO_QUANT_HOST` repository
  variables. Unconfigured, the job tests the merged tree, warns, and
  exits green. Check the Actions tab before assuming a merge reached a
  box.
- **A deploy does not clear a halt.** The halt flag lives in the
  strategy's own database and nothing in the workflow touches it. A box
  with a halted book stays halted after the fix deploys, and clearing it
  remains a deliberate manual step.
- **A merge can now land code on a box mid-session.** The runners fire at
  10:00 and 10:20 ET; nothing staggers a merge away from those windows.
  rsync replaces files under a process that has already imported them,
  so the exposure is small but not zero. Merging outside the trading
  window is the cheap mitigation; a time gate in the workflow is the
  real one, and is not built.

### Infrastructure assessed and deliberately not used

**The Mac mini** (`mac-mini.local`, ssh `mini-home`) is up as a home
server: macOS 12.7.6, 4 cores, 8 GB, 439 GB free. It does **not** need
Linux — PyPI still ships `macosx_10_9_x86_64` wheels for pandas and
numpy, so Homebrew is not in the path at all. The one blocker is that
its Python 3.9 cannot import this repository (PEP 604 unions are
evaluated at def time), which needs 3.12.8 from python.org. Steps are in
`docs/research-machine-setup.md`.

**Oracle Ampere A1 capacity exists in the Toronto tenancy** and is
provisionable, which is usually the blocked part. It is deliberately
unused: the live boxes were measured at 469 MB and 494 MB available with
zero OOM events and zero IBeam restarts over 3 weeks, so the 954 MB
envelope is not binding and the stdlib-only invariant is not a cost
being paid. The trigger that would reopen it is written down in
`docs/research-machine-setup.md`. Note also that a "parallel box proven
over days" is not possible for the live path — one IBKR session per
username means a second gateway signs the first out.

---

## Operating it

```bash
# deploy the SIGNAL box (syncs runner/, research/data/, deploy/, tools/)
./deploy/install.sh ubuntu@40.233.110.191

# deploy the QUANT box -- the second argument is not optional here
./deploy/install.sh ubuntu@192.18.155.102 robofolio-quant.cron

# run either by hand
ssh ubuntu@40.233.110.191  'cd ~/robofolio && set -a && . ~/.env && . ~/.env.signal && set +a && python3 -m runner.run --once'
ssh ubuntu@192.18.155.102 'cd ~/robofolio && set -a && . ~/.env && . ~/.env.quant && set +a && python3 -m runner.runquant --once'

# the logs -- digest.log only exists on the quant box now; the signal
# box's own job is deadman.log (see "The mail topology" below)
~/robofolio/{runner,price_probe,latency_probe,digest}.log
```

**`tools/` was added to the sync set 2026-12-20.** Before that,
`install.sh` copied only `runner/`, `research/data/` and `deploy/`, so
`tools/rebuild_book.py` -- the halted-book recovery tool -- had never
been deployed. It needs the IBKR gateway, which listens on each box's
own localhost, so the box is the only place it can run.

**Rebuilding a halted book.** The recovery tool reads `ROBOFOLIO_BOOK`,
`ROBOFOLIO_DB_PATH` and `ROBOFOLIO_ALLOCATION_USD`, all of which live in
`~/.env.<arm>`, not the shared `~/.env`. So it takes the same env
sourcing every other job does, and refuses outright without it rather
than rebuilding against a defaulted allocation and an unnamed book:

```bash
# dry run (the default) -- read the output before going further
ssh ubuntu@192.18.155.102 'cd ~/robofolio && set -a && . ~/.env && . ~/.env.quant && set +a && python3 tools/rebuild_book.py'

# then, and only then, write -- it backs the database up first
ssh ubuntu@192.18.155.102 'cd ~/robofolio && set -a && . ~/.env && . ~/.env.quant && set +a && python3 tools/rebuild_book.py --apply'
```

The first three lines of the output are the book, the database and the
allocation it is rebuilding against; the proposal is unreadable without
them. Clearing the halt flag afterwards is still a separate manual step,
by design.

**The cron file argument matters.** The two boxes have different marker
lines, and `install.sh` reads the markers back out of the file it was
given, so deploying one cannot delete the other's crontab block — and a
standalone probe block already on the quant box survives. Passing the
wrong file would point a box at the wrong strategy, which is why the
default is the signal one and the quant box must be named explicitly.

**Schedule** (UTC in cron, ET here; EST offsets):

| | signal box | quant box |
|---|---|---|
| runner | 10:00 daily | 10:20 weekdays |
| digest (the one email) | — (removed 2026-12-21) | 16:25 |
| dead-man | 16:45 (added 2026-12-21) | — |
| price probe | 09:35/10:05/12:00/15:55 | its own standalone block |
| latency probe | 09:45/11:00/15:30 | not installed |
| buy-zone probe | 10:45 | not installed — it queries the signals service |

**The mail topology changed 2026-12-21: two digests became one.** Both
boxes used to mail their own end-of-day digest; now only the quant box
does. `deploy/arm_summary.py` lets each box print its own arm's standing
as one line of JSON; the quant box's digest (`deploy/daily_digest.py`)
SSHes into the signal box over a forced command that can only print that
JSON, and renders both arms as rows in the single email the project now
sends — which box to collect from is `ROBOFOLIO_PEER_ARMS` in
`~/.env.quant`. The signal box sends nothing of its own any more; instead
`deploy/deadman.py` SSHes into the quant box (`ROBOFOLIO_DEADMAN_HOST` in
`~/.env.signal`) over a second forced command that can only print the
digest's own last-completed date, and mails only if today's date never
showed up.

**The cost this buys: a dead quant box now costs the only email.**
Before, a dead signal box still left the quant digest arriving, and vice
versa — two independent mail paths. Now there is one, and the quant box
is both the strategy's own runner and the sole collector for the mail
that reports on it. The dead-man exists entirely to make that single
point of failure *visible* rather than *silent* — a quant box that goes
dark produces no digest, and 20 minutes later the signal box's dead-man
mails to say so, on an independently-working channel. It cannot make the
digest arrive; it can only make its absence loud. Both forced-command
keys are pinned in the respective box's `authorized_keys` by hand — that
is an operator step, not something either script or this repo performs —
and each key can do nothing but print one line, which is what makes
granting it safe.

A consequence of the signal box no longer mailing, now half closed:
its own hourly `runner.supervise` checks reached no mail at all until
`arm_summary.summary()` started carrying the day's worst outcome, how
many of today's passes were not `ok` out of how many ran, and which
checks earned that outcome — aggregated over the whole day for the same
reason `daily_digest.checks_section` is, since the conid check fails
intermittently and heals before the day's last pass. `daily_digest`
renders the check names on the signal arm's scoreboard row (e.g.
`supervisor: warn drawdown`, worst-first when more than one fits) and
counts a real `fail` (never a `warn`, to avoid crying wolf through IBKR's
nightly maintenance window) into the subject as `SUPERVISOR FAIL`, the
same as a degraded or stale arm. **What this does not do:** only the
day's aggregate verdict crosses the wire, not per-check *detail* — a
reader learns `drawdown` is warning, not what the headroom actually is,
so the box is still where the numbers live. **The buy-zone probe's
output is a separate thing and is still entirely unmailed** — the
collector only ever pulls `arm-summary`, never the signal box's
`buy_zone_probe.log`; that log is still written and readable by hand, just
unread by default, and nothing in this change touches it. This was
flagged as open before the cutover — see "Where the supervisor's output
lands once the signal box stops mailing" in the design spec's Left to the
builder — and the supervisor half of that gap is what this change closes;
the buy-zone-probe half is still open.

**Why the 20-minute stagger is load-bearing.** Both books price every
order from Finnhub, because IBKR data is unentitled on the signal
account and `DPB` (delayed ~15 min) on the quant one. One Finnhub key
serves both, the free tier allows 60 calls/minute, and the signal box's
log already carries 42 rate-limit responses on its own. A rate-limited
quote returns `None`, and a `None` quote silently drops a candidate — so
a collision does not show up as an error, it shows up as a book that
quietly opened fewer positions than it chose to. Paced in code too, via
`QUOTE_PER_MINUTE` in `runner/runquant.py`.

**Verify on Python 3.12 before trusting a green local suite.** Both boxes
and CI run 3.12.3; a dev machine may well be newer, where PEP 649 defers
annotation evaluation and hides a whole class of import-time error. One
such bug reached `main` this way and would have broken the *signal* path
on the next deploy. `python3.12 -m unittest discover -s tests`.

**Clearing a tripped halt** is deliberately manual — see the README. The
kill switch has no programmatic un-halt, on purpose.

**Config** lives in `~/.env` on the box, never in git:
`IBEAM_ACCOUNT/PASSWORD`, `ROBOFOLIO_ACCOUNT_ID`,
`FINNHUB_KEY/RESEND_API_KEY/RESEND_FROM/RESEND_TO`.

**`ROBOFOLIO_DB_PATH` now belongs in `~/.env.<arm>`** (`~/.env.signal`,
`~/.env.quant`), not `~/.env` — see `deploy/env.arm.example`. Each cron
line sources both: `. ~/.env && . ~/.env.<arm> && ...`. It used to live
in the shared file; if it is left in both, whichever is sourced last
wins with no error, which is a silent way to point two arms at the same
book. `ROBOFOLIO_BOOK`, `ROBOFOLIO_PEER_DB_PATHS` and the sizing knobs
below live in the per-arm file too, for the same reason.

**`ROBOFOLIO_DRY_RUN` and `ROBOFOLIO_HEALTHCHECK_URL` are per-arm too.**
Dry-run because a new arm runs in dry-run on a box whose other arm trades
live (design step 6 requires exactly that for `trend`). The healthcheck
URL because one dead-man check for two arms masks a silently dead arm
behind its box-mate's OK ping, and a check's schedule can only match one
of the two run times — the design pairs `signal` at 10:00 with `trend` at
10:30. `ROBOFOLIO_PEER_ARMS` (quant box only) and `ROBOFOLIO_DEADMAN_HOST`
(signal box only) live in the per-arm file for the same reason — see
"The mail topology changed" above.

`ROBOFOLIO_DRY_RUN` is **`false` on both boxes** — the quant box since
2026-12-01 — so both place real paper orders. Only the exact string
`"false"` enables real orders; anything else, including a typo, is
dry-run.

The quant box additionally sets `ROBOFOLIO_ALLOCATION_USD=100000`,
`PER_POSITION_USD=5000` and its own
`ROBOFOLIO_DB_PATH`, now in `~/.env.quant`. It must never share a DB
path with the signal book — one book per strategy, or position
reconciliation halts both. The allocation matches what the backtest
measured rather than the signal book's $10,000: twenty $500 positions
would pay the $1.00 commission minimum as 0.2% a side, which is the
cost structure the research found fatal.

**Finnhub licence:** self-serve tiers are personal, non-commercial use.
Fine for a personal experiment; it does not follow this code if monetised.

---

### The BTC paper books

`runner/crypto.py`, on the quant box, 00:10 and 18:10 UTC every day. Three
$10,000 books on Kraken's paper engine: the 200-day trend rule, a 20-day
breakout, and buy-and-hold as the bar for both. Simulated money, no Kraken
account and no key; fees 0.8% and slippage 0.1% per fill. Each has a row in
the daily email.

- **Install once per box:** `~/robofolio/deploy/install_kraken_cli.sh`
  (version and checksum pinned).
- **Holdings:** Kraken's workspace under `~/robofolio/crypto/kraken-home`
  is the only record. The `.db` files beside it hold marks and fills.
- **Loss limit:** 60% from the peak, sticky, sells to cash; buy-and-hold has
  none. To clear one, delete `halt_flag` and `halt_reason` from that book's
  `state` table and lower `high_water_mark` to current equity.
- **Log:** `~/robofolio/crypto.log`.

### The noise books

An experiment in trading on crowd chatter alone, three $10,000 books on the
quant box, run at 15:50 UTC. The stock books skip days the market is shut.

| Book | Where | Buys | Sells | Compare with |
|---|---|---|---|---|
| `noise-stock` | IBKR paper, `runner/runnoise.py` | $1,000 each of stocks with at least 10 Reddit mentions, doubled in a day (ApeWisdom), biggest jump first, until cash runs out | mentions under half their peak | `spy-hold` |
| `spy-hold` | IBKR paper, `runner/runnoise.py` | SPY, once | never | |
| `noise-crypto` | simulated at Kraken prices, `runner/noise.py` | $1,000 each of coins on CoinGecko's trending list that Kraken trades | leaves the list | `btc-hold` |

- **The two stock books share the quant book's IBKR account.** IBKR shows one
  combined position per symbol. `ROBOFOLIO_PEER_DB_PATHS` in `~/.env.quant`
  must list both databases; `runnoise` refuses to run otherwise. A
  reconciliation failure in any of the three shows up in all three.
- **21:10 UTC, `runnoise --settle`:** books fills that landed after the run and
  unbooks buys that never filled, so neither can halt the quant book the next
  morning.
- **Not backtested.** No free history of either source was found.
- **Incomplete data trades nothing.** The book reads `degraded` in the email.
- **Loss limit:** 60% from the peak, sticky, sells to cash; `spy-hold` has none.
- **Records:** `~/robofolio/noise/*.db`. **Log:** `~/robofolio/noise.log`.

## The throwaway bits

`deploy/price_probe.py`, `deploy/latency_probe.py` and
`deploy/order_path_test.py` are diagnostics, not strategy.

**Both are now unscheduled, 2026-12-06.** They answered their
questions, and a probe that keeps running after its answer is in is a
line in a log nobody reads. The **latency probe** (3 runs/weekday):
no speed edge is reachable — order path p50 1,150 ms at the open
against 418 ms with the market shut. The **price probe** (7
runs/weekday across both boxes): the account is unentitled — no price
fields at all on the signal box during trading, `DPB` and ~15 min
delayed on the quant box. Neither drifts day to day; they change when a
market-data subscription is bought, which is an event we would know
about.

The scripts stay in `deploy/` and are cheap to run by hand. **11 of the
18 scheduled jobs across the two boxes were these two probes**, leaving 7. What
remains per box is the runner, the digest and the hourly supervisor,
plus the buy-zone probe on the signal box.

The **buy-zone probe is deliberately kept.** It measures a live rate
for the signal book's entry rule and the digest surfaces it as the
`near-sup` line, so unlike the other two it is still being read.

`order_path_test.py` was already unscheduled.

---

## Where we left off — 2026-12-06

Both boxes carry the current deployed tree, verified by `sha256sum` on
`deploy/daily_digest.py` at `a73c78d`. `install.sh` syncs only
`runner/`, `research/data/`, `deploy/` and — since 2026-12-20 — `tools/`,
so commits touching `docs/` or `research/*.py` leave the boxes correctly
behind `main` — check the deployed four, not the tip. A `tools/`-only
commit does now change the boxes. Nothing is mid-flight in the repo. Today is a Saturday; the next quant run is **Mon 2026-12-07
10:20 ET** and the next digest **16:25 ET** the same day.

### Waiting on a human — in order of how soon it bites

1. **The next deploy of either box must create `~/.env.<arm>` first.**
   `ROBOFOLIO_DB_PATH` (and `ROBOFOLIO_BOOK`, `ROBOFOLIO_PEER_DB_PATHS`,
   the sizing knobs) moved out of the shared `~/.env` into a per-arm
   file — `~/.env.signal` on the signal box, `~/.env.quant` on the
   quant box — copied from `deploy/env.arm.example` and filled in with
   each box's real values before the new cron lines run. Until that
   file exists, every job's `. ~/.env.<arm>` source fails closed (the
   `&&` chain stops before `python3` runs) rather than trading with a
   missing or wrong `ROBOFOLIO_DB_PATH`.

2. **healthchecks.io has never delivered an alert, and the cause is
   still unknown.** Browser only. The channel is attached to both
   checks and reads **Ready to deliver**, the address is deliverable
   (Gmail ignores the dot), and two genuine DOWN transitions still
   produced no mail — so both of the obvious explanations are dead. The
   three things that would discriminate are the check's Events log, a
   test notification, and the Spam folder; none is reachable from the
   API. Until it is solved the dead-man's switch cannot tell anyone
   anything, which is the single largest hole in the monitoring.
   **Both schedules are already correct**; the quant check was moved to
   cron `20 15 * * 1-5` UTC via the API on 2026-12-06. Full evidence,
   and the `/fail` trap that voided the first test, under
   "healthchecks.io has never delivered an alert" in Open questions.

3. **Mon 2026-12-14 — all 20 quant positions mature together.** The
   calendar-day hold means they were all opened 2026-12-02 and all hit
   `quant_hold_days` on the same session. This will be the **first ever
   execution of the max-hold exit on the quant book**, and it is 20
   simultaneous sells through a Finnhub-paced quote loop. Worth watching
   live rather than reading afterwards. A calendar reminder exists.

4. **IBKR Pro Fixed → Tiered: still undecided, and the file contradicts
   itself.** This document says ~0.3 pp/yr; the design spec says Tiered
   ≈ Fixed for a liquidity taker. A `whatif` returned a $0.23 Tiered
   commission on 1 share, which does not match Fixed's $1.00 minimum and
   was never chased down. Resolve the contradiction before acting; it
   affects the real accounts as well as the paper mirrors.

5. **A late recovery reads `fills` for coverage and the broker for
   prices.** Measured 2026-12-20: `broker.trades` returned 44 rows, and
   all 44 were the 2026-12-14 session — not the 2026-12-02 opens, not
   the 11th — while the local `fills` table covered all three (40 buys,
   19 sells). **What was measured is the coverage, not the rule:** 44
   rows, one session, six days after that session. That fits "the
   default window is one session" and "44 rows is the cap" as well as
   it fits any particular number of days, and `runner/broker.py:223`
   calls `/iserver/account/trades` with **no `days` parameter**, so
   what was observed is the gateway's default rather than its limit.
   Either way a recovery spanning more than one session cannot rely on
   it for coverage. (An earlier reading of *0 rows* was taken inside
   IBKR's nightly maintenance window, 23:45–00:45 ET, when the data
   endpoints return 503; it was evidence about the clock, not about
   reach.) `tools/rebuild_book.py` now
   merges the two — local table as the base, broker overlaid by ref so
   its price and commission win where it has a row — and prints what
   each source contributed. Now that `tools/` is deployed (see
   Operating it), that dry run is what to read before anyone clears the
   halt flag.

6. **The one-email cutover (2026-12-21) needs four things wired by hand
   before any of it actually works — two `authorized_keys` entries and
   two environment variables.** The code and cron side are done — see
   "The mail topology changed" under Operating it — but all four are
   deliberately operator steps, never generated or installed by this
   repo. Each key can do nothing but print one line, which is what makes
   granting it safe. Both variables live in a per-arm `~/.env.<arm>`
   file, which is outside git, so nothing in this repo sets them and
   nothing in CI can tell you they are missing.

   **Done 2026-12-21.** All four are wired and both channels verified by
   calling them the way the code calls them. The digest now renders
   `ARMS (2)` with no `PEERS UNSET`. The checklist stays below because it
   is the rebuild procedure if a box is ever replaced.

   **Step 0, which an earlier version of this item omitted entirely:**
   neither box had an SSH keypair, and neither had the other in
   `known_hosts`. They can reach each other on 22, but without the host
   key pinned the collector's `ssh` fails verification and the peer row
   reads "unreachable" with nothing explaining why. Run
   `ssh-keyscan -H <other-host> >> ~/.ssh/known_hosts` on each box first,
   and generate the keypair on the box that *initiates* the call: quant
   initiates step 1, signal initiates step 2.

   **The checklist, in order:**

   1. On the **signal** box, pin a key to a `command=` equivalent to
      running `deploy/arm_summary.py` with `~/.env` and `~/.env.signal`
      sourced. The quant box's collector calls it as `ssh <signal-host>
      arm-summary` — the forced command ignores that argument and runs
      the pinned one regardless, so the literal text the client sends
      does not matter.
   2. On the **quant** box, pin a key to a `command=` equivalent to
      `grep 'digest for ' ~/robofolio/digest.log | tail -n 5`. **Five,
      not one.** `deadman.last_digest_date` keeps only the lines with
      `sent=True`, so if the newest line happened to be a retry whose
      send failed, `tail -n 1` would return nothing matching and the
      dead-man would cry "no digest delivered" on a day the mail did
      arrive. The extra lines cost nothing and remove that failure. The
      signal box's dead-man calls it as `ssh <quant-host> digest-marker`,
      same forced-command rule.
   3. On the **quant** box, set `ROBOFOLIO_PEER_ARMS=<signal-host>:signal`
      in `~/.env.quant`. Comma-separated `host:arm` pairs; the `arm` half
      is only used to label the row when that host cannot be reached at
      all. **Without this the collector has no peers to collect** — step
      1's key is never called.
   4. On the **signal** box, set `ROBOFOLIO_DEADMAN_HOST=<quant-host>` in
      `~/.env.signal`. **Without this the dead-man has nothing to
      watch** — step 2's key is never called.

   **What each missing piece actually looks like** (an earlier version of
   this item was wrong about the first one, which is why it is spelled
   out):

   - No `ROBOFOLIO_PEER_ARMS` (step 3): the peer row does not read
     "unreachable" — there is **no peer row at all**. Since 2026-12-21
     the digest says `PEERS NOT CONFIGURED` in the ARMS block and
     `PEERS UNSET` in the subject, precisely so this cannot look like a
     clean single-arm day. Before that fix it mailed a complete-looking
     digest with the signal arm silently absent while it traded live.
   - No `ROBOFOLIO_DEADMAN_HOST` (step 4): the dead-man logs that it is
     unset and exits **without mailing**. It does not cry "DIGEST NOT
     SEEN" — a daily false alarm during setup, on the one channel that
     works, is how a reader is trained to stop looking. The missing
     setting surfaces in the collector's own email instead.
   - Key missing but variable set (steps 1/2 without 3/4 done first, or a
     rejected key): *that* is when the peer row reads "unreachable" and
     the dead-man mails "no digest delivered today" — loud, correct, and
     pointing at the right machine.

   Still outstanding after the 2026-12-21 wiring: **confirm a real email
   arrives** with both arms as rows (the render was verified, the
   delivery was not), and **verify the dead-man by actually suppressing
   a digest**. A configured channel is not proof, and this project has one
   alerting channel (healthchecks.io, item 2 above) that has never once
   delivered — the whole reason this dead-man exists is to not repeat
   that with the only remaining email.

### Settled in this pass, so nobody re-opens it

- **`tif: DAY` means `CLOSE`** on this gateway — verified against a real
  order, not documentation. We expire at the close and carry no overnight
  exposure. **And there is no verified route to the overnight session:**
  `exchange: IBEOS` and `outsideRth: true` are silently ignored. See
  `docs/superpowers/specs/2026-12-06-trading-hours-and-overnight-routing.md`,
  including the one result there with a shelf life.
- **The 15% stop's effect is unmeasurable from daily bars** — a 12-point
  bracket straddling the no-stop case, and the optimistic end is known
  wrong. Section in `research/backtest.py`.
- **The supervisor now reports through the digest**, aggregating the day
  rather than sampling the latest pass. Originally true only on the
  quant box since 2026-12-21's cutover, which left the signal box's own
  hourly checks in no mail at all; `arm_summary.summary()` now carries
  the signal box's day-aggregate verdict -- outcome, fail count, and
  which checks earned it, not their numeric detail -- to the quant
  box's scoreboard row and subject, closing that half of the gap. The
  buy-zone probe's own output is unaffected and still reaches no mail.
  See item 6 above and "The mail topology changed" under Operating it.

### Known-failing, accepted for now

`conids` fails intermittently — EQR, MMC and BK each failed 3 of 24
passes and resolved correctly in others. It is IBKR's secdef hit
ordering, not our code, and `_usd_stock` already discriminates on
currency. The digest will now say so every day. **The gap worth closing
is that the run does not record the conid it traded**, so an
intermittent failure that reached an order could not be proven after
the fact. One column in `log_fill`.

### Still carried from before, unchanged

`runner/signals.py` has no retry or backoff; the dead tickers in
`runner/universe.py` are unpruned; the error class per failure is
unlogged. v3 of the corpus is **local-only on the mini**, not in R2
(bucket at 4.98 of 8 GiB). There is no cron on the mini for Option B or
the corpus refresh — both are run by hand.
