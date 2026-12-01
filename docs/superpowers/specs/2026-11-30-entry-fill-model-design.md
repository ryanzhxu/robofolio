# Entry fill model from the corpus — abandoned, and why

Written 2026-11-30. **This is a negative result, not a plan.** It was
drafted as a design, failed its builder review on a premise error, and
is kept so the next session does not rediscover it.

The question it tried to answer is still open and still worth answering.
What changed is where the answer has to come from.

## The question

The quant book prices every order at a live quote plus a flat
`limit_slippage` of `0.002` — 20 bps. That number has never been
measured. The book holds 10 sessions, so ~25 round trips a year; if the
offset were paid on both sides that would be ~10 pp/yr against a
strategy the research found approximately edgeless. Worth checking.

The plan was to measure it against the existing corpus
(`~/Developer/finance-monorepo/backtesting/cache/free_price`: 4,638
files, 1.6 GB, `date,open,high,low,close,volume`, ~9,200 rows per name).
`research/backtest.py` loads only `close` and `close x volume`, so every
backtested trade executes at the close with no fill model at all — the
highs and lows sit there unread. Simulate limits at a grid of offsets,
fill when the day's range reaches them, report cost and fill rate.

## Why it does not work

### 1. The offset is a cap, not a cost — this is fatal

`runner/decide.py:95` says it outright:

> This does not mean overpaying. A buy limit above the ask executes *at
> the ask*; the limit is a worst-case cap, not the price paid.

And `runner/broker.py:148` has the measurement:

> the book recorded the *limit* price, but a limit is a worst case, not a
> fill. Measured on the first live day, every one of four orders filled
> better than its limit -- by 0.19% to 1.03%

All eight recorded fills beat their limits, several by more than the
entire 20 bps under study. The project had already found this and fixed
it — that is why the broker is authoritative on fill price, and the
$31.75 of day-one drift is the record of the same mistake.

A corpus study must assume *some* fill price. Daily bars give only a
range: somewhere between the limit and the day's low. Assuming the limit
makes the cost column an accounting artefact rather than a cost.

### 2. The conservative assumption runs the wrong way

Assuming fill-at-limit was chosen as the safe direction. It is not. A
loose limit's true fill is much better than its limit; a tight limit's
true fill sits close to it. So fill-at-limit penalises loose offsets more
than tight ones and **exaggerates** the benefit of tightening. The
"lower bound" framing was backwards.

### 3. Selection and the fill gate are the same event

With `skip=0`, `run` ranks on `close(entry_day)` and the proposed fill
gate is `low(entry_day) <= limit`. Same bar. "Fell during day t" and
"ranked at the bottom of a reversal book" are one realized intraday
move, and the coupling strengthens as the limit tightens — so the
contamination lands exactly on the adverse-selection estimate the study
existed to produce. Decoupling means ranking on `close(t-1)`, which is
no longer the configuration the split sample validated.

### 4. The reference price is a different parameter

The corpus offers the open; the live limit is priced off a quote taken
30-50 minutes later at 10:20 ET. On a 20-name reversal book the
open-to-mid-morning drift is plausibly the size of the whole grid, so an
offset against the open does not translate into `limit_slippage` without
intraday data the corpus does not have.

### 5. The exit side is degenerate

Live `sell_limit` is `price * (1 - slippage)`. Mirroring it makes
`high(t) >= limit` true by construction for every non-negative offset, so
the exit column would read 100% throughout.

## What is still true and still useful

**The corpus is fine; the question is wrong for it.** One narrow study
*is* sound and cheap: the distribution of intraday dips below the open,
over 36 years. No strategy, no look-ahead, no fill assumption. It bounds
what a dip-demanding limit could ever achieve. It cannot set
`limit_slippage`.

**The parameter has to be measured live.** The only thing that answers
it is realized fill versus the decision quote, and the broker already
reports both — the database just threw them away. That is what the
`fills` and `runs` tables added on 2026-11-30 now keep; see
HANDOFF.md → "Execution metrics". Expect weeks of orders before the
offset question has an answer, and read `fill_source` before trusting
any row.

## The lesson, for the "Where I was wrong" pile

Two measured facts were sitting in the repo — `decide.py`'s docstring
and `broker.py`'s eight fills — and the design contradicted both. The
tell was available before any code was written: HANDOFF already records
that reading the limit as the price paid cost $31.75 on day one. **A
design that contradicts a measurement already in the repo is wrong
before it is built**; grep the thing you are about to assume.

It was caught by a fresh reviewer reading the document against the code,
which cost one subagent and no implementation.
