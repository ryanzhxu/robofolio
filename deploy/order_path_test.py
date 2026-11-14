"""One-shot: prove the order path end to end, then leave no trace.

Diagnostic, not strategy. The runner would never place this -- no signal
has ever said buy -- so this is a deliberate probe of the last stretch of
the system that has never executed: submit -> fill -> what the positions
endpoint actually returns -> sell -> flat.

The question it exists to answer: `broker.live_positions` reads `ticker`
and `position` from /portfolio/{account}/positions/0, and those field
names have never been verified, because no position has ever existed. The
endpoint returns [] when flat, which proves nothing. Live-mode
reconciliation depends on them: if they are wrong, `live_positions`
returns {} and every run that holds something halts on a false mismatch.
One real position settles it.

Deliberately kept OUT of the strategy's state. It never opens the
strategy database, so there is nothing to reset afterwards and no way for
a diagnostic to corrupt the book the kill switch reads. It verifies the
broker-level facts; the runner's own book handling is already covered by
the suite.

Safety, because this places real orders in the paper account:
  - one share, one symbol, hard-capped -- no sizing logic to get wrong
  - aborts unless the session is authenticated AND the account matches
  - buys, then always attempts to sell back out, even if the checks fail
  - leaves the account flat; a failure to flatten is logged loudly and
    will trip the next run's reconciliation, which halts rather than trades

Scheduled for a single date rather than a recurring slot, and timed well
clear of the 10:00 ET runner so an open position cannot collide with its
reconciliation.
"""

import json
import os
import ssl
import sys
import time
import urllib.request
from datetime import datetime, timezone

GATEWAY = os.environ.get("ROBOFOLIO_GATEWAY_BASE", "https://localhost:5000/v1/api")
ACCOUNT = os.environ.get("ROBOFOLIO_ACCOUNT_ID", "")

SYMBOL, CONID = "AAPL", 265598
QUANTITY = 1  # hard cap; this is a probe, not a position
SLIPPAGE = 0.50  # cross the spread so it actually fills
FILL_WAIT_SECONDS = 60

_CTX = ssl._create_unverified_context()
_AGENT = {"User-Agent": "robofolio-order-path-test/1.0"}


def _get(path):
    request = urllib.request.Request(f"{GATEWAY}{path}", headers=_AGENT)
    with urllib.request.urlopen(request, timeout=20, context=_CTX) as response:
        return json.loads(response.read())


def _post(path, payload):
    request = urllib.request.Request(
        f"{GATEWAY}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30, context=_CTX) as response:
        return json.loads(response.read())


def log(message):
    print(f"  {message}", flush=True)


def snapshot():
    """Primed snapshot: the first call for a contract only subscribes."""
    path = f"/iserver/marketdata/snapshot?conids={CONID}&fields=31,84,86"
    for attempt in range(4):
        rows = _get(path)
        row = rows[0] if isinstance(rows, list) and rows else {}
        if row.get("31") is not None:
            return row
        if attempt < 3:
            time.sleep(1.5)
    return {}


def place(side, price):
    """Submit one order, answering any confirmation prompt."""
    order = {
        "acctId": ACCOUNT, "conid": CONID, "orderType": "LMT", "side": side,
        "quantity": QUANTITY, "price": round(price, 2), "tif": "DAY",
        "cOID": f"pathtest-{side}-{int(time.time())}",
    }
    response = _post(f"/iserver/account/{ACCOUNT}/orders", {"orders": [order]})
    for _ in range(3):
        first = response[0] if isinstance(response, list) and response else {}
        if "id" in first and "message" in first:
            log(f"{side}: answering prompt -- {str(first.get('message'))[:90]}")
            response = _post(f"/iserver/reply/{first['id']}", {"confirmed": True})
            continue
        return first
    return {"error": "prompt chain never resolved"}


def raw_positions():
    return _get(f"/portfolio/{ACCOUNT}/positions/0")


def wait_for_position(want_held: bool):
    """Poll until the position appears or clears. Returns the raw rows."""
    for _ in range(FILL_WAIT_SECONDS // 3):
        rows = raw_positions()
        held = bool(rows) if isinstance(rows, list) else False
        if held == want_held:
            return rows
        time.sleep(3)
    return raw_positions()


def main():
    print(f"=== order path test {datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')} ===")

    if not ACCOUNT:
        log("ABORT: ROBOFOLIO_ACCOUNT_ID is unset")
        return 1
    if _get("/iserver/auth/status").get("authenticated") is not True:
        log("ABORT: gateway session is not authenticated")
        return 1
    accounts = _get("/iserver/accounts").get("accounts") or []
    if accounts != [ACCOUNT]:
        log(f"ABORT: expected exactly [{ACCOUNT}], gateway reports {accounts}")
        return 1
    existing = raw_positions()
    if existing:
        log(f"ABORT: account is not flat, refusing to add to it: {json.dumps(existing)[:200]}")
        return 1
    log(f"preflight ok -- {ACCOUNT} authenticated and flat")

    quote = snapshot()
    ask = quote.get("86")
    if ask is None:
        log(f"ABORT: no ask price available; snapshot was {json.dumps(quote)[:160]}")
        return 1
    ask = float(str(ask).lstrip("CH"))
    log(f"{SYMBOL} ask {ask}")

    bought = place("BUY", ask + SLIPPAGE)
    log(f"BUY response: {json.dumps(bought)[:200]}")

    rows = wait_for_position(want_held=True)
    print()
    log("RAW /portfolio/{account}/positions/0 -- the whole point of this test:")
    print(json.dumps(rows, indent=2)[:1200])
    print()
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        keys = sorted(rows[0].keys())
        log(f"field names present: {keys}")
        for expected in ("ticker", "position"):
            state = "PRESENT" if expected in rows[0] else "*** ABSENT ***"
            log(f"  broker.live_positions expects {expected!r}: {state}")
            if expected in rows[0]:
                log(f"    value: {rows[0][expected]!r}")
    else:
        log("no position rows came back -- the buy may not have filled")

    # Always attempt to flatten, whatever the checks above found.
    quote = snapshot()
    bid = quote.get("84")
    bid = float(str(bid).lstrip("CH")) if bid is not None else ask
    sold = place("SELL", bid - SLIPPAGE)
    log(f"SELL response: {json.dumps(sold)[:200]}")

    final = wait_for_position(want_held=False)
    if final:
        log(f"*** NOT FLAT: {json.dumps(final)[:300]}")
        log("*** the next run will halt on a reconciliation mismatch, which is")
        log("*** fail-safe, but this needs clearing by hand")
        return 1
    log("flat again -- account left as found, strategy database untouched")
    return 0


if __name__ == "__main__":
    sys.exit(main())
