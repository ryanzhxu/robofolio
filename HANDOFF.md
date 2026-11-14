# robofolio — handoff

Written 2026-11-13. Read this before changing anything; it records *why*
things are the way they are, which the code cannot tell you.

The canonical design is
`docs/superpowers/specs/2026-11-11-daily-paper-trading-runner-design.md`
and the plan it produced is in `docs/superpowers/plans/`. This file covers
what happened *after* those: what was measured, what turned out to be
wrong, and what is still open.

---

## Where it stands

The **signal strategy** is built, deployed, live, and running itself daily.
The **quant strategy** does not exist beyond a box with a broker session on it.

| | signal | quant |
|---|---|---|
| Box | `autotrade-signal-ca` 40.233.110.191 | `autotrade-quant-ca` 192.18.155.102 |
| Paper account | `DUR304183` | `DUR349510` |
| Paper username | `ryanzhxu8paper` | `ryanzhxupaperquant` |
| Parent live account | `U29789447` | `U26461109` |
| IBeam session | authenticated | authenticated |
| Runner deployed | yes | **no** |
| Strategy designed | yes | **no** |

Both parent live accounts are unfunded and unused. **Do not close them** —
a paper account is a mirror of a live one and dies with it.

**Nothing has ever traded.** 160+ decisions logged, zero orders from the
strategy, equity still exactly 10,000. Not only because of dry-run (now
off) — no signal has ever been `buy_now` or `avoid`.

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

The pattern: **measure on the real system, during the conditions that
matter.** Every one of these came from asserting instead of checking.

---

## Open questions

**The strategy is idle, and that is the real question.** Of every signal
received, ~43% are `short_term_trade_only`, which v1 deliberately ignores,
and `buy_now`/`avoid` have never once appeared. Whether to promote
`short_term_trade_only` is a strategy decision that should be made from
dry-run evidence — but there is no evidence while nothing acts. This is
the most important open item and it is not an infrastructure problem.

**`live_positions` field names are unverified.** `broker.live_positions`
reads `ticker` and `position`; no position has ever existed to confirm
them, and the endpoint returns `[]` when flat. Live reconciliation depends
on them. The one-shot scheduled for 2026-11-16 10:30 ET answers this.

**The quant strategy has no design.** The user's first instinct was
millisecond HFT; that was abandoned on the measurements above. The open
direction is a systematic strategy whose edge is a statistical pattern
rather than speed. Nothing has been designed.

**The signal box has no market-data entitlement** while the quant box has
delayed. If the sharing setting attached to one username, pointing it at
`ryanzhxu8paper` may fix it.

**Per-run NAV logging** from the design was never implemented. In dry-run
it adds nothing; once real orders flow it is the only independent
cross-check on the book.

**No auto-deploy.** `git push` and "the box is running that code" are
unrelated events, and this already caused a scheduled run to use stale
code. Redeploy is a manual step after every commit.

---

## Operating it

```bash
# deploy (syncs runner/ and deploy/, installs the cron block)
./deploy/install.sh ubuntu@40.233.110.191

# run by hand
ssh ubuntu@40.233.110.191 'cd ~/robofolio && set -a && . ~/.env && set +a && python3 -m runner.run --once'

# the logs
~/robofolio/{runner,price_probe,latency_probe,order_path_test,digest}.log
```

**Schedule** (UTC in cron, ET here; EST offsets): runner 10:00 daily ·
price probe 09:35/10:05/12:00/15:55 · latency probe 09:45/11:00/15:30 ·
digest 16:15 · one-shot order-path test 2026-11-16 10:30 only.

**Clearing a tripped halt** is deliberately manual — see the README. The
kill switch has no programmatic un-halt, on purpose.

**Config** lives in `~/.env` on the box, never in git:
`IBEAM_ACCOUNT/PASSWORD`, `ROBOFOLIO_ACCOUNT_ID/DB_PATH/DRY_RUN/`
`HEALTHCHECK_URL/FINNHUB_KEY/RESEND_API_KEY/RESEND_FROM/RESEND_TO`.

`ROBOFOLIO_DRY_RUN` is currently **`false`** — it can place real paper
orders. Only the exact string `"false"` enables that; anything else is
dry-run.

**Finnhub licence:** self-serve tiers are personal, non-commercial use.
Fine for a personal experiment; it does not follow this code if monetised.

---

## The throwaway bits

`deploy/price_probe.py`, `deploy/latency_probe.py` and
`deploy/order_path_test.py` are diagnostics, not strategy. The latency
probe has served its purpose and can go. Delete their cron entries when
the questions they answer are closed.
