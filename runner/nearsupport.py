"""Corrects the signals service's near-support comparison, client-side.

**This is a workaround, and it is meant to be deleted.** The right home
for this fix is the service, where every consumer benefits -- the web UI
still renders the uncorrected assessment. It lives here because the
production Worker's provenance is currently unknown (168 hand-uploaded
versions matching no branch) and deploying it would ship unidentified
code to a live service. When the service is fixed, delete this module and
the call site in run.py; nothing else depends on it.

## What it corrects, and why that is not inventing a signal

The service decides `buy_now` with (`chooseEntryAssessment`):

    support     = support_levels[0]       # array sorted ASCENDING
    resistance  = resistance_levels[0]    # array sorted DESCENDING
    nearSupport = price <= support * 1.03

Both arrays hold the 20-, 50- and 90-bar extremes, so `[0]` is the
*deepest* low and the *highest* high. "Near support" therefore asks
whether price is within 3% of its ~3-month low rather than within 3% of
the support it is actually resting on. Measured over 98 names, that rule
fires 0 times; reading the nearest support instead fires once.

Every threshold here is the service's own: 1.03, 0.985, RSI 75 and 60.
The only change is *which* support level the comparison reads. This does
not loosen the gate, invent a signal, or promote an assessment the
service declined to give -- it evaluates the service's rule on the
service's numbers with the index it was evidently meant to use.

## What it will not touch

`avoid` is never overridden. It is an exit instruction, and upgrading it
would suppress a sale the strategy was told to make.

An assessment outside `KNOWN_ASSESSMENTS` is never overridden either. The
runner's refusal to act on an unrecognised value is a safety property,
and quietly rewriting it to something actionable would convert "the
service said something we do not understand" into a trade.

Only the four non-acting assessments can be upgraded, and only to
`buy_now`.
"""

from decimal import Decimal

from runner.signals import KNOWN_ASSESSMENTS, EntrySignal, rsi_from_reason

# The service's own constants (ENTRY_RULES in the Worker's data.js).
NEAR_SUPPORT_MULT = Decimal("1.03")
NEAR_RESISTANCE_MULT = Decimal("0.985")
OVERBOUGHT_RSI = 75
AGGRESSIVE_MAX_RSI = 60

# Assessments that mean "no action" and may therefore be upgraded. `avoid`
# and `buy_now` are deliberately absent.
_UPGRADABLE = frozenset(
    {
        "wait_for_pullback",
        "wait_for_breakout_confirmation",
        "short_term_trade_only",
        "long_term_investment_candidate",
    }
)


def nearest_support(levels: tuple[Decimal, ...], price: Decimal) -> Decimal | None:
    """The highest support at or below `price`, or None if price is below all.

    None rather than a fallback to the lowest level: if price has broken
    under every known support there is no support to be "near", and
    inventing one would be the same class of error this module exists to
    fix.
    """
    below = [level for level in levels if level <= price]
    return max(below) if below else None


def nearest_resistance(levels: tuple[Decimal, ...], price: Decimal) -> Decimal | None:
    """The lowest resistance at or above `price`, or None if price is above all."""
    above = [level for level in levels if level >= price]
    return min(above) if above else None


def corrected_assessment(
    signal: EntrySignal, band: Decimal = NEAR_SUPPORT_MULT - Decimal(1)
) -> str | None:
    """`"buy_now"` if the service's rule fires on the nearest support, else None.

    None means "leave the service's answer alone" -- it is not a verdict,
    just the absence of a correction.

    `band` is how far above the nearest support still counts as "near" it.
    It defaults to the service's own 3% so the function alone reproduces
    the service's rule; production passes a tighter value as a buy/hold
    spread. Tightening *entry* while leaving the exit untouched is the
    cost mitigation Novy-Marx & Velikov measured as most effective, and it
    is safe here because the band only ever makes this stricter than the
    service -- it can never manufacture a signal the service's own rule
    would not have produced at 3%.

    Measurement note: the resistance comparison keeps the service's
    `resistance_levels[0]` (the highest high). Using the nearest
    resistance instead changed no outcome across 98 names, so the
    service's behaviour is preserved rather than altered on a second axis
    for no measured benefit.
    """
    if signal.assessment not in _UPGRADABLE:
        return None
    if signal.assessment not in KNOWN_ASSESSMENTS:
        return None
    price = signal.current_price
    if price is None or price <= 0 or not signal.support_levels:
        return None

    support = nearest_support(signal.support_levels, price)
    if support is None or support <= 0:
        return None

    rsi = rsi_from_reason(signal.reason)
    if rsi is not None and rsi > OVERBOUGHT_RSI:
        return None
    if rsi is not None and rsi > AGGRESSIVE_MAX_RSI:
        return None

    if signal.resistance_levels:
        if price >= signal.resistance_levels[0] * NEAR_RESISTANCE_MULT:
            return None

    if price > support * (Decimal(1) + band):
        return None
    return "buy_now"


def explain(signal: EntrySignal) -> str:
    """One line for the decision log: how far above its nearest support."""
    price = signal.current_price
    support = (
        nearest_support(signal.support_levels, price)
        if price is not None and signal.support_levels
        else None
    )
    if price is None or support is None or support <= 0:
        return "no usable nearest support"
    return (
        f"{(price / support - 1) * 100:.1f}% over nearest support {support} "
        f"(service read {signal.support_levels[0]}), RSI {rsi_from_reason(signal.reason)}"
    )
