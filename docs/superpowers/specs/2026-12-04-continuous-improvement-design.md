# Continuous improvement: options, hosting, and sequencing

Written 2026-12-04. Records four options for a service that runs
continuously and improves the book over time, so the choice between them
is a decision rather than a default. **Option A is being built now**; the
rest are recorded, not committed.

## The constraint that shapes all four

The research tested four strategies and found **no configuration
positive in both halves** of the split sample. The configuration running
live was chosen for being *approximately flat in both halves*, not for
being good.

So the default behaviour of any auto-tuner here is to **chase noise**.
That is not a reason to avoid building one. It is the thing the design
has to defend against, and it is what separates the options below: A and
B produce evidence, C acts on it, D models it.

A second constraint, measured rather than assumed: the strategy holds 10
periods, so a year yields roughly **25 non-overlapping observations**.
The scarce resource is observations per parameter tested, not rows of
data. Adding history while also widening a grid search makes overfitting
*more* likely, not less.

---

## Option A — a supervisor that verifies and corrects (BUILDING NOW)

Hourly, off market time. Every item below is something that actually
went wrong in the week of 2026-11-30:

- **Re-run the conid audit.** IBKR's `secdef/search` hit ordering is
  *unstable*: `MCD` resolved to the CME EMicro CAD/USD contract in one
  audit and to NYSE McDonald's an hour later, same request. 33-37 of 435
  symbols had a non-stock first hit before the fix. This is the single
  highest-value check in the system, because the failure mode is buying
  the wrong instrument.
- **Reconcile book against broker**, rather than discovering a mismatch
  at 10:20 when it halts the run.
- **Track the `limit_fallback` rate.** When the executions endpoint lags,
  the book records the limit instead of the fill and the cost data
  silently degrades. Three of the first 20 live orders were fallbacks.
- **Universe health**: dead tickers to prune, new 404s appearing.
- **Config invariants**: `DRY_RUN`, allocation, per-position size,
  position cap, healthcheck URL present.
- **Drawdown headroom** against the 10% kill switch.

Not machine learning. It is, literally, a thing that corrects itself —
and it targets where the losses have actually come from. Needs no new
data and no new host.

**Why it runs on the trading boxes rather than centrally.** The checks
need the IBKR gateway, which listens on each box's localhost. Running
there needs no new credentials and no ssh fan-out. It respects the
stdlib-only invariant, and it is a short-lived cron process rather than
a daemon — README records that a background task was OOM-killed on these
954 MB boxes once already.

## Option B — nightly walk-forward re-validation

Each night: pull the day's bars, re-run the backtest grid on a rolling
window, run the split-sample, and emit a verdict — *"the configured cell
is still approximately flat"* or *"it has drifted, here is the
evidence."* Output is a recommendation with numbers, delivered as an
alert or a pull request. **Nothing auto-applies.**

This is the honest version of continuous learning: it learns *about* the
strategy and reports. Requires the corpus refresh
(`2026-12-04-corpus-refresh`, blocked on the holdout decision) because
the corpus currently stops 2026-07-10 and cannot see the live period at
all.

## Option C — auto-apply, behind gates

Option B, but it writes the parameter and redeploys when a change clears
every gate:

- The improvement holds in **both** split halves
- It exceeds a noise floor from a block bootstrap over periods
- Only allowlisted parameters — `quant_lookback`, `quant_hold_days`,
  `limit_slippage`, `max_positions` — each hard-bounded
- At most one change per N days
- Automatic rollback if live drawdown worsens after a change

The gates are the entire difference between self-improving and
self-deluding. Take this step only after watching B be right for a
while.

## Option D — a learned model

Fit daily on features and predict next-day returns. Recorded for
completeness and ranked last: at ~25 independent observations a year
against a measured ~zero effect, it is the most likely of the four to
produce confident nonsense. Revisit only if B or C surfaces a signal
worth modelling.

---

## Hosting

**Oracle A1.Flex (up to 4 OCPU / 24 GB, splittable) is the right host
for B, C and D.** Same tenancy as the live boxes, always on, and 24 GB
comfortably holds pandas plus the 1.6 GB corpus. Suggested split: 2 OCPU
/ 12 GB for research, the rest spare.

**The Mac mini works as a fallback** (4 cores, 8 GB, 439 GB free) but
adds home power, network and ISP as failure modes. As of 2026-12-03 it
has Python 3.12.16 via `uv` but no repo clone, no packages, no corpus,
and its `ssh mini` alias resolved to a Tailscale name that did not
resolve when the laptop was off the tailnet. Fixed 2026-12-05 -- see
"Reaching the mini" in docs/research-machine-setup.md.

**Not the trading boxes**, for anything beyond Option A. They are 954 MB
with ~475 MB free, and `runner/` is stdlib-only precisely so it fits.

### The hard line

    research host  ->  computes  ->  proposed config  ->  gate
                   ->  env var on the trading box  ->  runner reads env

The research host **never places an order**. It writes parameters; the
runner reads them. `runner/` stays stdlib-only and no model object ever
enters the trading path. Every applied change leaves a row recording
what changed, why, and on what evidence — so when it does something
foolish, the reason is visible.

## Sequencing

| step | gate |
|---|---|
| **A** now | nothing; independent of the corpus |
| **B** next | the corpus refresh to `full-us-common-v2` |
| **C** after | a couple of months of B's recommendations, eyeballed |
| **D** maybe | only if B or C finds a signal worth modelling |

A and B together already give a system that runs continuously, catches
its own breakage, and reports nightly on whether the strategy still
behaves. C is the step that removes the human, and it is much safer
taken after watching B be right.
