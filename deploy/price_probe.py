"""Compare IBKR's snapshot price against Finnhub's, at the same instant.

Diagnostic only: read-only, places no orders, touches no strategy state.

Why this exists. Every check of IBKR's market data so far happened outside
trading hours, so "is this feed live?" was never actually answered -- an
entitlement flag reading `R` is not proof the values tick. Staring at one
feed cannot settle it either, because a 15-minute-delayed feed still
updates; it just lags. Two independent feeds read at the same moment can:
in a moving market, a delayed feed and a real-time one visibly diverge,
and the size of that gap is the answer.

Run it during market hours. Output is one line per symbol:

  SYM  ibkr=<flag> last=<x> bid=<y> ask=<z>  finnhub=<c> age=<min>  delta=<abs> <pct>

A `delta` consistently near zero means IBKR is keeping up with real time.
A persistent gap in one direction, in a market that is moving, means it is
not.

Reads the gateway base and the Finnhub key from the environment, so run it
with ~/.env sourced. The key is never printed.
"""

import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

SYMBOLS = ("AAPL", "NVDA", "MSFT", "GOOGL", "META")

GATEWAY = os.environ.get("ROBOFOLIO_GATEWAY_BASE", "https://localhost:5000/v1/api")
FINNHUB_KEY = os.environ.get("ROBOFOLIO_FINNHUB_KEY", "")

_UNVERIFIED = ssl._create_unverified_context()  # loopback gateway, self-signed
_AGENT = {"User-Agent": "robofolio-price-probe/1.0"}


def _get(url, context=None):
    request = urllib.request.Request(url, headers=_AGENT)
    with urllib.request.urlopen(request, timeout=15, context=context) as response:
        return json.loads(response.read())


def ibkr_conid(symbol):
    body = urllib.request.Request(
        f"{GATEWAY}/iserver/secdef/search",
        data=json.dumps({"symbol": symbol}).encode(),
        headers={"Content-Type": "application/json", **_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(body, timeout=15, context=_UNVERIFIED) as response:
        rows = json.loads(response.read())
    return rows[0].get("conid") if isinstance(rows, list) and rows else None


def ibkr_snapshot(conid):
    """Snapshot after priming. The first call subscribes and returns no price."""
    url = f"{GATEWAY}/iserver/marketdata/snapshot?conids={conid}&fields=31,84,86,6509"
    for attempt in range(4):
        rows = _get(url, context=_UNVERIFIED)
        row = rows[0] if isinstance(rows, list) and rows else {}
        if row.get("31") is not None:
            return row
        if attempt < 3:
            time.sleep(1.5)
    return {}


def finnhub_quote(symbol):
    if not FINNHUB_KEY:
        return None
    url = f"https://finnhub.io/api/v1/quote?symbol={symbol}&token={FINNHUB_KEY}"
    return _get(url)


def _number(value):
    """A float from a possibly status-prefixed IBKR price, else None."""
    if value is None:
        return None
    try:
        return float(str(value).strip().lstrip("CH"))
    except ValueError:
        return None


def main():
    stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    print(f"=== price probe {stamp} ===")
    if not FINNHUB_KEY:
        print("  (ROBOFOLIO_FINNHUB_KEY unset -- IBKR side only, no comparison)")

    for symbol in SYMBOLS:
        try:
            conid = ibkr_conid(symbol)
            row = ibkr_snapshot(conid) if conid else {}
            flag = row.get("6509", "-")
            last = _number(row.get("31"))
            bid = _number(row.get("84"))
            ask = _number(row.get("86"))

            fh = finnhub_quote(symbol) or {}
            fh_last = fh.get("c")
            fh_ts = fh.get("t") or 0
            age = round((time.time() - fh_ts) / 60, 1) if fh_ts else None

            if last is not None and fh_last:
                delta = abs(last - fh_last)
                pct = delta / fh_last * 100
                cmp_text = f"delta={delta:.2f} ({pct:.3f}%)"
            else:
                cmp_text = "delta=n/a"

            print(
                f"  {symbol:6} ibkr={flag:6} last={last} bid={bid} ask={ask}"
                f"  finnhub={fh_last} age_min={age}  {cmp_text}"
            )
        except urllib.error.HTTPError as exc:
            print(f"  {symbol:6} HTTP {exc.code} {exc.reason}")
        except Exception as exc:  # diagnostic: never let one symbol stop the rest
            print(f"  {symbol:6} ERROR {type(exc).__name__}: {exc}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
