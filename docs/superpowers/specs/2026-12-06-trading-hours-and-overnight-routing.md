# Trading hours, and whether robofolio can reach the overnight session

Written 2026-12-06, the night NYSE Arca's extended session launches.

**Verdict: no change needed tonight, and no code change would help.**
Our orders expire at the close (verified), and this gateway will not
route outside regular hours (refuted by probe). The second half is a
negative result for a workaround I proposed myself.

---

## What is actually launching

Asked whether "the NYSE will start doing 23h trading" required a change
by the next night. Researched 2026-12-05:

- **NYSE *Arca*, Nasdaq, Cboe EDGX, MEMX and 24X** move to a 23-hour
  weekday session. **NYSE proper is unchanged.**
- Sessions: Overnight 9PM-4AM, Early 4AM-9:30AM, Core 9:30AM-4PM, Late
  4PM-8PM ET.
- **Limit orders only** outside Core.

Robofolio holds NYSE and NASDAQ listings and prices every order from
Finnhub at 10:00/10:20 ET, squarely inside Core. So the launch changes
nothing about when we trade. The only live question was whether it
changes what happens to an order we have already sent.

## Question 1: does `tif: DAY` now mean a 23-hour day?

`runner/broker.py` hardcodes `"tif": "DAY"` (~line 561). If `DAY` were
reinterpreted as the new extended session, an unfilled order would sit
exposed overnight instead of expiring -- a real change in risk with no
code change on our side.

IBKR's own documentation pages return 403 to automated fetches, so this
was settled against the gateway instead. One order on the paper quant
account, 1 share AAPL, limit 20% below market so it cannot fill,
cancelled in a `finally` (`/tmp/day_probe.py`):

    timeInForce     = CLOSE
    orderDesc       = Buy 1 AAPL Limit 276.70, Day
    listingExchange = NASDAQ.NMS

**`DAY` = `CLOSE`. Verified, from the system of record.** We expire at
the close and carry no overnight exposure. Both probe orders cancelled,
"still active afterwards: 0", 20 positions intact.

## Question 2: can we trade the overnight session at all?

Asked for a workaround that would let the app trade whenever the market
is open. I proposed routing on the `exchange` field, since
`valid_exchanges` for AAPL does list `IBEOS`, `T24X` and `EARLY`.

**The probe refuted it.** The same order with
`exchange: "IBEOS"` and `outsideRth: true` came back **identical** to
the plain one -- same `timeInForce = CLOSE`, same
`listingExchange = NASDAQ.NMS`, same `"Day"` description, no trace of
either field. The gateway accepted both and ignored them.

An earlier time-in-force sweep (`/tmp/tif_probe.py`, validate-only via
`/orders/whatif`) had already shown `OVERNIGHT` and `PAX` rejected.

Strictly, the readback cannot distinguish "ignored" from "accepted but
not echoed". `listingExchange` still reading `NASDAQ.NMS` makes the
simpler reading the right one, and in either case **there is no
*verified* route** -- which is the bar that matters before pointing a
live book at one.

### A false positive caught on the way

An earlier `exchange` sweep appeared to accept `OVERNIGHTX` and `EOS`,
venues that do not exist. `/orders/whatif` ignores the `exchange` field
entirely, so it accepts any string. The sweep was discarded rather than
reported. **A validate-only endpoint that ignores a field cannot test
that field** -- which is why question 2 needed real orders.

## What this leaves

Being able to trade extended hours is a **different API surface**, not
a code change: CPAPI may simply not expose the overnight destination,
and the TWS API or the GUI may be required. That is a decision to take
before any work, so nothing was built.

Deliberately **not** built: the session-time guard that would make the
runner refuse to place outside core hours. It is the right shape of
change -- an explicit window beats relying on `DAY` meaning what it
means today -- but `DAY = CLOSE` means nothing is exposed right now, and
a guard written before the routing question is settled would be written
against the wrong assumption.

## If this is revisited

1. Re-run `/tmp/day_probe.py` **after** the launch. `DAY = CLOSE` was
   measured the evening *before* NYSE Arca's first extended session; the
   semantics are a broker-side setting and could change with it. This is
   the one result here with a shelf life.
2. Any claim about routing has to come from a **real order's readback**,
   not from `whatif` and not from `valid_exchanges`.
3. Check whether the venue appears in the *fill*, not the acknowledgement
   -- the `fills` table now records enough to tell.
