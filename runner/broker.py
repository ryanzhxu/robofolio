"""Client for the IBKR Client Portal Gateway -- the only module that places an order.

The gateway at https://localhost:5000/v1/api is kept logged in by a separate
process (IBeam). This module never logs in, never re-authenticates, and
never tries to fix a dead session; it only observes whether the session is
currently authenticated (`is_authenticated`) and reports that upward. A dead
or unreachable gateway must read as "not authenticated" so the caller skips
the run -- the rest of the system depends on that failing closed.

`quote` tolerates the live gateway's "unprimed" snapshot response (a row with
only `conid`, no price fields) by re-requesting once before giving up.

`place_limit_order` always sends `orderType="LMT"` and `tif="DAY"` -- these
are safety constraints, not defaults to be made configurable. It follows
IBKR's confirmation-reply flow: a response with an `id` plus `message` is a
prompt, answered by POSTing `{"confirmed": true}` to `/iserver/reply/{id}`,
up to 3 times. A warning prompt is not a failure; a prompt chain that never
resolves is -- `place_limit_order` returns `submitted=False` rather than
assuming the gateway accepted the order.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from runner import http

_MAX_REPLY_ATTEMPTS = 3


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

    A row missing a usable ticker or quantity is skipped rather than failing
    the whole read.
    """
    body = getter(f"{base}/portfolio/{account_id}/positions/0")
    if not isinstance(body, list):
        return {}
    positions: dict[str, int] = {}
    for row in body:
        if not isinstance(row, dict):
            continue
        ticker = row.get("ticker")
        quantity = row.get("position")
        if not isinstance(ticker, str) or quantity is None:
            continue
        positions[ticker] = int(Decimal(str(quantity)))
    return positions


def resolve_conid(
    base: str, symbol: str, *, poster: Callable[..., Any] = http.post_json
) -> int | None:
    """The contract ID for `symbol`, from the first search result, or None."""
    body = poster(f"{base}/iserver/secdef/search", {"symbol": symbol})
    if not isinstance(body, list) or not body:
        return None
    first = body[0]
    if not isinstance(first, dict) or first.get("conid") is None:
        return None
    return int(first["conid"])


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


def quote(base: str, conid: int, *, getter: Callable[..., Any] = http.get_json) -> Decimal | None:
    """Last price for `conid`, or None if the gateway has no price to give.

    The live gateway's snapshot endpoint needs priming: the first call after
    a session starts frequently returns only `{"conid": ...}` with no price
    fields. If the first read has no price, this re-requests once before
    returning None.
    """
    url = f"{base}/iserver/marketdata/snapshot?conids={conid}&fields=31,84,86"
    price = _last_price(getter(url))
    if price is not None:
        return price
    return _last_price(getter(url))


def _is_confirmation_prompt(entry: dict) -> bool:
    return "id" in entry and "message" in entry


def _parse_order_response(response: Any) -> OrderResult | None:
    """An OrderResult if `response` is final (success or hard failure), else
    None if it's an unresolved confirmation prompt that still needs a reply."""
    if not isinstance(response, list) or not response:
        return OrderResult(False, None, 0, "unexpected response from order endpoint")
    first = response[0]
    if not isinstance(first, dict):
        return OrderResult(False, None, 0, "unexpected response from order endpoint")
    if _is_confirmation_prompt(first):
        return None
    order_id = first.get("order_id")
    if order_id is None:
        return OrderResult(False, None, 0, "order endpoint returned no order_id")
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
        "price": str(limit_price),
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
    return OrderResult(False, None, 0, "confirmation prompt not resolved after maximum reply attempts")
