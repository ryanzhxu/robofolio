"""Client for the IBKR Client Portal Gateway -- the only module that places an order.

The gateway at https://localhost:5000/v1/api is kept logged in by a separate
process (IBeam). This module never logs in, never re-authenticates, and
never tries to fix a dead session; it only observes whether the session is
currently authenticated (`is_authenticated`) and reports that upward. A dead
or unreachable gateway must read as "not authenticated" so the caller skips
the run -- the rest of the system depends on that failing closed.

`quote` handles the live gateway's "unprimed" snapshot response (a row with
only `conid`, no price fields): the first call subscribes, and the data lands
a moment later, so it retries a few times *with a wait between attempts*. An
immediate retry returns the same empty row -- measured on the box -- which is
why every symbol used to fall back to the signals feed's last close.

`place_limit_order` always sends `orderType="LMT"` and `tif="DAY"` -- these
are safety constraints, not defaults to be made configurable. It follows
IBKR's confirmation-reply flow: a response with an `id` plus `message` is a
prompt, answered by POSTing `{"confirmed": true}` to `/iserver/reply/{id}`,
up to 3 times. A warning prompt is not a failure; a prompt chain that never
resolves is -- `place_limit_order` returns `submitted=False` rather than
assuming the gateway accepted the order.
"""

import time

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from collections.abc import Iterable
from typing import Any, Callable

from runner import http

_MAX_REPLY_ATTEMPTS = 3

# A cold snapshot subscription needs a beat between subscribing and reading.
# Three attempts covers the ~1-3s observed on the box; at one run a day the
# worst case (20 symbols x 2 waits) costs under a minute and buys real-time
# prices instead of yesterday's close.
_SNAPSHOT_ATTEMPTS = 3
_SNAPSHOT_PRIME_WAIT_SECONDS = 1.5


@dataclass(frozen=True)
class OrderResult:
    submitted: bool
    order_id: str | None
    filled_quantity: int
    message: str


def is_authenticated(base: str, *, getter: Callable[..., Any] = http.get_json) -> bool:
    """True only on a positive, successful read of the auth flag.

    Any exception (dead gateway, network refusal, malformed response) and
    any response where the flag is missing or not exactly `True` both read
    as "not authenticated" -- never assume a live session.
    """
    try:
        body = getter(f"{base}/iserver/auth/status")
        return body.get("authenticated") is True
    except Exception:
        return False


def list_accounts(base: str, *, getter: Callable[..., Any] = http.get_json) -> list[str]:
    """Account IDs visible to the current session, or [] if the shape is off."""
    body = getter(f"{base}/iserver/accounts")
    accounts = body.get("accounts")
    if not isinstance(accounts, list):
        return []
    return [a for a in accounts if isinstance(a, str)]


def live_positions(
    base: str, account_id: str, *, getter: Callable[..., Any] = http.get_json
) -> dict[str, int]:
    """Current broker-side holdings as {ticker: whole-share quantity}.

    **The symbol field is `contractDesc`, not `ticker`.** Measured against
    the live gateway on 2026-11-16, holding four real positions:

        {"acctId": "DUR304183", "conid": 5552, "contractDesc": "CDNS",
         "position": 6.0, "mktPrice": 309.49, "avgCost": 310.79, ...}

    There is no `ticker` key at all. This had never been verified because
    no position had ever existed -- the endpoint returns [] when flat,
    which proves nothing -- and reading the wrong key made every live read
    return {}. That is the single worst shape this function can return:
    `_confirm_fills` treats an empty read as "no fill information" and
    falls back to submitted quantities, and the next run's reconciliation
    compares {} against a book holding real stock and halts.

    That is exactly what happened on the first day it ever traded. Four
    orders filled, the book recorded them from the submitted quantities,
    and the run still went `degraded`.

    `ticker` is still read first, so a gateway that does supply it keeps
    working. A row missing both, or missing a quantity, is skipped rather
    than failing the whole read.
    """
    body = getter(f"{base}/portfolio/{account_id}/positions/0")
    if not isinstance(body, list):
        return {}
    positions: dict[str, int] = {}
    for row in body:
        if not isinstance(row, dict):
            continue
        ticker = row.get("ticker") or row.get("contractDesc")
        quantity = row.get("position")
        if not isinstance(ticker, str) or quantity is None:
            continue
        positions[ticker] = int(Decimal(str(quantity)))
    return positions


def refresh_positions(
    base: str, account_id: str, *, poster: Callable[..., Any] = http.post_json
) -> None:
    """Drop the gateway's cached copy of the positions list.

    Measured 2026-12-30: 80 seconds after twelve fills `live_positions`
    still answered with the two holdings from before them, and all
    fourteen in the same second this was called. It changes nothing on
    the account.
    """
    poster(f"{base}/portfolio/{account_id}/positions/invalidate", {})


@dataclass(frozen=True)
class Trade:
    symbol: str
    side: str  # "BUY" | "SELL", or the broker's own string if unrecognised
    quantity: Decimal | None
    price: Decimal | None
    time: str  # the gateway's "YYYYMMDD-HH:MM:SS", UTC
    exchange: str
    commission: Decimal | None
    order_ref: str


_SIDES = {"B": "BUY", "S": "SELL"}


@dataclass(frozen=True)
class Fill:
    """What actually happened to one client order ref, per the broker."""

    quantity: Decimal
    price: Decimal  # quantity-weighted average across partial executions
    commission: Decimal


# The furthest back the gateway will report executions.
MAX_TRADE_DAYS = 7


def fills_by_ref(executions: Iterable[Trade]) -> dict[str, Fill]:
    """Executions aggregated by the `cOID` the order was placed with.

    The broker is the authority on three numbers, not one. Quantity was
    already taken from it; price and commission were not, and both were
    wrong in ways that compound:

      - the book recorded the *limit* price, but a limit is a worst case,
        not a fill. Measured on the first live day, every one of four
        orders filled better than its limit -- by 0.19% to 1.03% -- so the
        book overstated what it had spent by $35.75.
      - commission was hard-coded to zero on the grounds that the order
        response does not report one. True of that response; this endpoint
        reports $1.00 per order, and ignoring it understated cost by $4.

    Net $31.75 of drift on day one against a 10,000 allocation, in the one
    number the drawdown kill switch reads.

    Partial executions are summed and the price is quantity-weighted, so a
    split fill is recorded at what was really paid across the pieces rather
    than at whichever row happened to arrive last. A row missing a usable
    quantity or price is skipped: it cannot contribute to a weighted
    average, and guessing would defeat the point of asking the broker.
    """
    totals: dict[str, tuple[Decimal, Decimal, Decimal]] = {}
    for execution in executions:
        ref = execution.order_ref
        if not ref or execution.quantity is None or execution.price is None:
            continue
        if execution.quantity <= 0:
            continue
        quantity, notional, commission = totals.get(
            ref, (Decimal(0), Decimal(0), Decimal(0))
        )
        totals[ref] = (
            quantity + execution.quantity,
            notional + execution.quantity * execution.price,
            commission + (execution.commission or Decimal(0)),
        )
    return {
        ref: Fill(quantity=quantity, price=notional / quantity, commission=commission)
        for ref, (quantity, notional, commission) in totals.items()
    }


def _trade_decimal(value: Any) -> Decimal | None:
    """A gateway numeric field as Decimal, or None if it is not one.

    Every number in a trade row arrives as a *string*, and an absent value
    can be `None` or `""`. A field that will not parse must read as unknown
    rather than raise -- this feeds a report, and losing the whole day's
    trade list to one odd commission field would be a poor trade.
    """
    if value is None:
        return None
    try:
        return Decimal(str(value).strip())
    except InvalidOperation:
        return None


def trades(
    base: str,
    account_id: str,
    *,
    days: int | None = None,
    getter: Callable[..., Any] = http.get_json,
) -> list[Trade]:
    """Executions the gateway reports for `account_id`, newest-first as given.

    `days` is how far back to look, at most `MAX_TRADE_DAYS`. Without it the
    gateway chooses, and is documented to return the current day only.

    This is the authoritative record of what actually happened to the
    account, which is a different and stronger claim than what the strategy
    believes it did: it also shows a diagnostic order, a manual order, or a
    fill the runner never recorded because it crashed between placing and
    writing.

    The endpoint takes no account in its path and answers for every account
    the session can see, so the filter is applied here. A row whose
    `account` is some *other* account is dropped; a row with no account
    field at all is kept, because a missing field is not evidence the fill
    belongs to someone else.

    Parsing is faithful rather than judgmental, as in signals.py: a
    malformed row is skipped instead of failing the batch, and an
    unparseable number becomes None meaning *unknown*.
    """
    query = "" if days is None else f"?days={days}"
    body = getter(f"{base}/iserver/account/trades{query}")
    if not isinstance(body, list):
        return []
    out: list[Trade] = []
    for row in body:
        if not isinstance(row, dict):
            continue
        account = row.get("account")
        if isinstance(account, str) and account and account != account_id:
            continue
        side = str(row.get("side", ""))
        out.append(
            Trade(
                symbol=str(row.get("symbol", "")),
                side=_SIDES.get(side, side),
                quantity=_trade_decimal(row.get("size")),
                price=_trade_decimal(row.get("price")),
                time=str(row.get("trade_time", "")),
                exchange=str(row.get("exchange", "")),
                commission=_trade_decimal(row.get("commission")),
                order_ref=str(row.get("order_ref", "")),
            )
        )
    return out


# IBKR appends a sentinel hit with conid 2147483647 (INT_MAX), no symbol
# and secType BOND to every search response. It is not a contract.
_SENTINEL_CONID = 2147483647


def _stock_candidates(body: Any) -> list[int]:
    """Conids from a search response that could be a common stock.

    A `STK` section is what rules out the futures, index and crypto-perp
    contracts that single- and double-letter tickers collide with.
    Measured on the live gateway 2026-12-01, these were the *first* hits:
    MMC -> Micro E-mini S&P MidCap 400 futures, PEP -> 1k Pepe Perp
    futures, T -> Wheat, CL -> Light Sweet Crude Oil, C -> Cocoa,
    MCD -> EMicro CAD USD, ES -> E-mini S&P 500, MET -> Micro Ether.
    """
    if not isinstance(body, list):
        return []
    conids = []
    for hit in body:
        if not isinstance(hit, dict) or hit.get("conid") is None:
            continue
        conid = int(hit["conid"])
        if conid == _SENTINEL_CONID:
            continue
        sections = hit.get("sections")
        if not isinstance(sections, list):
            continue
        if any(isinstance(s, dict) and s.get("secType") == "STK" for s in sections):
            conids.append(conid)
    return conids


def _usd_stock(base: str, conids: list[int], getter: Callable[..., Any]) -> int | None:
    """The first of `conids` that is a USD-denominated stock, or None.

    **Currency is the discriminator, and the exchange code is not.**
    `secdef/search` carries no currency, so this is a second call -- but
    it is the only field that separates a US listing from the same
    ticker abroad. Measured 2026-12-01:

        AES  listingExchange VALUE  -> USD   (the US listing)
        DFS  listingExchange VALUE  -> USD   (the US listing)
        MMC  listingExchange VALUE  -> GBP   MANAGEMENT CONSULTING GROUP
        AAPL NASDAQ USD / MEXI MXN / TSE CAD / EBS CHF

    An earlier version of this filtered on an allowlist of exchange
    codes with VALUE in it, because VALUE is where the US listings of
    DFS, WBD, K, X and AES appear. That would have resolved `MMC` to a
    GBP-denominated UK company -- a different business, on a venue the
    allowlist called American. The lesson: VALUE is not a US venue, it
    is a code that carries both, and only `currency` says which.

    Batched into one call, so resolution stays two requests per symbol
    however many listings a ticker has.
    """
    if not conids:
        return None
    joined = ",".join(str(c) for c in conids)
    body = getter(f"{base}/trsrv/secdef?conids={joined}")
    rows = body.get("secdef") if isinstance(body, dict) else body
    if not isinstance(rows, list):
        return None
    by_conid = {
        int(r["conid"]): r
        for r in rows
        if isinstance(r, dict) and r.get("conid") is not None
    }
    # `conids` order, not the response's: the search's own ordering is the
    # only preference signal available, and it at least puts a primary
    # listing ahead of a cross-listing more often than not.
    for conid in conids:
        row = by_conid.get(conid)
        if row is None:
            continue
        if row.get("assetClass") != "STK":
            continue
        if str(row.get("currency") or "").upper() == "USD":
            return conid
    return None


def _search_conid(
    base: str, symbol: str, poster: Callable[..., Any], getter: Callable[..., Any]
) -> int | None:
    """The conid of `symbol`'s USD-denominated stock, or None.

    **Never the first hit.** It used to be, and that is how the live
    order path came to resolve `ZS` to Soybean Futures -- logged on
    2026-11-16 as "order not submitted, unexpected response from order
    endpoint", which read like a transport glitch for two weeks. An
    audit of all 435 universe symbols on 2026-12-01 found 33 whose first
    hit was not a stock, every one of them a mega-cap whose ticker
    collides with a futures root.

    Hit order is not stable either: `MCD` returned the CME EMicro
    CAD/USD contract first in one audit and its NYSE listing first an
    hour later, for the same request. So position carries no information
    and the contract has to be identified by what it *is*.

    Returning None is the correct failure. It skips the name, which costs
    one candidate; the alternative was an order against the wrong
    instrument.
    """
    body = poster(f"{base}/iserver/secdef/search", {"symbol": symbol})
    return _usd_stock(base, _stock_candidates(body), getter)


def ibkr_symbol(symbol: str) -> str:
    """`symbol` with a share-class separator spelled the way IBKR spells it.

    IBKR separates a share class with a space where data providers use a
    hyphen or a dot. Measured against the live gateway: "BRK-B" and "BRK.B"
    both return {"error": "No symbol found"}, while "BRK B" returns conid
    72063691, BERKSHIRE HATHAWAY INC-CL B on NYSE.

    BRK-B is in the configured screener universe, so without this the runner
    could never price or trade it. It failed closed -- no conid means no
    quote and no order -- but it silently skipped a name the strategy was
    supposed to consider.
    """
    return symbol.replace("-", " ").replace(".", " ")


def resolve_conid(
    base: str,
    symbol: str,
    *,
    poster: Callable[..., Any] = http.post_json,
    getter: Callable[..., Any] = http.get_json,
) -> int | None:
    """The contract ID for `symbol`, or None.

    Tries the symbol as given, then IBKR's share-class spelling. The original
    goes first deliberately: it is what the signals feed uses, and rewriting
    unconditionally would guess at a translation the gateway may not want.
    """
    conid = _search_conid(base, symbol, poster, getter)
    if conid is not None:
        return conid
    alternate = ibkr_symbol(symbol)
    if alternate == symbol:
        return None
    return _search_conid(base, alternate, poster, getter)


# IBKR decorates field 31 with a single-letter status prefix instead of
# returning a bare number: "C355.63" when the value is a closing price,
# "H..." when the contract is halted. Observed live on DUR349510 outside
# trading hours. Decimal("C355.63") raises, so without stripping the prefix
# the price is silently discarded and the caller falls back -- which is
# indistinguishable from having no market-data entitlement at all, and is
# exactly how this was misdiagnosed. The number itself is a real price.
_PRICE_STATUS_PREFIXES = "CH"


def _parse_price(value: Any) -> Decimal | None:
    """Field 31 as a Decimal, tolerating IBKR's status prefix. None if unusable."""
    if value is None:
        return None
    text = str(value).strip().lstrip(_PRICE_STATUS_PREFIXES)
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _last_price(body: Any) -> Decimal | None:
    if not isinstance(body, list) or not body:
        return None
    row = body[0]
    if not isinstance(row, dict):
        return None
    return _parse_price(row.get("31"))


def quote(
    base: str,
    conid: int,
    *,
    getter: Callable[..., Any] = http.get_json,
    sleeper: Callable[[float], Any] = time.sleep,
) -> Decimal | None:
    """Last price for `conid`, or None if the gateway has no price to give.

    The live gateway's snapshot endpoint needs priming: the first call for a
    contract subscribes to it and returns only `{"conid": ...}` with no price
    fields. The data lands a moment later, so retrying *immediately* gets the
    same empty row -- measured on the box against two cold contracts: a
    back-to-back retry returned None for both, and the same call three
    seconds later returned 60.62 and 101.50.

    Every contract is cold at the start of a daily run, so an immediate retry
    meant every symbol silently fell back to the signals feed's last close
    while real-time quotes were sitting right there. Hence the wait between
    attempts. `sleeper` is injectable so tests stay instant.
    """
    url = f"{base}/iserver/marketdata/snapshot?conids={conid}&fields=31,84,86"
    for attempt in range(_SNAPSHOT_ATTEMPTS):
        price = _last_price(getter(url))
        if price is not None:
            return price
        if attempt < _SNAPSHOT_ATTEMPTS - 1:
            sleeper(_SNAPSHOT_PRIME_WAIT_SECONDS)
    return None


# US equities tick at a cent, and the gateway rejects a price that is not on
# the tick. The signals feed's JSON floats arrive with artefacts like
# 1092.2099609375, so the price has to be quantized before it goes out.
_TICK = Decimal("0.01")


def wire_price(limit_price: Decimal) -> float:
    """`limit_price` as the gateway wants it: a cent-quantized JSON *number*.

    Two separate things were wrong here, both measured against the live
    gateway with /orders/whatif:

      price as NUMBER 1.00    -> 200
      price as STRING "1.00"  -> 400

    The payload previously sent `str(limit_price)`, so every live order would
    have been rejected with an opaque 400 -- the suite never caught it
    because its transports are injected, and manual curl checks happened to
    send a bare number.

    The float is deliberate and confined to this one boundary: JSON has no
    decimal type and the gateway parses the field as a double regardless, so
    a Decimal cannot survive the wire. Quantizing to the cent first means the
    float is exact for every price this strategy can send, and it also puts
    the price on the tick, which the gateway requires.
    """
    return float(limit_price.quantize(_TICK, rounding=ROUND_HALF_UP))


def _is_confirmation_prompt(entry: dict) -> bool:
    return "id" in entry and "message" in entry


# How much of an unrecognised response to quote back. Enough to identify
# the shape and read an error message, short enough that a log line stays
# one line.
_RESPONSE_EXCERPT = 400


def _describe(response: Any) -> str:
    """A short, safe rendering of whatever the gateway actually sent."""
    text = repr(response)
    if len(text) > _RESPONSE_EXCERPT:
        text = text[:_RESPONSE_EXCERPT] + "..."
    return text


def _parse_order_response(response: Any) -> OrderResult | None:
    """An OrderResult if `response` is final (success or hard failure), else
    None if it's an unresolved confirmation prompt that still needs a reply.

    An unrecognised response quotes itself back in the message. This cost a
    real order: on 2026-11-16, the first day the strategy traded, four
    orders filled and a fifth (ZS) failed with a bare "unexpected response
    from order endpoint" -- which says only that the gateway did not send
    what this function expected, and nothing whatsoever about what it *did*
    send. The run log is the only record an unattended process leaves, and
    a diagnostic that omits the evidence cannot be diagnosed later.

    This is the same failure as the `ticker` / `contractDesc` bug the day
    before: an error path nobody had ever seen real data from.
    """
    if not isinstance(response, list) or not response:
        return OrderResult(
            False, None, 0, f"unexpected response from order endpoint: {_describe(response)}"
        )
    first = response[0]
    if not isinstance(first, dict):
        return OrderResult(
            False, None, 0, f"unexpected row in order response: {_describe(response)}"
        )
    if _is_confirmation_prompt(first):
        return None
    order_id = first.get("order_id")
    if order_id is None:
        return OrderResult(
            False, None, 0, f"order endpoint returned no order_id: {_describe(first)}"
        )
    return OrderResult(True, str(order_id), 0, str(first.get("order_status", "")))


def place_limit_order(
    base: str,
    account_id: str,
    conid: int,
    side: str,
    quantity: int,
    limit_price: Decimal,
    order_ref: str,
    *,
    poster: Callable[..., Any] = http.post_json,
) -> OrderResult:
    """Place a day limit order. Never market, never a longer time-in-force.

    Walks the IBKR confirmation-reply chain (warnings such as "no market
    data available" are not failures) up to `_MAX_REPLY_ATTEMPTS` times. If
    the chain never resolves within that limit, returns `submitted=False`
    rather than assuming the gateway accepted the order.
    """
    order = {
        "acctId": account_id,
        "conid": conid,
        "orderType": "LMT",
        "side": side,
        "quantity": quantity,
        "price": wire_price(limit_price),
        "tif": "DAY",
        "cOID": order_ref,
    }
    response = poster(f"{base}/iserver/account/{account_id}/orders", {"orders": [order]})

    for _ in range(_MAX_REPLY_ATTEMPTS):
        result = _parse_order_response(response)
        if result is not None:
            return result
        prompt_id = response[0]["id"]
        response = poster(f"{base}/iserver/reply/{prompt_id}", {"confirmed": True})

    result = _parse_order_response(response)
    if result is not None:
        return result
    return OrderResult(
        False,
        None,
        0,
        "confirmation prompt not resolved after maximum reply attempts: "
        f"{_describe(response)}",
    )
