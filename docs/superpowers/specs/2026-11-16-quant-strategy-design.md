# Quant strategy — design

Written 2026-11-16, revised the same day after a builder-check review
found six substantive errors. Corrections are marked inline rather than
silently folded in, because several were the kind of plausible-sounding
claim that gets re-derived.

The second of two independent experiments. The first (signal) is in
`2026-11-11-daily-paper-trading-runner-design.md` and
`2026-11-15-near-support-buy-zone-screen-design.md`; it began trading on
2026-11-16.

## Intent

Two experiments, deliberately disjoint, so each has its own attributable
result:

- **signal** — narrative and fundamental. Business conditions, news,
  politics, conflict, macro metrics. Mid-to-long-term holds. Expected to
  sit out most days, and does.
- **quant** — purely technical. No story, no fundamentals. A statistical
  pattern, or nothing.

Separate accounts (`DUR349510` vs `DUR304183`), boxes, books and
allocations. If one is up and the other down, that must be legible
without disentangling anything.

## The premise this document had to revise

The original instruction was *"extreme frequencies and volumes to
maximize gains"* — quant as a high-frequency book. Research on 2026-11-16
established that this does not scale down to our size. Recorded with the
reasoning, because the conclusion is counter-intuitive and will otherwise
be re-proposed.

**The load-bearing argument is convergence, not cost.** Virtu "profitably
exited 49% of [its] overall positions" yet had "only one overall losing
trading day during a period of 1,485 trading days" (IPO prospectus). A
coin flip per trade, converted into near-certainty per day by repetition
across 50,000+ instruments and ~5.3M trades/day. We would take ~5
positions a day: **the coin flip without the convergence.** A near-50%
hit rate is survivable for them and ruinous for us. Quant therefore needs
a high per-trade edge at low frequency — the inverse of the HFT profile.

> **Correction.** An earlier draft led with "our cost per trade ($1.00)
> exceeds the best firm in the world's revenue per trade ($0.33)." The
> arithmetic is right but the units are not comparable: Virtu's $0.33 is
> revenue on a tiny per-trade notional, ours is cost on $2,000–$20,000.
> In basis points — the only comparable unit — $1.00 on $20,000 is 0.5bp,
> which is not obviously worse than theirs. The conclusion survives on
> the convergence argument above; the per-trade comparison does not and
> has been dropped.

**Turnover is the dominant cost driver, but the ceiling is not a
constant.** Novy-Marx & Velikov found almost nothing survives above ~50%
one-sided monthly turnover; Frazzini, Israel & Moskowitz found annual
drag of 1.46% at 50% turnover rising to 6.75% at 305%. Both measured
institutions paying 18–24bp per trade.

> **Correction.** An earlier draft imported the 50% ceiling unadjusted —
> the exact category error it warned about two paragraphs earlier. That
> ceiling is a function of per-trade cost. Reconstructing FIM's figures:
> 50% × 12 × 24bp ≈ 1.44%/yr, matching their reported 1.46%. Substituting
> our measured ~1.3bp per side gives ≈0.09%/yr at the same turnover, and
> the turnover that would cost *us* 1.46%/yr is roughly **400–750%
> one-sided monthly** — a holding period of days, not months. **The
> turnover budget must be derived from our own costs, not imported.**

**Latency is not the binding constraint, and that is the useful finding.**
The published threshold for winning a latency race is a modal 5–10
**microsecond** margin; our order path is 1,150,000µs. But race profits
saturate by ~10 seconds (0.31bp at 1ms → 1.20bp at 10s → flat 1.25bp at
100s) and the entire arms-race prize is a ~0.5bp tax on volume. A
days-to-weeks signal is a *different* signal, not a slower one, and
colocated racers hold no structural advantage over it. Peer-reviewed:
"If their trading frequency is days or even longer, it is debatable
whether they should directly pay attention to latency costs."

**Market impact is not our problem — the square-root law favours small
accounts.** At ~1e-5 of ADV a $2k–$20k order incurs well under 1bp of
impact, against the 10–13bp mean implementation shortfall institutions
pay on ~$700k orders at ~1% of ADV. Our entire disadvantage is the
per-order floor and the spread.

**The banks are not a model.** Volcker bans principal trading for
short-term resale or short-term price movements; Goldman's FY2011 10-K
states it "liquidated substantially all of our Principal Strategies and
global macro proprietary trading positions." What remains is market
making bounded by client demand plus **agency** execution algos, which
Virtu's 10-K describes as earning "commissions when transacting as an
agent" to minimize the *client's* costs. Not alpha.

**Of the four distinct businesses, one is a prediction business:**
statistical arbitrage / relative value. The canonical result (Gatev,
Goetzmann & Rouwenhorst) earns ~12% annualized excess returns from
**daily closing data with six-month trading periods** — no intraday feed,
no colocation.

## Goals

- A second, independently attributable, purely technical edge.
- Cost-viable at *measured* costs, not zero-cost assumptions.
- Fully autonomous. Zero human in the loop.
- Reuse what is genuinely strategy-agnostic, without destabilising signal.

## Non-goals

- HFT, market making, any sub-second activity.
- Any fundamental, news, narrative or macro input — that is signal's
  experiment, and overlap destroys attribution for both.
- Changes to the signal strategy's behaviour.
- Real money. Live readiness is tracked separately; the open blocker is
  that live IBKR accounts generally require second-factor approval, which
  an unattended box cannot provide.

## Anti-goals

- **Frequency pursued as a goal.** It is a cost.
- **A backtest that ignores commission and spread.** At these sizes costs
  frequently *are* the result.
- **Copying HFT or bank infrastructure.** Colocation alone is ~$200k/year
  at NYSE's published rates, for access to a 0.5bp prize we cannot reach.
- **A human approval gate.**
- **Shared state with signal** that makes attribution ambiguous.

## Constraints (measured)

- **Commission is a per-share rate with a floor, not a flat fee.** IBKR
  Pro Fixed is $0.005/share, minimum $1.00/order. Above the floor,
  commission in bp is **50/P per side and independent of position size**:

  | share price | round trip, $20k position |
  |---|---|
  | $200 | 0.5bp |
  | $100 | 1.0bp |
  | $50 | 2.0bp |
  | $20 | 5.0bp |

  > **Correction.** An earlier draft claimed "the $1.00 floor is 10bp at
  > $2,000 and 1bp at $20,000" unconditionally and called position size
  > "the single highest-leverage decision." That holds **only at ≥$100 a
  > share**. On a $20 stock, scaling 10× buys 5bp→2.5bp, not 5bp→0.5bp.
  > **Size and share price are jointly load-bearing**; size alone is not.

  Tiered's $0.35 is likewise a *minimum* ($0.0035/share) and unbundles
  exchange/SEC/FINRA fees that Fixed includes, so taking liquidity on
  Tiered lands near Fixed rather than 2.4× cheaper. Posting liquidity is
  where Tiered wins.

- **Order path** p50 1150ms in session, ~418ms when shut.
- **The signals service degrades under volume** — 125 of 435 names
  returned 500/503 sequentially, worse in parallel. Shared with signal.
- **Finnhub** free tier ~60 calls/minute, licensed personal and
  non-commercial. Signal already issues ~435 quote calls per run against
  that limit; a shared key means the two boxes contend and both degrade
  silently to stale prices.
- Robofolio is **stdlib-only**, Python 3.12, no venv on the box.
- `DUR349510` holds ~$1,000,106 on a **CAD base with `autoFx` false**,
  and fractional trading is denied on that account.
- The quant box has **no robofolio code on it**. `deploy/install.sh` must
  not be run there unmodified: it installs the full cron block and would
  start the *signal* strategy trading against the quant account.
- A market-data probe **is** installed there, in its own cron block
  (09:45/11:00/14:00/15:45 ET), but it was installed after Monday's
  windows had passed, so **first data arrives Tuesday 2026-11-17**. That
  block exists only on the box and is not in the repo — undocumented
  infrastructure that should be brought into version control.

> **Correction.** An earlier draft called the quant box's delayed `DPB`
> feed "the one genuinely disqualifying tier." That is overstated and
> inconsistent with the live system: the *signal* box returns **no price
> fields at all** mid-session and trades anyway, because `_resolve_price`
> puts Finnhub first and IBKR second by design. The quant box's `DPB`
> feed ticks with bid/ask and is therefore the **better**-provisioned of
> the two. The real precondition is Finnhub coverage and quota, not the
> IBKR entitlement flag.

## Decisions, and why

**Horizon: days to a few weeks.** Above the ~10-second regime where
latency infrastructure competes, below signal's months.

**Turnover budget: derived, not imported.** At ~1.3bp per side, a 4-day
average holding period (~400% one-sided monthly) costs roughly 1.2%/yr —
comparable to what institutions accept at 50%. The budget is therefore
set at **≤400% one-sided monthly**, consistent with the days-to-weeks
horizon.

> **Correction.** An earlier draft set this at ≤50% monthly while also
> specifying a days-to-weeks horizon. Those are incompatible — 50% monthly
> implies a ~2-month hold — and since the doc says turnover is fixed
> before the signal is specified, the contradiction would have propagated
> straight into the signal spec.

**Long-only for v1, with a beta control in the verification.** `book.py`
raises on any sell exceeding the holding and `equity()` has no borrow
cost, short proceeds or margin; `Action.kind` is only `open`/`close`.
Shorting would require redesigning the book, the solvency guard,
reconciliation and the kill switch's notional measure — and would
collapse the reuse premise. **My call, not the user's.** The consequence
is that "buy the loser of a pair" long-only *is* partly directional, so
the backtest must show the edge survives a market-beta control rather
than assuming relative value is beta-neutral.

**Position size ≥ $20,000 *and* a share-price floor near $100.** Jointly,
not separately — see the correction above. The proposed allocation is
**$100,000 across 5 positions**, deliberately diverging from signal's
$10,000: at $2,000 a position the experiment measures our commission
schedule rather than the strategy. The floor shrinks the universe
sharply and interacts with pair construction, which is a real cost of
this choice.

**Do not refactor `run.py` yet.** It is not strategy-agnostic: `_wire`
hardcodes `screen=lambda: list(universe.UNIVERSE)`, the main loop applies
`nearsupport.corrected_assessment` unconditionally, `Deps.entry` is typed
to signal's `/entry` contract, `decide` is the assessment table, and
`_signal_health` still carries stale "exactly 20 names" text. Signal is
live, holds four positions, runs with `DRY_RUN=false`, has an **unproven
exit path**, and there is no auto-deploy. Quant therefore starts as a
**separate entry point reusing the genuinely shared modules**
(`book`, `killswitch`, `calendar`, `store`, `http`, `notify`, `monitor`,
most of `broker`) and converges with `run.py` only after signal has
completed a round trip. **My call.**

> **Correction.** An earlier draft said the runner, digest and broker
> client were "all strategy-agnostic and already battle-tested against a
> live account." The runner and digest are not strategy-agnostic, and
> "battle-tested" was one day old — of five orders, four filled, one
> failed on an unparseable response, the run exited `degraded` from a
> wrong field name, and four PRs of fixes landed that same day.

**Risk controls are quant-only until signal has a round trip**, then
promoted to shared if they prove out. Three of the four are **net-new
builds**, not imports:

| Control | Status |
|---|---|
| Block rather than alert | exists (`killswitch.is_halted`, re-checked before every order) |
| Book-vs-broker reconciliation | exists, and has already caught a real bug |
| Atomic cancel-all + block-new | **net-new** — there is no order-cancel path anywhere in the codebase; `_flatten` places new SELL orders and cannot cancel resting BUYs |
| Limits including open orders | **net-new** — nothing persists submitted-but-unfilled orders; mitigated only by hard-coded `tif="DAY"` |
| Cumulative-notional trip | **net-new** — the halt is drawdown-based |
| Manual re-arm with a stated reason | **net-new** — clearing is an undocumented SQLite edit with no reason field |

## Open questions for the user

1. **Where do historical daily bars come from?** Every candidate signal
   needs a rolling window of daily closes across hundreds of names, for
   the backtest *and* every live run. Finnhub's free tier serves quotes,
   not candles, and `runner/finnhub.py` only uses quotes. The options are
   a paid provider (breaks the no-new-paid-services constraint), caching
   bars daily on the box (a new persistent dataset plus a multi-month
   warm-up before the signal can fire at all), or allowing third-party
   libraries in the backtest but not the live runner (two codebases and a
   reconciliation obligation). This is the critical path and I cannot
   pick it for you.
2. **Allocation currency and settlement at 10× scale.** The account is
   CAD-base with `autoFx` false. Signal's $2,000 USD buys settled
   cleanly; whether $20,000 does, or needs an explicit FX step, is
   unverified.
3. **Block quant on signal's first round trip, or run them in parallel?**
   The exit path is unproven on the strategy already trading. Finding its
   bugs with one account is cheaper than with two — but it also delays
   quant indefinitely if signal holds its positions for weeks.

## Left to the builder

- **The signal itself**: paired peer, sector-neutral residual,
  moving-average deviation, or PCA residual.
- Quant's universe, and whether it overlaps signal's 435 names. Overlap
  of *names* is permitted; overlap of *reasoning* is not.
- Whether to post liquidity and earn a rebate rather than cross the
  spread. Institutional market makers fill ~78–80% passively; we cross on
  purpose to guarantee fills, which at a days-to-weeks horizon is likely
  the wrong trade-off.
- Whether quant may call the signals service at all, given it is signal's
  own input and fails on ~29% of names.
- Whether Finnhub needs a second key, to avoid quota contention.
- One digest or two. `daily_digest.py` is strictly box-local
  (`HOME = Path.home() / "robofolio"`, fixed `SOURCES`, local gateway), so
  one combined digest needs a cross-box aggregation point — new shared
  infrastructure, against the no-shared-state anti-goal. Two independent
  digests satisfy the attribution requirement trivially.

## Verification

Done when:

1. Costs are modelled at **our** measured values before the first paper
   order, and the backtest's implied turnover is stated as a number.
2. The strategy clears its own cost drag with margin, not marginally,
   against the derived budget above.
3. The edge survives a **market-beta control**, given v1 is long-only.
4. One complete round trip executes — entry *and* exit — with the book
   reconciling against the broker on actual fills and commissions.
5. Attribution is demonstrated: a day's result traceable to one
   experiment without manual reconstruction.
6. The quant box's market-data situation is settled **in-session**. The
   November finding that the signal box had "no entitlement" was itself
   produced by checking outside market hours.
