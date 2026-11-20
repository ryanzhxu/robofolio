# Research findings transferable to the signal approach

Written 2026-11-20. Everything here came out of trying to build the
*quant* book and failing four times. The failures produced method that
the signal book can use, and two observations about the signal path
itself.

**Why this document is in robofolio and not finance-monorepo.** The
signal engine lives in the monorepo, which is where this arguably
belongs. The monorepo's working tree sits on
`archive/prod-cutover-wip-2026-10-11` and its `main` is ~264 files and
42k insertions behind the code actually in production, so committing
findings there would file them against a branch nobody reads. Move this
once that convergence is resolved. The same reasoning put
`tools/archive_corpus.py` here.

---

## 1. Two things about the live signal path

### 1a. The liquidity filter is already there — this is a check that passed

`screener_service/core/filters.py` enforces
`min_avg_dollar_volume_usd: 5000000`, computed in
`fundamentals_bulk.py` as `price * avg_volume` from live fundamentals.
That is the same threshold this research arrived at independently, on
live rather than adjusted prices, which is the correct input. **The
signal path does not have the defect described in section 2.**

### 1b. But every filter in that file is fail-open

```python
if market_cap is not None and market_cap < float(filters["min_market_cap_usd"]):
if avg_dollar_volume is not None and avg_dollar_volume < ...:
if ... and price is not None and price < 5:
```

A name whose `avg_volume`, `market_cap` or `price` is **missing** from
the bulk fundamentals response passes all four gates. The names most
likely to have absent data are the thin, newly-listed and
irregularly-reported ones — exactly the cohort the filters exist to
remove. The failure is silent: nothing is rejected, nothing is logged
as rejected, and the name proceeds to scoring.

Whether this matters depends on how often the bulk endpoint returns
partial rows, which is unmeasured. Worth counting before changing
anything — if it is never null, this is a non-issue; if it is
occasionally null, the fix is to treat missing as rejected and record
the reason, so the quantity becomes visible.

---

## 2. The defect that invalidated four rounds of my own results

A `$100` minimum price floor was applied to **adjusted** closes. It
surfaced from one outlier — a short position that lost 310% of notional
in RTB on 2018-05-17:

```
2018-05-16   126.00      volume      5
2018-05-17   210.00      volume    189
2018-05-18   420.00      volume     21
```

Every price an exact multiple of 21: a 1:21 reverse split. The stock
really traded at **$6**, on five shares a day.

**A price floor on an adjusted series does the opposite of its job.** It
is meant to keep the universe in names whose quote sits on a penny tick.
Applied to adjusted prices it *admits* former microcaps, because a
reverse split multiplies their entire price history above the threshold.

Transferable rules:

- **Filter on the price that traded, never on an adjusted one.** If the
  dataset only has adjusted closes — as ours does, built with
  `auto_adjust=True` — a raw-price floor is not available from it and
  should not be faked.
- **Prefer dollar volume to a price floor** in any case. Price is a
  weak proxy for what you actually want, which is "can a position of my
  size get filled." Dollar volume is the thing itself.
- **Selecting on extremes selects on bad prints.** Any rule that ranks
  by largest N-day move is simultaneously a filter for the thinnest
  books and the worst data. This is the mechanism by which the defect
  did more damage to the signal than to the universe.

The tell was visible for days before I chased it: the equal-weighted
universe return was **2.61%/yr**. Liquid US equities over 2018–2026
compound near 11%. A benchmark that implausible is a data problem, and
the same number had already exposed an earlier hindsight bug. **Sanity
check the benchmark before the strategy.**

---

## 3. Report the compounded path, not an annualised mean

This produced three separate false positives in `research/backtest.py`.

`alpha` there annualises the *mean* period return. `edge` compounds the
actual sequence and subtracts the compounded passive sequence. On
lottery-shaped distributions they disagree **in sign**, and the mean is
always the flattering one:

| strategy | annualised mean | compounded reality |
|---|---|---|
| short extreme winners | +23.13% alpha | **−5%** total, from +1.00 |
| 12-1 momentum, full sample | +6.23% alpha | +36.5 pp vs passive |
| 12-1 momentum, ex-final-year | −1.92% alpha | **−44.2 pp** vs passive |

A mean is a claim about the average period. The compounded path is a
claim about the account. When they disagree, the account is right.

If any monorepo backtest reports an average or annualised return
without the compounded path beside it, that number can be positive
while the strategy loses money.

---

## 4. Always test whether the result lives in the last few months

12-1 momentum looked real: +6.23% alpha, Sharpe 0.50, 57% win rate, six
of nine grid cells positive, costs negligible. Truncating the sample at
2026-01-01 flipped **every ranking** to negative.

The corpus ends 2026-07-10, so 2026 contributed six periods — and +59%
of them. An effect that lives in the last seven months of an eight-year
sample is a description of those seven months.

`--start` and `--end` make this one flag. There is no reason for any
backtest result to be reported without it.

---

## 5. The factor-control diagnostic, which is the most useful thing here

Three rankings are implemented: raw return, sector-neutral (real SEC SIC
codes, `research/sectors.py`), and beta-residual. Running a signal
through all three is a cheap and surprisingly sharp diagnostic:

- **Controls degrade the signal** → the "edge" *was* factor exposure.
  Short-horizon reversal did this: raw −6.79%, and on the polluted
  universe the controls looked three times worse.
- **Controls improve the signal** → the edge is genuinely
  idiosyncratic. Momentum did this: raw +3.54%, sector-neutral +6.23%,
  beta-residual +6.52%.

**This applies directly to the signal engine's entry rules.** The live
observation that prompted it: on a market-wide selloff the screener
produced **60 qualifying candidates at once**. Sixty candidates on one
day is not sixty opportunities — it is one observation, the market fell,
and a "dip to support" rule fires on everything at once because support
is defined against the name's own recent price.

Two concrete suggestions:

1. **Count candidates against the market's move.** If the daily
   candidate count correlates with the index return, the entry rule is
   measuring beta. This is also the most likely explanation for the
   unexplained buy-zone hit-rate drift from **1.0% to 36.8%** over five
   days — worth testing directly, because if the hit rate is a function
   of the market rather than of the names, the screen is a market timer
   wearing a stock picker's clothes.
2. **Try a sector-relative support definition.** "Fell to support
   relative to its sector" cannot fire market-wide, because the sector
   median moves with the sector. `research/sectors.py` supplies the
   labels from one SEC Financial Statement Data Set download (one
   request, 7,392 tickers, 35 groups, 91% corpus coverage).

---

## 6. Short-horizon reversal contaminates the most recent month

Measured here independently, and it is the reason the classic momentum
construction skips the last month before ranking.

For the signal book this cuts the other way and is worth knowing: a
rule that enters on a **few-day** dip is entering inside the window
where short-horizon moves do not persist. Our own grid found 11 of 12
short-horizon cells negative. If signal entries are timed on 3–10 day
weakness, that timing is drawing from a distribution we have measured to
have no edge — the *selection* may still be good, but the entry timing
is not contributing.

---

## 7. Costs, and when they matter

Measured from this account, not a textbook:

```
IBKR Pro Fixed    $0.005/share, $1.00 minimum per order
IBKR Pro Tiered   $0.0035/share, $0.35 minimum per order
```

- At days-to-weeks holds, costs are 0.2–0.7%/yr and **not** the binding
  constraint. Every strategy here died of having no edge, not of fees.
- The minimum bites on **breadth**, not on turnover. At 80 positions in
  a $100k book each is $1,250 and the $1.00 minimum is 0.08% a side. A
  strategy that needs diversification to show a Sharpe cannot get it in
  one small account.
- Switching Fixed → Tiered is worth roughly 0.3 pp/yr at 210% monthly
  turnover and ~0.1 pp at signal-book pace. Real, small, still pending.

---

## 8. Survivorship bias, and which direction it points

The corpus holds **currently listed** names only.

- **Long strategies that buy weakness** are flattered: the losers in
  the sample survived by construction. Every long figure here is an
  upper bound, and it is worst for exactly the buy-the-dip shape the
  signal book uses.
- **Short strategies** are understated: the names that spiked and then
  failed are the missing ones.

The corpus is also a **point-in-time artifact**. Adjusted prices are
retroactively restated on every dividend — measured PFE 3.2%, KO 0.6%,
AAPL 0.2%, CDNS 0.0% — so a refresh that overwrites
`full-us-common-v1` destroys the reproducibility of everything measured
against it. A refresh must write `v2`. This is still unconfirmed and the
failure is silent.

---

## What was tested and ruled out, so it is not retried

| approach | verdict |
|---|---|
| cross-sectional short-horizon reversal, long-only | 11 of 12 grid cells negative; positive cell moved when the data was fixed |
| same, sign-flipped (buy short-term winners) | −64% alpha on the polluted universe; both tails lose |
| short extreme winners | +23% alpha, −5% compounded; worst position −200% of notional (AMC, 2021-05-25); borrow is not the binding constraint, the squeeze tail is |
| 12-1 momentum, long-only, 1–3 month holds | right sign, controls help, costs negligible — and the entire edge is in the final partial year |
| short-horizon, split-sample selected | no cell positive in both halves; see below |

### The split-sample test, which is the one that should have been run first

Select on 2018–2022, validate on 2023–2026, sector-neutral, 20
positions. Alpha and `edge` in points:

| lookback / hold | in-sample alpha | out-of-sample alpha | verdict |
|---|---|---|---|
| 3 / 10 | **+1.35%** (best IS) | −4.17% | fails |
| 5 / 10 | +0.38% | −0.97% | flat in both |
| 5 / 5 | −7.05% (near-worst IS) | **+4.76%** (best OOS) | fails |

**No cell is positive in both halves.** The in-sample winner is
negative out-of-sample; the out-of-sample winner was one of the worst
in-sample. Twelve cells, zero persistence — the signature of selecting
on noise.

One incidental lesson worth carrying: out-of-sample `net/yr` looks much
better than in-sample for *every* cell (7–9% passive in 2018–2022
against 13–15% in 2023–2026). That is the market, not the strategy, and
it is why `net/yr` must never be read without `alpha` and `edge`
beside it. A strategy report that improves purely because the sample
period was bullish will look like progress.

**This is the test to apply to signal-engine changes.** Any threshold
tuned on history — support bands, RSI cutoffs, hurdle levels — should
be chosen on one period and measured on another. It is one extra flag
(`--start` / `--end` here) and it is the difference between a tuned
parameter and a fitted one.

The recurring pattern: **the exploitable side keeps being the short
one**, and `runner/book.py` forbids a negative position. That constraint
is binding rather than incidental — though the AMC result says lifting
it naively would be worse, not better.
