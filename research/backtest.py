"""Backtest the quant strategy against the corpus, with real costs.

Stdlib only, so this runs anywhere the corpus does and needs no research
machine to be standing yet.

## What is being tested

Cross-sectional ranking strategies, long-only: at each rebalance, rank
the universe by its return over a lookback window and take one tail of
the ranking, equally weighted, for a fixed holding period.

The default is **short-horizon reversal** -- buy the worst performers
over a few days. `--reverse` takes the other tail, which at a 6-12
month lookback is **momentum**. Both have been measured; neither beats
owning the universe. See "The slow horizon" below.

That is the simplest rule that fits the design's constraints -- purely
technical, relative value (it buys what fell *relative to the
cross-section*, not what fell absolutely), days-to-weeks horizon, and
long-only, which `runner/book.py` requires because it refuses a negative
position.

Starting simple is deliberate. A PCA residual or a cointegrated pair may
well be better, but if the plainest version of the effect does not clear
costs then a more elaborate version needs to explain why it would, and
the plainest version is the one whose result cannot be a fitting
artefact.

## Three rankings, because "fell the most" is three different questions

`--signal raw` ranks on the plain lookback return. The plain version
loses to its own universe, and the reason to suspect *why* came from the
live signal book: on a market-wide selloff day it produced 60 qualifying
candidates at once, which is not 60 opportunities, it is one -- the
market fell and everything fell with it. A ranking on raw return buys
beta and calls it weakness.

So two controls, each removing a different part of "everything fell":

`--signal sector` subtracts the median lookback return of the name's own
sector, from real SEC SIC codes (`research/sectors.py`). It buys the
name that fell relative to its peers, so an entire sector selling off
produces no signal at all.

`--signal beta` subtracts `beta_i` times the universe's lookback return,
with beta estimated from trailing daily returns. It buys the name that
fell by more than its own sensitivity to the market explains.

These are not the same control and neither subsumes the other: a stock
can fall in line with its sector while the sector falls much more than
its beta implies. `--signal all` runs the three side by side, which is
the only way the comparison means anything -- same periods, same floor,
same costs.

## The liquidity defect, which invalidated every number measured before it

**Read this before trusting any figure in this file's history.** Every
result produced before 2026-11-20 was measured on a universe containing
names that could not be traded at all, and the numbers below have been
re-measured.

It surfaced from a single outlier. The short book's worst position was
-310% of notional in RTB, 2018-05-17, and a 3x adverse move in ten days
is worth looking at rather than accepting. The prices were:

    2018-05-16   126.00      volume      5
    2018-05-17   210.00      volume    189
    2018-05-18   420.00      volume     21

Two tells. Every price is an exact multiple of 21 -- a 1:21 reverse
split -- so the real stock traded at $6, and the **$100 floor was being
applied to the adjusted price, not the price that traded**. And the
volume is five shares a day.

The floor existed as a cost control, to keep the universe in names whose
quote sits on a penny tick. Applied to adjusted prices it does the
opposite: it *admits* former microcaps, because a reverse split
multiplies their whole history above the threshold. The corpus was built
with `auto_adjust=True` and does not store raw closes, so a raw-price
floor is not available from this data.

The real fix is better than the one that broke: **median dollar volume
over a trailing window** (`MIN_DOLLAR_VOLUME`, `LIQUIDITY_WINDOW`),
which is what a price floor was a weak proxy for in the first place. It
removes **21%** of the price-floor universe, 531 names down to 419 per
decision date.

And it removes far more than 21% of the *signal*, because ranking on the
largest N-day move is a filter for the largest data artefacts and the
thinnest books. Selecting on extremes selects on bad prints. The
correction shows up most clearly in the benchmark, which is where it
should have been noticed earlier: the equal-weighted universe went from
**2.61%/yr to 10.97%/yr**. A liquid US equity universe compounding at
~11% from 2018 to 2026 is credible; 2.6% never was.

## What the three rankings measured (re-measured 2026-11-20)

Lookback 5, hold 10, 5 positions, alpha against the same universe:

    raw      -6.79%      sector    -5.49%      beta    -5.21%

The conclusion survives the correction and its explanation does not.
Reversal still loses to its own universe on all three rankings, but the
two controls no longer make it dramatically *worse* -- they are now
slightly better than raw and all three sit in a -5% to -7% band. So the
earlier reading ("removing sector and beta triples the loss, therefore
idiosyncratic weakness continues") was an artefact of illiquid names
dominating the residual rankings. What is left is simpler and duller:
long-only short-horizon reversal has no edge here on any of the three,
and the differences between them are inside the noise.

For the record, the superseded figures, measured on the polluted
universe: raw -4.97%, sector -14.01%, beta -11.85%, against a 2.61%
universe.

`--grid --signal sector` on the clean universe: **11 of 12 cells
negative**, the one positive cell being lookback 5 / hold 5 at +5.64%
alpha and Sharpe 0.37.

The informative part is *which* cell. On the polluted universe the only
positive region was lookback 3, at +22.68% and +13.17%; on the clean one
lookback 3 is -22.01% and -0.02% and the positive cell has moved to a
place that was negative before. **A real effect does not relocate when
you fix the data.** One positive cell in twelve, which moves under
perturbation, is what chance looks like.

Breadth agrees, and is now uniform rather than decaying:

    positions      5       10       20       40       80
    alpha     -22.01%   -5.92%   -4.27%   -7.23%   -7.52%
    sharpe      -0.27     0.16     0.25     0.09    -0.16

No breadth level produces positive alpha. The earlier version of this
table decayed from +22.68% to +2.38%, which prompted a story about
lottery distributions and the $1.00 commission minimum forbidding the
cure. That story was built on the polluted universe. The commission
arithmetic in it is still correct -- at 80 positions each is $1,250 and
the $1.00 minimum is 0.08% a side -- but it is no longer load-bearing,
because there is no edge for costs to be forbidding the diversification
of.

## The short side, priced (2026-11-20)

Buying extreme winners lost badly, which implied the money was in
shorting them -- a direction `runner/book.py` forbids by refusing a
negative position. So borrow was modelled and the side was measured
rather than argued about. `--side short --reverse`, lookback 5 / hold
10 / 5 positions:

    borrow      0%      3%     10%     25%     50%    100%
    net/yr  +13.21%  +9.98%  +2.78% -11.16% -30.44% -57.67%
    alpha   +23.13% +19.90% +12.70%  -1.23% -20.52% -47.75%
    sharpe     0.27    0.20    0.06   -0.25   -0.77   -1.81
    COMPOUND     -5%    -26%    -58%    -87%    -98%   -100%

**Borrow is not what kills it, and the mean is a mirage.** The
annualised figure is positive up to roughly an 11%/yr borrow rate, and
the book is ~fully invested every period, so the annual borrow drag
lands near the annual rate -- which makes the break-even easy to reason
about and irrelevant. The row that matters is the last one: the
compounded path is **already negative with free borrow**. A +13.21%
annualised mean over eight years ends the account down 5%.

That gap is the whole result. Max drawdown -67.3% at zero borrow, worst
period -60.4% of the book in ten days, and worst position **-200.7% of
notional in AMC from 2021-05-25**. The liquidity filter does not save
you from that one; AMC was the most heavily traded stock in the country
that week. A short book of extreme winners is short the squeeze, and one
squeeze pays for every winner.

And it is worse than -5%, because nothing here issues a margin call or
force-covers. The backtest holds a -200% position to its exit date. A
real account would have been liquidated inside it, so the compounded
path is an optimistic bound on a negative number.

The conclusion is that `runner/book.py`'s long-only invariant was
protecting the account rather than constraining it.

## The slow horizon: 12-1 momentum (2026-11-20)

Short-horizon reversal failed and the short side failed, so the next
question was the other end of the dial -- slower than days, but faster
than the signal book's 90-day holds. `--lookbacks 120,180,250 --holds
21,42,63 --skip 21 --reverse --positions 20`, which is cross-sectional
momentum: buy the winners, skipping the most recent month.

The skip is not decoration. The classic construction excludes the last
month because short-horizon reversal contaminates it, and this file
measured exactly that contamination independently before using the
construction that corrects for it.

Two things that look like real structure:

- **The sign is consistent.** All nine momentum cells beat their
  reversal counterparts, by roughly 20 points of alpha each. Reversal
  was negative in 9 of 9 cells (-16% to -22%); momentum was positive in
  6 of 9. A grid that separates cleanly by sign is not what the
  short-horizon noise looked like.
- **The factor controls now help.** Sector-neutral and beta-residual
  *improve* momentum (+6.23% and +6.52% against raw's +3.54%), where
  they degraded reversal. That is the right direction for a real
  effect: removing uncompensated factor exposure should raise
  risk-adjusted return.

And costs have stopped mattering, exactly as the slower pace predicted:
0.23-0.53%/yr against 210%+ turnover before. The $1.00 minimum no
longer forbids breadth, so 20 positions is affordable.

**It still does not beat owning the universe.** 12-1 / hold 21 / 20
positions, sector-neutral: +6.23% alpha, Sharpe 0.50, 57% win rate --
and a compounded path 36 points *ahead* of the universe that turns into
44 points *behind* it when the final partial year is removed:

    through        periods   alpha    sharpe   edge (pp)
    2026-07 (all)       87  +6.23%      0.50       +36.5
    2026-01             81  -1.92%      0.25       -44.2

The sample ends 2026-07-10, so 2026 contributes six periods and +59% of
them. Every ranking flips sign under that truncation. An effect that
lives in the last seven months of an eight-year sample is a description
of those seven months.

The per-year detail says the same thing louder: 2021 **-40.2%** against
a universe that made +2.5%, then -20.4% and -7.4%. Three consecutive
losing years, a -69.6% maximum drawdown, and a recovery concentrated in
2024-2026. That is the documented shape of long-only momentum -- the
premium is a long/short phenomenon, and the long leg on its own is
roughly market-like with worse drawdowns. Which is also why the short
leg mattered, and why `book.py` forbidding it is binding rather than
incidental.

## The split-sample test (2026-11-20), which should have come first

Everything above picks a cell out of a grid and then argues about
whether it is real. The honest version chooses on one period and
measures on another. Sector-neutral, 20 positions, select on 2018-2022
(`--end 2023-01-01`) and validate on 2023-2026 (`--start 2023-01-01`):

    lookback/hold   in-sample alpha   out-of-sample alpha
    3 / 10              +1.35% (best)           -4.17%
    5 / 10              +0.38%                  -0.97%
    5 /  5              -7.05% (near-worst)     +4.76% (best)

**No cell is positive in both halves.** The in-sample winner fails out
of sample and the out-of-sample winner was nearly the worst in sample.
Twelve cells, zero persistence. That is what selecting on noise looks
like, and it retires the short-horizon family rather than any single
configuration of it.

An incidental trap in the same table: out-of-sample `net/yr` is higher
than in-sample for *every* cell, because passive went from 7-9% to
13-15%. That is the market, not the strategy. `net/yr` must never be
read without `alpha` and `edge` beside it.

If a short-horizon book is run anyway as a live experiment, the
defensible pick is **lookback 5 / hold 10 / 20 positions,
sector-neutral** -- not because it is best in either half, but because
it is the only cell that is approximately flat in both (+0.38%,
-0.97%) rather than swinging by ten points. A consistent zero is a
better basis for a comparison than an inconsistent positive.

## The null: the signal is indistinguishable from a hat (2026-12-06)

Every result above is quoted as alpha **against owning the eligible
universe**. That was the wrong comparison, and it could never answer the
question it was being used for.

`research/nullrun.py` draws random portfolios from exactly the set the
strategy picked from, each period, under the identical sizing, both
commissions, the same schedule and the same period bookkeeping -- only
the selection differs. 5,000 replicas per vintage, `--signal sector
--lookback 5 --hold 10 --positions 20`, `--start 2019-03-01 --end
2026-07-10`:

    vintage  strategy  sharpe   null mean   null sd   p5      p95     random >= strategy
    v2        -4.48%    0.21     -1.09%      3.18   -6.26%  +4.25%   4298/5000  (p 0.86)
    v1        -1.27%    0.33     -1.47%      3.20   -6.68%  +3.86%   2340/5000  (p 0.47)

**On v1 the strategy sits at the 53rd percentile of random selection.**
It is statistically identical to drawing twenty names out of a hat. On v2
it sits at the 14th -- worse than random, but 1.07 standard deviations
below the null mean, comfortably inside the distribution.

So the conclusion is sharper than "it does not beat the universe", which
was already known. **The ranking rule carries no measurable information
about forward returns.** Not a weak edge; no detectable edge.

### What the passive benchmark was hiding

Random 20-name selection *itself* loses **1.1-1.5%/yr** against the
universe it is drawn from. That is the cost of concentration plus two
commissions on twenty names, and it is the honest floor for any book of
this shape.

So `-4.48%` was never "the signal destroys 4.5 points a year". About a
quarter of it is the shape of the book, and the rest is inside one
standard deviation of noise. Every alpha figure in this file is
overstated as a *deficit* by roughly a point, and -- far more important
-- **alpha-against-passive cannot distinguish "no signal" from
"unlucky". A null can.** Quote one.

### The rest of the family, and what the stop actually does

Same window, same 5,000-replica null, v2:

    run                      strategy   null mean   null sd      p
    sector (live config)      -4.48%      -1.09%      3.18     0.86
    raw                       -2.14%      -1.07%      3.20     0.62
    beta                      +0.28%      -1.05%      3.13     0.34
    sector + 15% stop         -0.26%      +0.14%      3.08     0.55

**Every member of the family is inside its null.** `beta` is the only one
with positive alpha and it sits at the 34th percentile -- two thirds of
random draws did worse, which is not a finding, it is a coin.

The stop row is the useful one. A 15% stop lifts the **null** mean from
-1.09% to **+0.14%**, so it improves a *randomly selected* book of this
shape by ~1.2 pp/yr. The stop is a risk-reduction device that helps
anything, not an edge. Of the 4.2 pp the stop appeared to add to the
strategy, about 1.2 pp is that effect and the remainder is inside one
standard deviation. And the strategy *with* a stop is still slightly
worse than a random book with the same stop.

So: keep the stop because it reduces drawdown, never because it adds
alpha.

### Cost, so this is repeatable

The whole measurement is 10,000 backtests. It ran in **18 minutes** on 16
vCPU, because `nullrun.py` loads the corpus once and forks rather than
spawning a process per run: of a 100.3 s invocation, `load()` is 97.3 s
and the simulation is ~3 s. Measured throughput 9-10 replicas/second
against the ~0.01/s that process-per-cell gives.

Artefacts in `research/results/`.

## The stop, and why daily bars cannot price it (2026-12-05)

`--stop` and `--stop-fill` were added to answer one question: does the
live book's 15% invalidation level help or hurt? It cannot be answered
from this corpus. The two defensible fill assumptions bracket the
no-stop case by **12 points**:

    v2, --signal sector --lookback 5 --hold 10 --positions 20,
    --start 2019-03-01 --end 2026-07-10, 183 periods

    run                        alpha    sharpe   stop fired
    --stop 0                  -4.48%            --
    --stop 0.15               -0.26%      0.37  481 of 3461
    --stop 0.15 --stop-fill low
                             -12.44%

`--stop 0` reproduces the prior `-4.48%` **exactly**, so the refactor
that threaded lows through `load`/`run` is a verified no-op and the
bracket is a property of the data rather than of the change.

**The optimistic end is known to be wrong.** `--stop-fill level`
assumes a stopped position exits at the stop price. AMD's real dry-run
stop on 2026-11-25 filled at 373.94 against a 388.29 floor -- **3.7%
through it** -- because the live book checks its stop once per session
at 10:20 and a gap opens below the level before anything can be sent.
The true figure sits somewhere inside the bracket, nearer the
pessimistic end than the optimistic one, and a daily bar carries no
information about where.

So: do not report a stopped alpha as a single number, and do not read
the `level` figure as evidence the stop helps. On v1 it reads +2.28%
against -1.27% unstopped -- a positive result, obtainable by running
one variant and not the other. That is the fourth time this file has
produced a flattering number from an unexamined assumption, which is
why both variants now have to be run and shown together.

`limit_slippage` stays untestable here for a different reason: the
offset is a **cap, not a cost** (`decide.py:95`), so a backtest cannot
model it. Only the `fills` table can, by comparing `limit_price` to
`fill_price` on real orders.

## The 144-cell feature screen, and the regime trap inside it (2026-12-08)

`research/screen.py` ran every feature in `features.py` -- 12 features x
3 lookbacks x 2 tails x 2 signals = 144 cells -- against its own
1,000-replica null, on three independent corpus vintages (`free_price_
v1/v2/v3`), 432,432 backtests total. Family-wise 0.05 over 144 cells
needs per-cell p <= 0.00036 (Sidak).

Three cell-instances cleared it: `illiquidity|63|bottom|sector` on v2
(p 0.0000) and v3 (p 0.0000), and `illiquidity|63|bottom|raw` on v3
(p 0.0000). The same cells on v1 sit at p 0.009-0.021 -- strong, but not
below the bar.

A hit this clean is a bug until proven otherwise. The lookahead tests
(`test_no_feature_reads_beyond_the_decision_day` and the planted-leak
detector) pass, the full suite passes (596 tests), and the eligibility
filters (`MIN_PRICE`, `MIN_DOLLAR_VOLUME`) run before every scorer
identically, so `illiquidity` is not escaping a check the other 143
cells obey. No bug found.

What it actually is: the Amihud ratio's bottom tail, inside a universe
already filtered to >= $5M median daily dollar volume, selects the most
liquid handful of names left in it -- mega-caps. Split the same cell,
same vintage, by regime:

    window                           alpha    sharpe
    2019-03 to 2021-01              -5.16%     +1.07
    2021-01 to 2023-01             +16.19%     +0.14
    2023-01 to 2026-07-10          +22.48%     +1.72

Negative before 2021, and most of the full-period alpha comes from
2023-2026. This is the same failure mode that retired 12-1 momentum
above: a real, reproducible number that describes one regime -- mega-cap
concentration -- rather than a persistent anomaly. It reproduces across
all three vintages because it is a macro fact about 2021-2026, not a
vintage-specific artefact.

**144 hypotheses over the daily price/volume/lows feature space. None
cleared a family-wise bar as a persistent effect.** The low-volatility
cell (`vol|63|bottom|sector`) that motivated running three vintages in
the first place reproduces on v2 (+3.06%, p 0.124) and v3 (+3.07%,
p 0.121) but not on v1 (+0.70%, p 0.266) -- one third of the
pre-specified reproduction condition failed, so the holdout was not
spent on it either.

The next move needs different **data** -- fundamentals, highs, intraday,
anything this corpus does not carry -- not more compute. A fourth
vintage or a finer grid over the same three columns would not have found
anything this screen could not.

## Why `edge` exists, and why `alpha` is not enough

`alpha` annualises the *mean* period return. `edge` compounds the
actual path and subtracts the compounded passive path. They disagree in
sign on every lottery-shaped distribution in this file, and the mean is
always the flattering one:

    strategy                    alpha        edge
    short extreme winners     +23.13%   -5% compounded total
    12-1 momentum, full        +6.23%   +36.5 pp
    12-1 momentum, ex-2026     -1.92%   -44.2 pp

Three false positives in this file were produced by reading an
annualised mean. A mean is a claim about the average period; `edge` is
a claim about the account. When they disagree, the account is right.

## Costs are modelled, not assumed away

Measured from this account, not from a textbook:

  commission  IBKR Pro Fixed  $0.005/share, $1.00 minimum per order
              IBKR Pro Tiered $0.0035/share, $0.35 minimum per order
  spread      half a cent per share each way, because the tick is a
              penny and the design's universe is priced high enough that
              the quote sits on it

Both schedules are reported, because the account is on Fixed today and
switching to Tiered is pending. A strategy that only works on one of
them is a strategy that depends on a billing setting.

## The beta control the design demands

A long-only book that buys losers is partly just long the market, so a
gross return means nothing on its own. Every result is reported against
the equal-weighted return of the same universe over the same periods. The
number that matters is the difference.

## Survivorship bias, stated because it inflates every figure here

The corpus is a snapshot of *currently listed* names. Companies that
failed are absent, so any strategy that buys losers is being tested on a
sample where the losers survived by construction. This overstates
returns, and it overstates them most for exactly this strategy. Treat
every long figure as an upper bound.

For a **short** book the bias runs the other way: names that spiked and
then failed are the ones missing, so the best shorts are absent and the
result is understated. That does not rescue it, because the binding
constraint there is the squeeze tail rather than the mean, and the
absence of force-covering overstates a short result by more than
survivorship understates it.

Usage:
    python3 research/backtest.py
    python3 research/backtest.py --signal all
    python3 research/backtest.py --signal sector --lookback 5 --hold 10
    python3 research/backtest.py --grid --signal sector
    python3 research/backtest.py --side short --reverse --detail
    python3 research/backtest.py --side short --reverse --borrow 0.10

    # 12-1 momentum, monthly rebalance, and the truncation check that
    # decides whether the result lives in the final partial year
    python3 research/backtest.py --lookback 250 --skip 21 --hold 21 \
        --positions 20 --reverse --signal all
    python3 research/backtest.py --lookback 250 --skip 21 --hold 21 \
        --positions 20 --reverse --signal all --end 2026-01-01
"""

import argparse
import json
import os
import statistics
import sys
from array import array
from pathlib import Path
from typing import Callable, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from research import sectors  # noqa: E402
from runner import bars  # noqa: E402

# Which corpus vintage to measure against. Overridable because there is
# now more than one, and a result that does not name its vintage is not
# reproducible: adjusted prices are retroactively restated on every
# dividend, so the same symbol and date differ between copies. Measured
# 2026-12-04 -- KMI's close for 2026-07-13 reads 32.2400 in the v1 corpus
# and 31.6604 on a fresh fetch, a 1.80% gap.
#
# Honours the same variable `contract/test_bars_contract.py` already
# reads, with the same default, rather than inventing a second
# convention.
CORPUS = Path(
    os.environ.get("ROBOFOLIO_CORPUS_DIR")
    or Path.home() / "Developer" / "finance-monorepo" / "backtesting" / "cache" / "free_price"
)

MIN_PRICE = 100.0      # the design's cost floor for quant
MIN_BARS = 1500
# Median dollar volume a name must trade over the trailing window to be
# considered. This is the filter whose absence invalidated every earlier
# result in this file -- see "The liquidity defect" in the docstring.
# $5M/day against a $20,000 position is 0.4% of a session's volume,
# inside the range where the square-root impact law stays small.
MIN_DOLLAR_VOLUME = 5_000_000.0
LIQUIDITY_WINDOW = 20
START = "2018-01-01"   # keeps the working set small; ~8 years of sessions

HALF_SPREAD = 0.005    # half a penny a share, each way
FIXED_PER_SHARE, FIXED_MIN = 0.005, 1.00
TIERED_PER_SHARE, TIERED_MIN = 0.0035, 0.35

SIGNALS = ("raw", "sector", "beta")
# A sector median over fewer than this many peers is mostly the stock
# itself, so subtracting it would remove the signal rather than the
# sector. Names in thinner groups are dropped from the ranking that day.
MIN_SECTOR_PEERS = 8
BETA_WINDOW = 120      # trailing sessions used to estimate beta
BETA_MIN_OBS = 40      # below this the beta is noise, so the name is skipped
NAN = float("nan")

# Annualised borrow rates to sweep for a short book. Spread wide on
# purpose: we have no borrow-fee data, so the useful output is not "the
# return at the right rate" but "the rate at which the return dies",
# which can then be argued against reality. 0% is included as the
# reference, 1.00 covers names that are genuinely hard to locate.
BORROW_SWEEP = (0.0, 0.03, 0.10, 0.25, 0.50, 1.00)


def load(start: str = START) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """(closes, dollar volumes), with NO filter applied here.

    Both filters are applied at each decision date instead, in `run`.
    Filtering on the *last* bar -- which the first version of this did --
    selects names that had risen by the end of the sample and hands the
    backtest a universe of winners chosen with hindsight. It produced
    84%/yr for the strategy and 32%/yr for the universe, and the second
    number is what gave it away: an equal-weighted universe does not
    compound at 32% a year, so the universe was the artefact.

    Dollar volume is `close * volume` and is therefore approximate: the
    corpus was built with `auto_adjust=True`, so `close` is adjusted
    while `volume` is raw. For a name that later reverse-split those
    disagree by the split factor, and the product **overstates** real
    dollar volume. That direction is the safe one -- the liquidity
    filter in `run` is lenient rather than strict -- and the magnitude
    of the thresholds involved makes it immaterial, as the RTB case in
    the module docstring shows: $630 of apparent volume against $30 of
    real, both of them many orders below any usable floor.
    """
    closes: dict[str, dict[str, float]] = {}
    volumes: dict[str, dict[str, float]] = {}
    # Intraday lows, kept only so a stop can be modelled. Every result in
    # this file's history was measured with no stop at all -- the payoff
    # was `exit_price - entry` and never looked between the two -- so the
    # live book's 15% brake was entirely unmeasured until this was added.
    lows: dict[str, dict[str, float]] = {}
    for path in sorted(CORPUS.glob("*.csv")):
        rows = bars.read_cache(path)
        if len(rows) < MIN_BARS:
            continue
        series = {r.date: float(r.close) for r in rows if r.date >= start}
        if len(series) > 250:
            closes[path.stem] = series
            volumes[path.stem] = {
                r.date: float(r.close) * float(r.volume)
                for r in rows if r.date >= start
            }
            lows[path.stem] = {
                r.date: float(r.low) for r in rows if r.date >= start
            }
    return closes, volumes, lows


def sessions(data: dict[str, dict[str, float]], coverage: float = 0.9) -> list[str]:
    """Dates where most of the universe trades, so ranks are comparable."""
    counts: dict[str, int] = {}
    for series in data.values():
        for day in series:
            counts[day] = counts.get(day, 0) + 1
    needed = len(data) * coverage
    return sorted(day for day, n in counts.items() if n >= needed)


def daily_returns(data, days) -> tuple[dict[str, array], array]:
    """Per-symbol daily returns aligned to `days`, plus the universe's.

    Aligned into `array("d")` with NaN for gaps rather than left as dicts
    because the beta estimate reads a 120-session window per symbol per
    rebalance -- 80 million reads over a full run. A dict lookup per read
    makes that minutes; an indexable array of machine doubles makes it
    seconds, and 3,200 symbols of history costs ~50 MB this way against
    several hundred as Python floats.

    Only built for `--signal beta`; the other two rankings never ask.
    """
    width = len(days)
    returns: dict[str, array] = {}
    total = [0.0] * width
    count = [0] * width
    for symbol, series in data.items():
        closes = array("d", [series.get(day, NAN) for day in days])
        row = array("d", [NAN]) * width
        for i in range(1, width):
            previous, current = closes[i - 1], closes[i]
            # NaN is the only value not equal to itself, which is the
            # cheapest available gap test.
            if previous == previous and current == current and previous > 0:
                value = current / previous - 1.0
                row[i] = value
                total[i] += value
                count[i] += 1
        returns[symbol] = row
    universe = array("d", [total[i] / count[i] if count[i] else NAN for i in range(width)])
    return returns, universe


def trailing_beta(row: array, universe: array, index: int) -> float | None:
    """Beta of one symbol against the equal-weighted universe, or None.

    Single-pass sums rather than building the paired lists: this is the
    hot loop of the whole script.
    """
    start = max(1, index - BETA_WINDOW)
    n = 0
    sum_r = sum_u = sum_uu = sum_ru = 0.0
    for i in range(start, index):
        r, u = row[i], universe[i]
        if r != r or u != u:
            continue
        n += 1
        sum_r += r
        sum_u += u
        sum_uu += u * u
        sum_ru += r * u
    if n < BETA_MIN_OBS:
        return None
    variance = sum_uu - sum_u * sum_u / n
    if variance <= 0:
        return None
    return (sum_ru - sum_r * sum_u / n) / variance


def rank(rows, signal, sector_of, returns, universe, index):
    """Re-score `(raw_return, symbol, entry, exit)` rows for one ranking.

    Returns rows with element 0 replaced by the score to sort ascending
    on. Elements 2 and 3 are untouched, so the universe benchmark is
    computed over whatever set survived -- which is the point: alpha is
    only meaningful against the opportunity set the signal actually saw.
    """
    if signal == "raw" or not rows:
        return rows

    if signal == "sector":
        grouped: dict[str, list[float]] = {}
        for raw, symbol, _entry, _exit in rows:
            grouped.setdefault(sector_of.get(symbol, "unknown"), []).append(raw)
        medians = {
            group: statistics.median(values)
            for group, values in grouped.items()
            if len(values) >= MIN_SECTOR_PEERS
        }
        scored = []
        for raw, symbol, entry, exit_price in rows:
            group = sector_of.get(symbol, "unknown")
            if group in medians:
                scored.append((raw - medians[group], symbol, entry, exit_price))
        return scored

    # beta: the universe's own lookback return, scaled by each name's
    # sensitivity to it. Taken as the mean of the same rows so that the
    # market being subtracted is the market the signal could see.
    market = statistics.fmean(raw for raw, _s, _e, _x in rows)
    scored = []
    for raw, symbol, entry, exit_price in rows:
        row = returns.get(symbol)
        beta = trailing_beta(row, universe, index) if row is not None else None
        if beta is not None:
            scored.append((raw - beta * market, symbol, entry, exit_price))
    return scored


def one_way_cost(price: float, shares: int, per_share: float, minimum: float) -> float:
    """Dollar cost of one side: commission plus half the spread."""
    if shares <= 0:
        return 0.0
    return max(minimum, per_share * shares) + HALF_SPREAD * shares


class Spec(NamedTuple):
    """The strategy knobs, kept together so `run` does not take fourteen."""
    lookback: int
    hold: int
    positions: int
    signal: str = "raw"
    side: str = "long"
    borrow: float = 0.0       # annualised borrow rate, shorts only
    reverse: bool = False
    skip: int = 0             # sessions excluded from the end of the signal window


class Result(NamedTuple):
    periods: list[tuple[str, float, float]]   # (entry day, net return, benchmark)
    trades: int
    costs: float
    borrow_paid: float
    worst: tuple[float, str, str] | None      # (position return, symbol, entry day)


def stopped_exit(
    lows_for_symbol, days, index: int, hold: int, entry: float, stop: float,
    pessimistic: bool = False
) -> float | None:
    """The stop price if the stop was breached during the hold, else None.

    Scans the sessions **after** the entry day, never the entry day
    itself. The live book checks its stop once per session at 10:20, so
    it cannot react to a breach on the morning it bought -- modelling
    that would be a look-ahead the real strategy does not have.

    `pessimistic=False` returns the stop level, which assumes the exit
    filled there rather than gapping through. That is optimistic, and
    measurably so: AMD's real dry-run stop on 2026-11-25 filled at
    373.94 against a 388.29 floor -- **3.7% through the level**, because
    it gapped to a 382.89 open.

    `pessimistic=True` returns the session's low instead, which is the
    opposite extreme: nobody exits at the worst tick of the day. The
    truth is between the two, so running both brackets the answer rather
    than asserting one.
    """
    if stop <= 0:
        return None
    floor = entry * (1.0 - stop)
    for day in days[index + 1:index + hold + 1]:
        low = lows_for_symbol.get(day)
        if low is not None and low <= floor:
            return low if pessimistic else floor
    return None


def run(data, days, spec: Spec, allocation: float, per_share: float, minimum: float,
        sector_of: dict[str, str] | None = None,
        returns: dict[str, array] | None = None, universe: array | None = None,
        volumes: dict[str, dict[str, float]] | None = None,
        lows: dict[str, dict[str, float]] | None = None,
        stop: float = 0.0, stop_fill: str = "level",
        picker: Callable[[list, int], list] | None = None,
        scorer: Callable[..., float | None] | None = None) -> Result:
    """Walk forward over non-overlapping holding periods.

    Non-overlapping deliberately: it makes every period an independent
    observation and removes any question about how overlapping books
    would have been financed.

    ## Shorts

    `spec.side == "short"` flips the position payoff to `entry - exit`
    and charges borrow. The benchmark flips with it: a short book is
    compared against **shorting the whole universe**, not against owning
    it, because the question is what the selection adds over the passive
    version of the same exposure.

    Two things a short costs here that a long does not, and one it does
    not pay:

    - **Borrow**, accrued on the position's notional at entry for the
      holding period. Charged, not assumed away.
    - **Unbounded loss**, which is tracked as `worst` rather than
      modelled: nothing here issues a margin call or force-covers, so
      the backtest always survives to the exit date. Reality does not.
    - Short sale proceeds earn **credit interest**, which is not
      modelled. That understates the strategy, deliberately -- it is the
      one simplification here that works against the result rather than
      for it.
    """
    lookback, hold, positions = spec.lookback, spec.hold, spec.positions
    short = spec.side == "short"
    # Accrued on calendar-ish trading days; the book is ~fully invested
    # every period, which is why the annual drag lands near the annual
    # rate. See the break-even note in the module docstring.
    borrow_fraction = spec.borrow * hold / 252

    periods: list[tuple[str, float, float]] = []
    trades, costs_paid, borrow_paid = 0, 0.0, 0.0
    stops_fired = 0
    worst: tuple[float, str, str] | None = None
    index = lookback
    while index + hold < len(days):
        entry_day, exit_day = days[index], days[index + hold]
        past = days[index - lookback]
        # The signal window ends `skip` sessions before the decision,
        # so the most recent stretch is excluded from the ranking while
        # still being held through. Entry is always at `entry_day`.
        signal_end = days[index - spec.skip] if spec.skip else entry_day

        liquidity_window = days[max(0, index - LIQUIDITY_WINDOW):index]
        rows = []
        for symbol, series in data.items():
            a, b = series.get(past), series.get(entry_day)
            s = b if signal_end == entry_day else series.get(signal_end)
            c = series.get(exit_day)
            # Both filters are cost controls, so both are applied to the
            # day the decision is made -- never to the end of the sample,
            # which would be selecting on the outcome.
            if not (a and b and c and s and a > 0 and b >= MIN_PRICE):
                continue
            if volumes is not None:
                traded = volumes.get(symbol) or {}
                liquid = [traded[day] for day in liquidity_window if day in traded]
                if len(liquid) < LIQUIDITY_WINDOW // 2:
                    continue
                if statistics.median(liquid) < MIN_DOLLAR_VOLUME:
                    continue
            # `scorer` lets a caller rank on something other than the
            # lookback return, which is the only thing this file has ever
            # ranked on. Default None is that return, unchanged.
            #
            # The eligibility checks above run FIRST and are deliberately
            # not delegated: every feature is then screened over the same
            # eligible set, so two cells differ only in how they order it,
            # never in which names they could have held. That also keeps a
            # single random-selection null valid across the whole screen.
            if scorer is None:
                score = s / a - 1.0
            else:
                score = scorer(symbol, series, days, index, lookback,
                               volumes, lows)
                if score is None:
                    continue
            rows.append((score, symbol, b, c))
        ranked = rank(rows, spec.signal, sector_of or {}, returns or {}, universe, index)
        if len(ranked) < positions * 4:
            index += hold
            continue

        ranked.sort(reverse=spec.reverse)
        # `picker` exists so a null can reuse this entire function unchanged.
        # Everything downstream -- sizing, both commissions, the passive
        # benchmark, the period bookkeeping -- is identical no matter how the
        # names are chosen, so swapping only the selection isolates the
        # question "is the signal better than drawing from the same eligible
        # set at random?" Default None is the strategy, byte for byte.
        picked = ranked[:positions] if picker is None else picker(ranked, positions)
        per_position = allocation / positions

        net = 0.0
        stopped = 0
        for _score, symbol, entry, exit_price in picked:
            shares = int(per_position // entry)
            if shares <= 0:
                continue
            # The brake, when one is modelled. A stopped position exits at
            # the stop level instead of holding to `exit_day`, which is
            # what the live book does -- and which no result in this
            # file's history has ever included.
            if stop > 0 and lows is not None and not short:
                hit = stopped_exit(
                    lows.get(symbol) or {}, days, index, hold, entry, stop,
                    stop_fill == "low",
                )
                if hit is not None:
                    exit_price = hit
                    stopped += 1
            notional = entry * shares
            move = (entry - exit_price) if short else (exit_price - entry)
            cost = one_way_cost(entry, shares, per_share, minimum) + one_way_cost(
                exit_price, shares, per_share, minimum
            )
            fee = notional * borrow_fraction if short else 0.0
            net += move * shares - cost - fee
            costs_paid += cost
            borrow_paid += fee
            trades += 2
            position_return = (move * shares - cost - fee) / notional
            if worst is None or position_return < worst[0]:
                worst = (position_return, symbol, entry_day)

        passive = statistics.fmean((c / b - 1.0) for _s, _sym, b, c in ranked)
        periods.append((entry_day, net / allocation, -passive if short else passive))
        stops_fired += stopped
        index += hold
    if stop > 0:
        print(f"    stop {stop:.0%}: fired on {stops_fired} of {trades // 2} positions")
    return Result(periods, trades, costs_paid, borrow_paid, worst)


def annualise(period_returns: list[float], hold: int) -> float:
    if not period_returns:
        return 0.0
    periods_per_year = 252 / hold
    mean = statistics.fmean(period_returns)
    return ((1 + mean) ** periods_per_year - 1) * 100


def compounded(period_returns: list[float]) -> float:
    """Total growth of $1, as a percentage.

    Reported alongside the annualised mean because the two diverge
    violently on a lottery distribution: a mean period return of +3.8%
    annualises to +155%, and a single -60% period inside the same series
    can leave the compounded path below where it started. The mean is
    what a strategy earns on average; this is what the account actually
    ends up with.
    """
    equity = 1.0
    for r in period_returns:
        equity *= 1.0 + r
    return (equity - 1.0) * 100


def max_drawdown(period_returns: list[float]) -> float:
    equity, peak, worst = 1.0, 1.0, 0.0
    for r in period_returns:
        equity *= 1.0 + r
        peak = max(peak, equity)
        worst = min(worst, equity / peak - 1.0)
    return worst * 100


def by_year(periods: list[tuple[str, float, float]]) -> dict[str, tuple[float, float, int]]:
    """{year: (strategy compounded %, benchmark compounded %, n periods)}.

    The decisive robustness check on any large result: a strategy whose
    whole return lives in one year is a description of that year.
    """
    grouped: dict[str, list[tuple[float, float]]] = {}
    for day, net, bench in periods:
        grouped.setdefault(day[:4], []).append((net, bench))
    return {
        year: (compounded([n for n, _b in rows]), compounded([b for _n, b in rows]), len(rows))
        for year, rows in sorted(grouped.items())
    }


def report(label, result: Result, hold, allocation):
    strat = [net for _d, net, _b in result.periods]
    bench = [b for _d, _n, b in result.periods]
    costs = result.costs + result.borrow_paid
    if not strat:
        print(f"  {label}: no periods")
        return None
    net = annualise(strat, hold)
    mkt = annualise(bench, hold)
    wins = sum(1 for r in strat if r > 0) / len(strat) * 100
    sd = statistics.pstdev(strat) if len(strat) > 1 else 0.0
    sharpe = (statistics.fmean(strat) / sd * (252 / hold) ** 0.5) if sd else 0.0
    # The column that matters, and the one that was missing for three
    # rounds of false positives: the compounded path of the strategy
    # minus the compounded path of the passive alternative, in points
    # over the whole sample.
    #
    # `alpha` above annualises the *mean* period return, which is not
    # what the account earns. On the lottery-shaped distributions this
    # file keeps producing the two disagree in sign: the short book
    # showed +23% alpha while compounding to -5%, and 12-1 momentum
    # showed +6.23% alpha while finishing 35 points behind the universe.
    # A mean is a claim about the average period; `edge` is a claim
    # about the account.
    edge = compounded(strat) - compounded(bench)
    cost_per_year = costs / allocation * 100 / (len(strat) * hold / 252)
    print(
        f"  {label:<16}{len(strat):>9}{net:>9.2f}%{mkt:>9.2f}%"
        f"{net - mkt:>+9.2f}%{wins:>8.0f}%{sharpe:>7.2f}"
        f"{cost_per_year:>8.2f}%"
        f"{edge:>+10.1f}"
    )
    # Returned as well as printed so a caller can collect it. Every
    # automated consumer -- re-validation, and anything built on it --
    # needs these as numbers rather than as a column-aligned string, and
    # parsing that string back out would couple the consumer to the
    # formatting.
    return {
        "label": label.strip(),
        "periods": len(strat),
        "net_per_year": net,
        "passive_per_year": mkt,
        "alpha": net - mkt,
        "win_rate": wins,
        "sharpe": sharpe,
        "cost_per_year": cost_per_year,
        "edge_pp": edge,
    }


def report_tail(result: Result, allocation: float) -> None:
    """The statistics that decide whether a large mean is tradeable.

    Printed separately from the summary row because they are the ones
    that kill a strategy a good annualised figure would sell you.
    """
    strat = [net for _d, net, _b in result.periods]
    if not strat:
        return
    worst_period = min(enumerate(strat), key=lambda pair: pair[1])
    day = result.periods[worst_period[0]][0]
    print(f"    compounded total {compounded(strat):>12,.0f}%"
          f"      max drawdown {max_drawdown(strat):>8.1f}%")
    print(f"    worst period     {worst_period[1] * 100:>12.1f}%  ({day})"
          f"   borrow paid {result.borrow_paid / allocation * 100:>8.1f}% of book")
    if result.worst:
        value, symbol, when = result.worst
        print(f"    worst position   {value * 100:>12.1f}%  ({symbol} from {when})")


def report_years(result: Result) -> None:
    rows = by_year(result.periods)
    print(f"    {'year':<8}{'strategy':>12}{'passive':>12}{'periods':>9}")
    for year, (net, bench, count) in rows.items():
        print(f"    {year:<8}{net:>11.1f}%{bench:>11.1f}%{count:>9}")


def _int_list(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split(",") if part.strip())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lookback", type=int, default=5)
    parser.add_argument("--hold", type=int, default=10)
    parser.add_argument("--positions", type=int, default=5)
    parser.add_argument("--allocation", type=float, default=100_000.0)
    parser.add_argument("--grid", action="store_true")
    parser.add_argument("--breadth", action="store_true",
                        help="hold the signal fixed and vary the position count")
    parser.add_argument("--signal", default="raw", choices=(*SIGNALS, "all"),
                        help="how to rank: raw return, sector-relative, or beta-residual")
    parser.add_argument("--reverse", action="store_true",
                        help="take the top of the ranking instead of the bottom")
    parser.add_argument("--side", default="long", choices=("long", "short"))
    parser.add_argument("--borrow", type=float, default=None,
                        help="annualised borrow rate for shorts, e.g. 0.10 for 10%%; "
                             "omit to sweep a range")
    parser.add_argument("--stop-fill", default="level", choices=("level", "low"),
                        help="where a stopped position is assumed to fill. "
                             "`level` is optimistic (no gap-through), `low` is "
                             "pessimistic (the day's worst tick). Run both: the "
                             "truth is between them")
    parser.add_argument("--stop", type=float, default=0.0,
                        help="model a stop this far below entry, e.g. 0.15 for "
                             "the live book's 15%% brake. 0 (default) models no "
                             "stop, which is what every historical result here used")
    parser.add_argument("--json", action="store_true",
                        help="also emit the result rows as JSON, for an "
                             "automated consumer such as research/revalidate.py")
    parser.add_argument("--detail", action="store_true",
                        help="also print the tail statistics and the per-year breakdown")
    parser.add_argument("--start", default=None,
                        help="begin the sample at this date; with --end it gives a "
                             "split-sample out-of-sample test")
    parser.add_argument("--end", default=None,
                        help="truncate the sample at this date, e.g. 2026-01-01; "
                             "use it to check a result does not live in the final "
                             "partial year")
    parser.add_argument("--skip", type=int, default=0,
                        help="sessions to exclude from the end of the signal window; "
                             "21 is the classic momentum construction")
    parser.add_argument("--lookbacks", type=_int_list, default=(3, 5, 10, 20),
                        help="comma-separated lookbacks for --grid")
    parser.add_argument("--holds", type=_int_list, default=(5, 10, 20),
                        help="comma-separated holds for --grid")
    args = parser.parse_args()

    if args.borrow is not None and args.side == "long":
        parser.error("--borrow applies to --side short")
    borrows = [args.borrow] if args.borrow is not None else (
        BORROW_SWEEP if args.side == "short" else [0.0]
    )

    wanted = list(SIGNALS) if args.signal == "all" else [args.signal]

    print(f"loading corpus (>= {MIN_BARS} bars, from {START}; "
          f"${MIN_PRICE:.0f} floor applied per decision) ...")
    data, volumes, lows = load()
    days = sessions(data)
    if args.start:
        days = [day for day in days if day >= args.start]
    if args.end:
        days = [day for day in days if day < args.end]
    print(f"  corpus {CORPUS}")
    print(f"  {len(data)} symbols, {len(days)} sessions {days[0]} -> {days[-1]}")
    print(f"  allocation ${args.allocation:,.0f} across {args.positions} positions")

    sector_of: dict[str, str] = {}
    if "sector" in wanted:
        labels = sectors.load()
        if not labels:
            print("  no sector cache; run `python3 research/sectors.py` first", file=sys.stderr)
            return 1
        sector_of = {s: g for s, g in labels.items() if s in data}
        covered = len(sector_of) / len(data) * 100
        print(f"  sectors: {len(sector_of)} of {len(data)} symbols labelled "
              f"({covered:.0f}%), {len(set(sector_of.values()))} groups")

    returns: dict[str, array] = {}
    market: array | None = None
    if "beta" in wanted:
        print(f"  aligning daily returns for {BETA_WINDOW}d betas ...", flush=True)
        returns, market = daily_returns(data, days)

    print(f"  side {args.side}"
          + (f", ranking {'top' if args.reverse else 'bottom'} of the sort")
          + (f", borrow {', '.join(f'{b:.0%}' for b in borrows)}"
             if args.side == "short" else ""))

    print()
    if args.side == "short":
        print("  SURVIVORSHIP cuts the other way for a short book: names that")
        print("  spiked and then failed are absent, so the best shorts are the")
        print("  ones missing. This understates a short result. But nothing here")
        print("  margin-calls or force-covers, so every squeeze is survived --")
        print("  which overstates it, and by more.")
    else:
        print("  SURVIVORSHIP: the corpus holds currently-listed names only, so a")
        print("  loser-buying strategy is tested where losers survived. Upper bound.")
    print()
    header = (
        f"  {'signal':<8}{'sched':<8}{'periods':>9}{'net/yr':>9}{'passive':>9}"
        f"{'alpha':>9}{'win':>8}{'sharpe':>7}{'cost/yr':>8}{'edge pp':>10}"
    )

    if args.breadth:
        # A 39% win rate with a positive mean is a lottery distribution at
        # 5 positions. If the expectancy is real, breadth should convert it
        # into something with a Sharpe; if Sharpe stays flat as positions
        # rise, there was no expectancy to converge on.
        combos = [(args.lookback, args.hold, n) for n in (5, 10, 20, 40, 80)]
    elif args.grid:
        combos = [(lb, h, args.positions) for lb in args.lookbacks for h in args.holds]
    else:
        combos = [(args.lookback, args.hold, args.positions)]
    collected: list[dict] = []
    for lookback, hold, positions in combos:
        print(f"lookback {lookback}d"
              + (f" skip {args.skip}d" if args.skip else "")
              + f", hold {hold}d, {positions} positions")
        print(header)
        for signal in wanted:
            for borrow in borrows:
                for label, per_share, minimum in (
                    ("fixed", FIXED_PER_SHARE, FIXED_MIN),
                    ("tiered", TIERED_PER_SHARE, TIERED_MIN),
                ):
                    spec = Spec(lookback, hold, positions, signal, args.side,
                                borrow, args.reverse, args.skip)
                    result = run(data, days, spec, args.allocation, per_share,
                                 minimum, sector_of, returns, market, volumes,
                                 lows, args.stop, args.stop_fill)
                    tag = label if args.side == "long" else f"{label}@{borrow:.0%}"
                    row = report(f"{signal:<8}{tag}", result, hold, args.allocation)
                    if row is not None:
                        row.update(corpus=str(CORPUS), signal=signal, schedule=label,
                                   lookback=lookback, hold=hold, positions=positions,
                                   sessions=len(days), first=days[0], last=days[-1],
                                   symbols=len(data))
                        collected.append(row)
                    if args.detail and label == "fixed":
                        report_tail(result, args.allocation)
                        report_years(result)
        print()
    if args.json:
        # To stdout after the human-readable report, prefixed so a
        # caller can find it without the report confusing a parser.
        print("JSON " + json.dumps(collected))
    return 0


if __name__ == "__main__":
    sys.exit(main())
