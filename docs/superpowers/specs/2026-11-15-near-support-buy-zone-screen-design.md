# Near-support buy-zone screen — design

Written 2026-11-15. Supersedes nothing; extends
`2026-11-11-daily-paper-trading-runner-design.md`, which built a runner
that works and has never traded.

## Intent

Robofolio has logged 193 decisions and placed zero orders. The runner,
the order path, the book, the kill switch and the digest all work. What
has never arrived is a `buy_now`.

This design makes `buy_now` reachable **without loosening a single
threshold**, by correcting which support level the signals service
measures against and by giving the screen enough names to find something.

The distinction is the whole point. Robofolio could be made to trade
tomorrow by promoting `short_term_trade_only`, which is 42% of all
signal. That would produce fills and prove nothing. The requirement is
real signal on real opportunities, and if the honest answer on a given
day is "nothing qualifies", the system should say so and stay flat.

## Why it is idle — measured, not inferred

The deployed rule is **not** the Python in
`analyst_service/core/entry_engine.py`. That file describes a similar
family of rule and is not what runs. Production is the Worker's own JS
(`cloudflare-api/src/index.js`, `chooseEntryAssessment`):

> **Provenance warning.** The live Worker is not the checked-out tree
> either. `GET /health` reports providers (`technical_engine:
> "decision-engine-v1"`, `yahoo_chart`, `fear_greed`) that appear in no
> file on `archive/prod-cutover-wip-2026-10-11`. The live source is
> almost certainly `feature/technical-engine-hard-cutover` — 2684 lines
> against the 2028 checked out, last touched 2026-10-15, and the only
> branch carrying `deploy-prod.yml`. On that branch
> `chooseEntryAssessment` and the `supportLevels` sort are byte-identical
> to what is quoted here, and the live `/entry` response for PFE matches
> that code exactly, so **the diagnosis holds and the line numbers do
> not**. Confirm the live branch before editing anything.

```
nearSupport    = price <= supportLevels[0] * 1.03
nearResistance = price >= resistanceLevels[0] * 0.985
overextended   = rsi14 > 75
buy_now  ⟸  !overextended && !nearResistance && nearSupport
             && rsi14 <= 60 && regime != "risk_off"
```

There is no ideal-buy-zone condition at all, despite `ideal_buy_zone`
being the most prominent field in the response.

The defect is in the indices. Both level arrays are sorted so that `[0]`
is the **widest** lookback (`index.js:351-356`):

```js
supportLevels    = [low20, low50, low90].filter(finite).sort((a, b) => a - b)   // [0] = deepest low
resistanceLevels = [high20, high50, high90].filter(finite).sort((a, b) => b - a) // [0] = highest high
```

So `nearSupport` asks whether price is within 3% of its ~3-month **low**,
not within 3% of the support it is actually resting on. The Python
version treats `support_levels[0]` as the *nearest* support — its own
fallback constructs `[price - atr, price - 2*atr]`, nearest first. The JS
sort inverts that meaning. Judged to be unintentional.

Measured against 16 hand-picked beaten-down names on 2026-11-15:

| Support used | Names within 3% |
|---|---|
| Deepest (production today) | **0 of 16** — nearest miss F at +4.1% |
| Nearest below price | **PFE at +1.2%** qualifies; NKE +3.5% just outside |

PFE: price 28.89, nearest support 28.54, RSI 45, not near resistance — a
clean `buy_now` under the rule exactly as written.

Second cause, independent of the first: the universe is
~60 hand-written symbols (`screener_service/config/universes.yaml`;
SP500 = 20 mega-caps, NASDAQ100 = 10, DOW = 7). A dip screen over
mega-caps near their highs is structurally incapable of finding a dip.
Those names are vetoed by `nearResistance` before `nearSupport` is ever
evaluated, which is exactly the observed distribution: 51
`wait_for_breakout_confirmation`, 0 `buy_now`.

Third: **`limit` truncates the universe before any data is fetched**, not
after scoring — `const symbols = tickers.slice(0, requestBody?.limit ?? 25)`.
Robofolio sends `SCREEN_LIMIT = 20` (`runner/run.py:76`). With a 20-name
universe that slice is a no-op, which is why it has never mattered; point
robofolio at 500 names unchanged and it would still only ever examine the
first 20. Any widening is inert until this is addressed.

Fourth, and a correction to an earlier claim in this document's drafting:
a live test submitted 40 tickers and got 23 back, and that was attributed
to the opportunity screen's fundamental filters. **That attribution was
wrong.** `apply_filters` is Python that does not run; the deployed JS has
no filter that removes a name from `results`. The only name-dropping path
is `catch { continue }` around the per-symbol snapshot fetch. So the 17
missing names were most likely **provider data gaps**, which is a
materially worse problem than a filter: a ~40% coverage hole on exactly
the beaten-down names this screen exists to find cannot be fixed by
widening the universe or correcting the rule. Establishing the true cause
is the first task below, ahead of any implementation.

## Measured 2026-11-16 — two of this document's premises are now settled

`deploy/buy_zone_probe.py` recomputed the deployed rule locally over a
98-name diversified sample, using the `support_levels` / `current_price`
that `/entry` already returns. No server change was needed to learn this.

**Data coverage is not the problem.** 98 of 100 names returned usable
levels (one 500, one with no levels). So the "17 of 40" loss was *not*
provider coverage — it is specific to `/screen/custom`'s own pipeline,
which fetches bulk fundamentals rather than the technical snapshot
`/entry` uses. **Consequence: build the screen on the `/entry` technical
path, not the screen's fundamentals path.** The feared ~40% coverage hole
does not exist.

**The fix works, and is worth much less than this document assumed:**

| Rule variant | buy_now hits |
|---|---|
| prod (deepest support) | **0 / 98** |
| nearest support (the fix) | **1 / 98 (1.0%)** |
| nearest support + nearest resistance | 1 / 98 |

**`nearResistance` does not matter.** Zero names qualify under
nearest-support but fail under the symmetric fix. The "symmetry is a
trap" reasoning above was defensible but is empirically moot; measurement
settles it, as this document demanded, and either choice is fine.

**Widening the universe is not the lever this document thought it was.**
On a broad sample the service returned `short_term_trade_only` 60,
`wait_for_pullback` 28, `wait_for_breakout_confirmation` 10, `buy_now` 0.
Going from 20 names to 500 mostly adds `short_term_trade_only`. The
binding constraint is the *rule*, not the universe size.

**The expensive half of this design is probably unnecessary.** 50 names
probe in **3.8 seconds** at 5 workers. And because robofolio fans out
`/entry` per symbol — it already does, 20 at a time — each call carries
its own subrequest budget, so the 1000-subrequest ceiling never applies
and no KV namespace or cron trigger is required. A 150-name universe is
affordable today with no new infrastructure.

**The caveat that governs everything above: n = 1.** A 1.0% rate resting
on a single qualifying name (PFE, +1.2% over nearest support, RSI 45) is
not a rate. `buy_zone_probe.py` is therefore scheduled daily at 10:45 ET;
a week of runs turns this into a distribution. **Do not build the
infrastructure until that distribution exists** — at 1% a 150-name
universe yields ~1-2 candidates a day, which is enough to start
accumulating evidence against a 5-position cap, and at 0.2% it yields
nothing and the rule needs rethinking rather than scaling.

## Goals

- `buy_now` becomes reachable on genuine near-support conditions, with no
  threshold relaxed and no assessment promoted.
- The screen selects on proximity to support, rather than labelling entry
  after selecting on fundamentals.
- A universe large enough that a few candidates surface on a normal day.
- Robofolio trades the result **autonomously**, with no human step.
- The same list is readable by a human, for manual action.

## Non-goals

- Changing robofolio's money guards: allocation, per-position size,
  position cap, settled-cash funding, drawdown kill switch all stay as
  they are.
- Promoting `short_term_trade_only` or `long_term_investment_candidate`.
  Still ignored by v1.
- Intraday or faster-than-daily operation. One run a day stands.
- Touching the quant box or designing the quant strategy.

## Anti-goals

Things that would make this a failure even if it technically works:

- **Fills produced by loosening a threshold.** Activity without signal is
  worse than idleness, because it looks like evidence.
- **A human approval step.** Robofolio's purpose is zero human in the
  loop. A screen that emails a candidate and waits is the opposite of the
  goal, not a cautious version of it.
- **Screening logic living in robofolio.** It would duplicate a system
  that already exists and break the separation the runner committed to:
  `signals.py` a faithful thin client, `decide.py` pure.
- **Two divergent definitions of the same signal**, one in the Worker for
  the web UI and one in robofolio for trading.

## Constraints

- Robofolio is **stdlib-only**, Python 3.12, no venv on the box
  (`deploy/install.sh:11`). No new dependency may appear.
- Robofolio runs **once a day** from one cron box. It cannot fan out over
  hundreds of symbols itself within that budget.
- The monorepo checkout is on `archive/prod-cutover-wip-2026-10-11` with
  untracked directories. The deployed Worker was last modified
  2026-10-16. **Do not `wrangler deploy` from that tree** without first
  resolving which branch is actually live; doing so ships unknown WIP.
- `workers.dev` and `api.stock.ryanxu.dev` both answer. Robofolio's
  default is the latter (PR #3).
- Redeploy to the box is manual (`deploy/install.sh`). CI proves a commit,
  never that the box runs it.
- Robofolio's screening request contract today is
  `POST /screen/opportunities {universe, limit}` → `results[].symbol`,
  consumed in rank order, and **that order is load-bearing** — see
  `decide.assess_set`.

## Decisions, and why

**Both changes live in the monorepo; robofolio changes almost nothing.**
The support defect is a bug in the service's own stated semantics, so it
is fixed at the source where every consumer benefits — patching it in
robofolio would leave the web UI and position-lens rendering a wrong
assessment forever. The screen belongs there because the machinery
already exists (universe resolution, bulk fundamentals, caching, regime
detection, a cache-warmer Action) and because the Worker is at the edge
with provider credentials, which a once-a-day cron box is not.

**`nearSupport` is fixed to the nearest support at or below price.**
That is `max(level for level in support_levels if level <= price)`, with
a documented fallback when price is below every level.

**`nearResistance` deliberately keeps the widest high, and gets a
comment saying so.** Symmetry is a trap here: "fixing" resistance to the
nearest level above price would make the veto fire far more often and
could re-close the gate this design opens. The existing behaviour is
defensible on its own terms — *do not buy within 1.5% of a 3-month
high* — so it is kept as an intentional rule rather than left looking
accidental. **The builder must measure both variants before settling
this**; the measurement, not the argument, decides.

**The universe becomes a real, static, broad list** — actual index
membership, on the order of 500 names, checked into the monorepo. Static
rather than fetched: index membership moves slowly, and a new data
provider dependency for it would add a failure mode to the one host the
strategy cannot work without. Refreshing it is a deliberate commit.

**The new screen must not slice the universe before fetching, and
robofolio's `SCREEN_LIMIT` must stop doubling as a universe bound.**
`limit` should cap *returned candidates*, not how many names get looked
at. Without this, every other decision here is inert.

**A quiet day is `ok`, not `degraded`.** This is a change to
`runner/run.py`, and a real one: `_signal_health` currently returns a
reason whenever the screen is empty — with text that hardcodes the old
20-name assumption — and that reason downgrades the run to `degraded`
(`run.py:614-616`), which must not report success to the monitor. A
genuinely selective near-support screen returns zero on many ordinary
days, so as it stands this design's intended quiet day fires an outage
alert every time, and the alert would soon be ignored. The replacement
rule: an empty screen alone is a normal flat day and reports `ok` with
the candidate count; `degraded` is reserved for the screen being empty
**and** no entry being usable, which is the condition that actually
indicates a broken screener. This is deliberately narrower than today's
guard and is the one place this design trades alerting sensitivity for
signal. It is my call, not the user's, and is flagged as such.

**The broad list becomes a new universe key; it does not replace
`SP500`.** `UNIVERSES` is shared by `/screen/undervalued`,
`/screen/opportunities`, `/screen/watchlist`, `/screen/custom`,
`/screen/demand-shock` and `/trending`, and `normalizeUniverse` silently
falls back to `SP500` for an unknown name. Because `limit` slices before
fetching, replacing `SP500` would not raise cost — it would silently
change *which* names every existing screen and the web UI page shows, and
nothing would surface that. Robofolio therefore also changes
`SCREEN_UNIVERSE`, a one-line constant, which keeps its delta trivial
even though it is no longer only a path change.

**Robofolio's decision logic is untouched; its configuration and one
guard are not.** The original framing of this design — "robofolio changes
almost nothing" — was too strong and is corrected here. If the endpoint
keeps the `{universe, limit}` → ranked-symbols contract, then
`decide.py`, `book.py`, sizing, the cap and the kill switch all stay
exactly as they are, and the existing flow — screen, `/entry` per
candidate, act on `buy_now` — works unchanged. But robofolio does need:
the screen path (`fetch_screen` hardcodes `/screen/opportunities`),
`SCREEN_UNIVERSE`, `SCREEN_LIMIT` decoupled from universe size, the
`_signal_health` quiet-day rule above, and possibly the `http` timeout
depending on how the fan-out question resolves. Four small changes and
one guard, not zero.

**Robofolio keeps distrusting the service for bounds, never for opinion.**
`KNOWN_ASSESSMENTS` validation stays, unknown assessments still never
trade, and every money guard is untouched. The service is trusted to
supply a view; it is never trusted to say how much money moves.

## Left to the builder

- The exact nearest-support expression and its fallback when price sits
  below every level.
- Whether `nearResistance` keeps the widest high, **decided by
  measurement** against a real universe, not by argument. Note when
  designing that measurement: live PFE returns `resistance_levels:
  [31.44, 31.44, 31.44]` — for many names all three lookback windows
  produce the same high, so "widest" and "nearest" are the same number
  and the comparison is a no-op. Report it over names where the windows
  actually differ, or it will look as though the choice does not matter.
- The quality floor, if any, for the new screen, and its justification.
- The endpoint's name and whether it is a new path or a mode on an
  existing screen — constrained only by keeping robofolio's request
  contract.
- **First task, before any implementation: establish why 17 of 40 names
  came back missing.** If they are provider data gaps, measure the
  coverage hole across the intended universe. A large hole on beaten-down
  names invalidates the approach and must change the plan rather than be
  worked around.
- The provider fan-out strategy. **The claim that "the machinery already
  exists" does not hold for caching**, and that correction matters: the
  screen is a strictly sequential `for (const symbol of symbols) { await
  getSnapshot(symbol) }` at two upstream calls per symbol; `requestCache`
  is a module-global `Map` with a 30-second TTL; there is no KV binding,
  no `caches.default`, and no `scheduled` handler in the Worker; and
  `cache-warmer.yml` warms a Redis backend the Worker reports as
  `not_available`, so against the Worker it is a no-op. Robofolio's
  `http.post_json` also has a hardcoded `timeout = 15`. 500 names cannot
  return inside that. 500 × 2 subrequests = 1000, which is exactly the
  Workers per-request subrequest ceiling before the regime snapshot is
  counted. Resolving this is a precondition, not an optimisation, and it
  is the subject of an open question to the user below.
- How the candidate list reaches a human page on `stock.ryanxu.dev`.
- Resolving which monorepo branch is deployable before anything ships.

## Verification

The design is not done when tests pass. It is done when:

1. The corrected rule is shown, on a real universe, to produce
   candidates on an ordinary day — with the count reported, including if
   that count is zero.
2. Robofolio places a real paper order off that signal and the trade
   appears in the digest's Trades section.
3. `live_positions` field names are confirmed against a real position
   (the one-shot order-path test on 2026-11-16 answers this
   independently).
4. The screen is re-run across several sessions to show the candidate
   count is neither zero every day nor implausibly large.
