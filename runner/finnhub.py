"""Live quotes from Finnhub -- the only real-time price source available here.

Measured during a live session on 2026-11-13, which is why this exists:

  IBKR, signal box  : no price fields at all during market hours
  IBKR, quant box   : flag "DPB" -- D for Delayed, ~15 minutes behind
  Finnhub free tier : ages of 0.1-0.6 minutes, prices moving through the day

IBKR serves the last close happily when the market is *shut* and withholds
live quotes during trading, which is the signature of having no real-time
subscription. So the broker, the venue we execute at, cannot tell us where
the market is while we are trading. Finnhub can.

Using one venue's price to set limits at another is a real compromise --
the quote we act on is not the book we trade against -- but the honest
alternative on the signal box is yesterday's close, which is worse by a
wide margin.

Licence note: Finnhub's self-serve tiers are personal, non-commercial use.
Fine for a personal paper experiment; it does not follow this code if the
project is ever monetised.
"""

from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from runner import http

ENDPOINT = "https://finnhub.io/api/v1/quote"


def quote(
    symbol: str,
    api_key: str,
    *,
    getter: Callable[..., Any] = http.get_json,
) -> Decimal | None:
    """Current price for `symbol`, or None if unavailable.

    Finnhub returns `c` for the current price and `0` when it has nothing
    for a symbol, so a zero is treated as absent rather than as a price --
    sizing against a price of zero would be catastrophic, and `floor(alloc/0)`
    would raise before it got that far.

    Share classes use a dot here ("BRK.B"), not IBKR's space ("BRK B") nor
    the hyphen the screener emits ("BRK-B"); measured against the live API,
    both the hyphen and dot forms resolve, so the screener's own spelling is
    passed through unchanged.
    """
    if not api_key:
        return None
    url = f"{ENDPOINT}?symbol={symbol}&token={api_key}"
    body = getter(url)
    if not isinstance(body, dict):
        return None
    current = body.get("c")
    if current is None:
        return None
    try:
        price = Decimal(str(current))
    except InvalidOperation:
        return None
    return price if price > 0 else None
