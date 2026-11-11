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

from dataclasses import dataclass
from decimal import Decimal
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
    )
