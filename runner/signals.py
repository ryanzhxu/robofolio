"""Client for the external signals service (screener + per-symbol entry assessment).

The service is a deployed Cloudflare Worker, reachable over plain HTTPS
and unauthenticated. Both endpoints are POST, so both fetch functions take
an injectable `poster` so tests never touch the network.

Parsing here is deliberately faithful, not judgmental: `fetch_entry` keeps
whatever `entry_assessment` string the service returned, even one outside
`KNOWN_ASSESSMENTS`. Deciding what to do with an unrecognised value is a
later module's job (it must refuse to act on it); this layer only reports
what the service said.
"""

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from runner import http

KNOWN_ASSESSMENTS: frozenset[str] = frozenset(
    {
        "buy_now",
        "wait_for_pullback",
        "wait_for_breakout_confirmation",
        "avoid",
        "short_term_trade_only",
        "long_term_investment_candidate",
    }
)


@dataclass(frozen=True)
class EntrySignal:
    symbol: str
    assessment: str
    current_price: Decimal | None
    invalidation_level: Decimal | None
    reason: str
    # The technical levels the assessment was derived from. Parsed because
    # the service's own near-support comparison reads the *deepest* of
    # these rather than the nearest one below price, and the correction
    # (runner/nearsupport.py) needs the same inputs the service had.
    support_levels: tuple[Decimal, ...] = ()
    resistance_levels: tuple[Decimal, ...] = ()


_RSI_IN_REASON = re.compile(r"RSI\s+(\d+)")


def rsi_from_reason(reason: str) -> int | None:
    """The RSI the service embedded in its prose, or None if not stated.

    RSI is not a field on the response; it appears only inside `reason`
    ("RSI 61 - vs 20D 2.9% - ..."). The decision rule needs it, so it is
    recovered here rather than guessed at. An absent or unparseable value
    is None, which the rule treats the way the service treats a null RSI.
    """
    match = _RSI_IN_REASON.search(reason or "")
    return int(match.group(1)) if match else None


def _decimal_tuple(value: Any) -> tuple[Decimal, ...]:
    """A JSON array of numbers as Decimals, skipping anything unusable."""
    if not isinstance(value, list):
        return ()
    out = []
    for item in value:
        if item is None:
            continue
        try:
            out.append(Decimal(str(item)))
        except InvalidOperation:
            continue
    return tuple(out)


def _decimal_or_none(value: Any) -> Decimal | None:
    # JSON numbers arrive as floats; Decimal(str(value)) avoids baking in
    # the float's binary rounding artefact.
    return None if value is None else Decimal(str(value))


def fetch_screen(
    base: str, universe: str, limit: int, *, poster: Callable[..., Any] = http.post_json
) -> list[str]:
    """Ranked candidate symbols from the screener, in the order returned.

    A missing or non-list "results" yields an empty candidate list -- that is
    a valid "nothing to consider today" outcome, not an error. A result row
    with no usable "symbol" is skipped rather than failing the whole batch.
    """
    body = poster(f"{base}/screen/opportunities", {"universe": universe, "limit": limit})
    results = body.get("results")
    if not isinstance(results, list):
        return []
    symbols = []
    for result in results:
        symbol = result.get("symbol") if isinstance(result, dict) else None
        if isinstance(symbol, str) and symbol:
            symbols.append(symbol)
    return symbols


def fetch_entry(
    base: str, symbol: str, *, poster: Callable[..., Any] = http.post_json
) -> EntrySignal:
    """Per-symbol entry assessment. Tolerates null or absent price fields."""
    body = poster(f"{base}/entry", {"symbol": symbol})
    return EntrySignal(
        symbol=symbol,
        assessment=body.get("entry_assessment", ""),
        current_price=_decimal_or_none(body.get("current_price")),
        invalidation_level=_decimal_or_none(body.get("invalidation_level")),
        reason=body.get("reason", ""),
        support_levels=_decimal_tuple(body.get("support_levels")),
        resistance_levels=_decimal_tuple(body.get("resistance_levels")),
    )
