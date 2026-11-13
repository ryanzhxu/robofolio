"""Measure whether a speed edge is reachable from this box. Diagnostic only.

Throwaway measurement, not part of the runner. Places no orders and touches
no strategy state.

The question: can a strategy here profit by being faster than the other
side? That is not a code question, so this measures the four numbers that
decide it, rather than asserting them.

  1. Round-trip latency to the gateway, per request (p50 / p95 / max).
     The floor on how fast this box can observe or act on anything.

  2. How often a quote actually changes. Polling faster than the data
     updates buys nothing -- if the top of book refreshes a few times a
     second, there is no millisecond signal to trade on, whatever the
     latency is. Measured as distinct `_updated` stamps seen per second.

  3. The spread, in cents and basis points. The prize being raced for.
     Compare it against commission to see whether the race pays at all.

  4. Order-path latency, via /orders/whatif -- the same validation path a
     real order takes, without placing one. The delay between deciding and
     the order existing at the broker.

Run during market hours. Outside them, quotes do not update and (2) reads
zero, which says nothing about the market.

Rate limits are respected deliberately: short bursts at a modest poll rate,
not sustained hammering, because tripping IBKR's pacing limits would both
corrupt the measurement and risk the session the runner depends on.
"""

import json
import os
import ssl
import statistics
import sys
import time
import urllib.request
from datetime import datetime, timezone

GATEWAY = os.environ.get("ROBOFOLIO_GATEWAY_BASE", "https://localhost:5000/v1/api")
ACCOUNT = os.environ.get("ROBOFOLIO_ACCOUNT_ID", "")

SYMBOL, CONID = "AAPL", 265598
BURST_SECONDS = 30
POLL_HZ = 5  # modest on purpose; see the rate-limit note above
WHATIF_SAMPLES = 5

_CTX = ssl._create_unverified_context()  # loopback gateway, self-signed
_AGENT = {"User-Agent": "robofolio-latency-probe/1.0"}


def _timed_get(url):
    """(parsed body, elapsed milliseconds)."""
    start = time.perf_counter()
    request = urllib.request.Request(url, headers=_AGENT)
    with urllib.request.urlopen(request, timeout=15, context=_CTX) as response:
        body = json.loads(response.read())
    return body, (time.perf_counter() - start) * 1000


def _timed_post(url, payload):
    start = time.perf_counter()
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20, context=_CTX) as response:
        body = json.loads(response.read())
    return body, (time.perf_counter() - start) * 1000


def _stats(name, samples, unit="ms"):
    if not samples:
        print(f"  {name}: no samples")
        return
    ordered = sorted(samples)
    p = lambda q: ordered[min(len(ordered) - 1, int(len(ordered) * q))]
    print(
        f"  {name}: n={len(samples)} p50={p(0.50):.1f}{unit} "
        f"p95={p(0.95):.1f}{unit} max={ordered[-1]:.1f}{unit} "
        f"mean={statistics.fmean(samples):.1f}{unit}"
    )


def main():
    stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    print(f"=== latency probe {stamp} ===")

    url = f"{GATEWAY}/iserver/marketdata/snapshot?conids={CONID}&fields=31,84,86,6509"
    _timed_get(url)  # prime the subscription; the first call never has a price
    time.sleep(2)

    latencies, spreads_c, spreads_bps = [], [], []
    stamps, rows_seen = [], 0
    deadline = time.time() + BURST_SECONDS

    while time.time() < deadline:
        try:
            body, ms = _timed_get(url)
        except Exception as exc:
            print(f"  poll error: {type(exc).__name__}: {exc}")
            break
        latencies.append(ms)
        row = body[0] if isinstance(body, list) and body else {}
        rows_seen += 1
        updated = row.get("_updated")
        if updated is not None:
            stamps.append(updated)
        try:
            bid, ask = float(row["84"]), float(row["86"])
            if ask > bid > 0:
                spread = ask - bid
                spreads_c.append(spread * 100)
                spreads_bps.append(spread / ((ask + bid) / 2) * 10_000)
        except (KeyError, TypeError, ValueError):
            pass
        time.sleep(max(0.0, 1 / POLL_HZ))

    distinct = len(set(stamps))
    print(f"\n  symbol {SYMBOL} | polled {rows_seen}x over ~{BURST_SECONDS}s at {POLL_HZ}Hz")
    _stats("gateway round trip", latencies)
    _stats("spread (cents)", spreads_c, unit="c")
    _stats("spread (bps)", spreads_bps, unit="bp")
    print(f"  distinct quote updates: {distinct} in {BURST_SECONDS}s "
          f"= {distinct / BURST_SECONDS:.2f}/s")
    if distinct <= 1:
        print("    (one or fewer updates -- market closed, or the feed is not ticking)")

    if ACCOUNT:
        print()
        order = {
            "acctId": ACCOUNT, "conid": CONID, "orderType": "LMT",
            "side": "BUY", "quantity": 1, "price": 1.00, "tif": "DAY",
        }
        whatif = []
        for _ in range(WHATIF_SAMPLES):
            try:
                _, ms = _timed_post(
                    f"{GATEWAY}/iserver/account/{ACCOUNT}/orders/whatif",
                    {"orders": [order]},
                )
                whatif.append(ms)
            except Exception as exc:
                print(f"  whatif error: {type(exc).__name__}: {exc}")
                break
            time.sleep(1)
        _stats("order path (whatif, places nothing)", whatif)

    print()
    print("  Read it like this: a speed edge needs the quote-update rate to be")
    print("  high enough that there is something to react to, and the spread to")
    print("  exceed round-trip latency plus commission. If updates/s is low or")
    print("  the spread is a cent or two, the race is not winnable from here.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
