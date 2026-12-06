# Corpus refresh to v2, and the holdout rule

Written 2026-12-04, while the refresh was running.

## Why a refresh at all

The corpus stopped at **2026-07-10** in every file (399 of 400 sampled).
So nothing after that date could be tested — including the entire period
the live book has been trading. The quant book went live 2026-12-02
against a configuration validated on data ending five months earlier.

## Why it must be a new copy, never an overwrite

Adjusted prices are retroactively restated on every dividend. Measured
2026-12-04, same symbol, same date, two vintages:

    KMI close 2026-07-13:   v1 corpus 32.2400   fresh fetch 31.6604   (-1.80%)

So a vintage is a **point-in-time artifact**: the only thing that can
reproduce a result measured against it. Overwriting `full-us-common-v1`
would silently destroy the reproducibility of every result this project
believes, including the split-sample that chose the live configuration.

### What the upload path actually does

HANDOFF recorded this as "unestablished, and the failure is silent and
irreversible." Resolved by probe on 2026-12-04 — it is narrower than
that:

- `upload_verified_plan` **skips objects whose content already matches**,
  is **storage-guarded** (8 GiB default), and **checksum-verifies** every
  object after writing.
- It is **dry-run by default**: without `--upload` it prints every key
  and sha256 and does nothing.
- But there is **no version logic at all**. The prefix comes from
  `--key-prefix` / `--run-id`, operator-supplied strings. Nothing
  increments.
- And `_matches_remote_object` skips only *identical* content. On a
  refresh the content differs by construction, so every object is
  classified changed and **overwritten**.

Probed end to end against the live bucket: wrote two objects to a
throwaway prefix, restated one, re-uploaded. The changed object was
overwritten with no prompt; the unchanged one was skipped. v1 stayed at
4,632 objects throughout, and the probe objects were deleted.

**So: writing to a new prefix is safe. The only hazard is typing the old
prefix, and the dry run shows it before you commit.** Always dry-run and
read the keys.

## Local layout

v2 downloads into a **separate directory** rather than over the top of
v1:

    backtesting/cache/free_price      <- v1, built 2026-07-14, untouched
    backtesting/cache/free_price_v2   <- v2

So both vintages exist locally and a result can be reproduced against
either. `research/backtest.py` now reads `ROBOFOLIO_CORPUS_DIR` (the same
variable `contract/test_bars_contract.py` already honoured, with the same
default) and **prints the corpus path with every run**, so no result is
unattributable.

## Measured cost

From the original v1 run's own manifests, rather than projected:

    full v1 run: 41m 22s for 4,632 symbols (2026-07-14)
    batch cadence: ~85s for batches 2-15, then 125s, 295s, 415s, 386s

The last quarter slows ~5x as Yahoo rate-limits and the adaptive workers
back off. A 50-symbol probe ran at 17 symbols/sec, which would have
predicted 4.6 minutes — **9x too optimistic**, because 50 symbols never
reaches the limit. Do not size this job from a small sample.

~380 KB per symbol, so ~1.76 GB per vintage. Two vintages in R2 is
~3.4 GB against the 8 GiB guard.

The job is resumable (`--resume`), so an interruption is not a restart.

---

## THE HOLDOUT RULE

**Adopted 2026-12-04.** The window **2026-07-10 → present** is the only
stretch of market data no test has ever seen.

Downloading it does **not** spend it. `research/backtest.py` filters the
sample at run time:

```python
if args.start: days = [d for d in days if d >= args.start]
if args.end:   days = [d for d in days if d <  args.end]
```

So the rule is about *when you look*, not what you download:

1. **Anything that selects a parameter runs with `--end 2026-07-10`.**

   **Correction, same day:** this was written on the premise that
   `--end 2026-07-10` reproduces v1's coverage. **It does not.** The
   universe is re-drawn from *currently listed* names, so v2 contains
   4,572 symbols against v1's 4,632 — the 60 that delisted since July
   are now absent from the **entire history**, not just the tail. That
   shifts which dates "most of the universe trades", and v2's common
   window therefore starts **2019-02-21** where v1's starts
   **2018-03-14**: 11 months and 24 non-overlapping periods gone, with
   the same `--end`.

   So the date flag controls the date range and not the sample.
   Cross-vintage comparisons must pass `--start` explicitly as well, and
   even then the universe composition still differs. See "What the
   refresh revealed" below.
2. **The Jul-Dec window is a sanity holdout, not a validation set.** It
   is ~102 trading sessions, which at a 10-period non-overlapping hold is
   about **10 independent observations**. Nothing at n=10 distinguishes
   +2%/yr from zero. It can catch a gross regression or a pipeline bug;
   it cannot confirm an edge.
3. **Spend it only on pre-specified questions, never on a search.** A
   grid run against it converts it from a test into training data.

### The first question it is being spent on

**The hold-period mismatch.** `decide.held_days` counts *calendar* days
against `quant_hold_days=10`; `research/backtest.py` indexes
`days[index + hold]` over *trading* days. So the live book holds ~7
sessions where the backtest held 10 — roughly 30% shorter than the
validated configuration.

That qualifies under rule 3: it is a known defect, not a fishing
expedition, and a 30% change in holding period is gross rather than
subtle, so n=10 might actually show it.

### Disclosure

The window is already slightly seen. It is known that the dry-run book
ran +3.5% over 23-30 Nov and the live book is roughly flat 2-4 Dec. That
contaminates judgement a little, not the data.

---

## What the refresh revealed

**The configuration running live does not reproduce on fresh data.**

`--signal sector --lookback 5 --hold 10 --positions 20`, all with
`--end 2026-07-10`, so the holdout is untouched:

    run                              periods  net/yr  passive    alpha
    v1, full window (from 2018-03)       207  11.57%   11.51%   +0.06%
    v1, windowed to 2019-02              183   4.63%   10.62%   -5.98%
    v2, same window                      183  -2.51%    9.64%  -12.14%

Two effects, each about -6 pp and separable:

- **-6.04 pp from the window.** Dropping 2018-03 to 2019-02 alone takes
  it from flat to -5.98%.
- **-6.16 pp from the vintage.** Same dates, v1 to v2: -5.98% to
  -12.14%. Too large to be restatement, which measured ~1.8% on a single
  price. This is the universe re-draw.

The `+0.06%` is what HANDOFF records as "approximately flat in both
halves" and is the stated reason this configuration was chosen over
cells that swung ten points. **It depends on 11 months of 2018 data that
a fresh corpus draw does not include, and on v1's particular universe.**
Perturb either and it reads -6% or -12%.

Note the direction is the opposite of naive survivorship reasoning. A
current-list draw has *more* survivors, which should flatter a
loser-buying strategy. It got worse — so this is composition, not simple
survivorship.

And `backtest.py` prints its own caveat on every run: the corpus holds
currently-listed names only, so these are **upper bounds**. The truth is
worse than -12%.

## The hold-period question, answered

The pre-specified question: the live book holds ~7 trading sessions
where the backtest held 10. Measured on v2, selection window, varying
only `--hold`:

    hold   periods  net/yr  passive    alpha
      7        263   2.84%   10.89%   -8.05%   <- the live book's actual hold
     10        183  -2.51%    9.64%  -12.14%   <- the configured value
     14        131   6.10%   10.23%   -4.13%

**The mismatch is not costing anything measurable.** The accidental
7-session hold is mildly *better* than the configured 10. More to the
point, every value in the range is solidly negative and the spread
between them is the size of variation this project has repeatedly shown
to be noise.

So the hold-period defect is real but immaterial, and fixing it to match
the backtest would make the measured result slightly worse. Worth
correcting for honesty — a config should mean what it says — but not
urgent, and not a performance lever.

## What this does and does not mean

It does **not** mean the live book is losing money. It is paper,
roughly flat, and three days old.

It does mean the evidence that selected this configuration was weaker
than recorded: not "approximately flat", but "flat on one particular
window of one particular universe draw". That is the kind of result the
split-sample test exists to catch and did not, because both halves were
drawn from the same vintage.

The honest summary of the research position is now: **four strategies
tested, none beat the universe, and the one cell chosen for consistency
does not survive a fresh draw of the data.**

---

## The three vintages, and why all of them are kept

    vintage  built        where    symbols  data through   role
    v1       2026-07-14   laptop     4,632  2026-07-10     every prior result
    v2       2026-12-04   laptop     4,572  2026-12-04     the refresh
    v3       2026-12-05   MINI       4,573  2026-12-05     a control

They differ in three ways at once, which is why cross-vintage work is
delicate:

1. **Date coverage.** v1 stops 2026-07-10, five months before the live
   book started trading. v2 and v3 are current.
2. **Universe membership.** Each is drawn from the *currently listed*
   NASDAQ common stocks at build time. v1 had 4,632; by December 60 had
   delisted, giving 4,572; one more appeared overnight, giving 4,573. A
   delisted name vanishes from the **entire history**, not just the
   tail.
3. **Price values.** Adjusted prices are restated on every dividend, so
   the same symbol on the same date differs between vintages — KMI's
   close for 2026-07-13 is 32.2400 in v1 and 31.6604 on a fresh fetch,
   a 1.80% gap.

A vintage is therefore a point-in-time artifact: the only thing that can
reproduce a result measured against it. None can be deleted without
losing the ability to check the work that used it.

## Vintage differences are real, not measurement noise

v3's purpose. Built one day after v2 and on a **different machine**, so
if v2 and v3 agree while v1 differs, the gap is genuine universe drift
rather than noise or a machine artifact.

`--signal sector --lookback 5 --hold 10 --positions 20`,
`--start 2019-03-01 --end 2026-07-10` forced on all three:

    vintage  symbols  periods   net/yr  passive    alpha   edge pp
    v1          3195      183   11.49%   12.34%   -0.85%     -49.3
    v2          3250      183    7.12%   11.60%   -4.48%     -77.9
    v3          3253      183    6.51%   11.58%   -5.07%     -82.1

    VERDICT: NEGATIVE -- spread 4.22 pp

**v2 and v3 land within 0.6 pp of each other; v1 sits 3.6 pp away.** Two
independent builds, five months after v1, agreeing with each other and
disagreeing with it. Had the earlier v1-to-v2 gap been noise, v3 would
have scattered randomly instead of landing beside v2. So the drift is
real.

The machine is not a confound either, measured directly: the same five
symbols downloaded on both machines minutes apart differ by at most
**0.0002%** on any close, and the most recent row is bit-identical.
CDNS, the only non-dividend payer of the five, is byte-identical
throughout. Laptop and mini run different pandas (3.0.3 vs 3.1.2) and
yfinance (1.4.1 vs 1.8.0) and it still does not matter at this
magnitude — four orders smaller than the 1.8% restatement being
measured.

## No single number from this harness means much

Shifting the window start by **eight days** — 2019-02-21 to 2019-03-01 —
moved every alpha by more than 5 pp:

    window from   v1       v2        v3
    2019-02-21    -6.26%   -12.14%   -7.37%
    2019-03-01    -0.85%    -4.48%   -5.07%

Only the **sign** survived, and only because it was consistent across
every draw. That is the reason `research/revalidate.py` reports a spread
and refuses single-vintage verdicts, and why its accept bar is
asymmetric: a negative result is actionable at any spread, a positive
one has to reproduce.

## The incomparability guard earned its keep immediately

The first three-way attempt passed `--start 2019-02-21` to all three and
came back:

    VERDICT: INCOMPARABLE -- vintages span different windows
      [('2019-02-21','2026-07-09'), ('2019-02-26','2026-07-09')]

One vintage's first qualifying session was **five days later** than the
others, because three extra listings changed which dates count as "most
of the universe trading". The `--start` flag filters the session list; it
does not guarantee two vintages share a first session.

Without that check the three alphas would have been read as comparable
and v2 reported as an outlier. **A forced window is necessary but not
sufficient — the resulting sessions have to be checked for agreement,
which is what `verdict` does before comparing anything.**
