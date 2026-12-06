"""Candidate ranking features, none of which is a plain past return.

Every strategy this project has tested -- short-horizon reversal, its sign
flip, shorting extreme winners, 12-1 momentum -- ranks on
`close(t) / close(t-k) - 1`. Four variations on one idea, and
`research/nullrun.py` has now shown that idea's selection to be
indistinguishable from drawing names out of a hat.

So the question is whether anything *else* derivable from this corpus
carries information. The corpus holds daily closes, daily dollar volumes
and daily lows, plus SEC sector labels. **There are no highs and no
fundamentals**, which rules out true range, gaps, earnings and valuation,
and bounds this list to what price, volume and lows can express.

Each scorer matches `backtest.run`'s `scorer` seam:

    scorer(symbol, series, days, index, lookback, volumes, lows) -> float | None

`None` means "cannot score this name here", and the name is skipped the
same way a failed liquidity filter skips it. `index` is the decision day;
only `days[:index + 1]` may be read -- reading `index + 1` or beyond is
lookahead, which is the one bug in here that would manufacture an edge
out of nothing.

Sign convention: a scorer returns a number where **higher means more of
the thing it measures**. `backtest.run` sorts ascending and takes the
head, so by default a cell buys the *lowest* scores; `--reverse` buys the
highest. Both tails are screened, because for most of these there is no
prior reason to prefer one.
"""

import statistics
from typing import Callable

# Below this many usable observations a higher moment is noise rather
# than a measurement, so the name is skipped instead of scored badly.
MIN_OBS = 8


def _closes(series: dict, days: list, index: int, lookback: int) -> list[float]:
    """Closes over the lookback window, ending on the decision day.

    `index + 1` is the exclusive bound, so the decision day itself is
    included and nothing after it is visible.
    """
    out = []
    for day in days[max(0, index - lookback):index + 1]:
        v = series.get(day)
        if v is not None and v > 0:
            out.append(v)
    return out


def _returns(series: dict, days: list, index: int, lookback: int) -> list[float]:
    px = _closes(series, days, index, lookback)
    return [px[i] / px[i - 1] - 1.0 for i in range(1, len(px))]


def ret(symbol, series, days, index, lookback, volumes, lows):
    """The baseline: the lookback return. A control, not a candidate.

    Included so the screen contains one cell whose answer is already
    known. If this comes back significant, the screen is broken.
    """
    px = _closes(series, days, index, lookback)
    if len(px) < 2:
        return None
    return px[-1] / px[0] - 1.0


def vol(symbol, series, days, index, lookback, volumes, lows):
    """Realised volatility of daily returns. Risk, not direction."""
    r = _returns(series, days, index, lookback)
    if len(r) < MIN_OBS:
        return None
    return statistics.pstdev(r)


def volchange(symbol, series, days, index, lookback, volumes, lows):
    """Recent volatility against the longer window. A regime shift."""
    long_r = _returns(series, days, index, lookback)
    short_r = _returns(series, days, index, max(2, lookback // 3))
    if len(long_r) < MIN_OBS or len(short_r) < 3:
        return None
    denom = statistics.pstdev(long_r)
    if denom <= 0:
        return None
    return statistics.pstdev(short_r) / denom


def dollarvol(symbol, series, days, index, lookback, volumes, lows):
    """Recent dollar volume against the longer window. Attention."""
    if volumes is None:
        return None
    traded = volumes.get(symbol) or {}
    window = days[max(0, index - lookback):index + 1]
    vals = [traded[d] for d in window if d in traded and traded[d] > 0]
    if len(vals) < MIN_OBS:
        return None
    recent = vals[-max(2, lookback // 3):]
    denom = statistics.fmean(vals)
    if denom <= 0:
        return None
    return statistics.fmean(recent) / denom


def fromhigh(symbol, series, days, index, lookback, volumes, lows):
    """Distance below the window's highest close. Drawdown state.

    Negative or zero by construction: 0.0 means sitting at the high.
    """
    px = _closes(series, days, index, lookback)
    if len(px) < MIN_OBS:
        return None
    top = max(px)
    if top <= 0:
        return None
    return px[-1] / top - 1.0


def fromlow(symbol, series, days, index, lookback, volumes, lows):
    """Distance above the window's lowest LOW. "Near support".

    This is the signal book's entry idea -- `runner/nearsupport.py` ranks
    on proximity to a support level -- and it has never been tested on the
    quant side. Uses intraday lows rather than closes, which is the only
    place in this file where the lows carry information a close cannot.
    """
    if lows is None:
        return None
    low_series = lows.get(symbol) or {}
    window = days[max(0, index - lookback):index + 1]
    vals = [low_series[d] for d in window if d in low_series and low_series[d] > 0]
    px = _closes(series, days, index, lookback)
    if len(vals) < MIN_OBS or not px:
        return None
    floor = min(vals)
    if floor <= 0:
        return None
    return px[-1] / floor - 1.0


def skew(symbol, series, days, index, lookback, volumes, lows):
    """Skewness of daily returns. Lottery shape.

    Sample skewness by the moment definition. Needs a positive spread,
    so a name that did not move is skipped rather than scored zero.
    """
    r = _returns(series, days, index, lookback)
    if len(r) < MIN_OBS:
        return None
    m = statistics.fmean(r)
    sd = statistics.pstdev(r)
    if sd <= 0:
        return None
    return statistics.fmean([((x - m) / sd) ** 3 for x in r])


def streak(symbol, series, days, index, lookback, volumes, lows):
    """Consecutive up (positive) or down (negative) days, to the decision.

    The path rather than the endpoints: two names with the same lookback
    return can have arrived in completely different ways.
    """
    r = _returns(series, days, index, lookback)
    if len(r) < MIN_OBS:
        return None
    sign = 1 if r[-1] > 0 else -1 if r[-1] < 0 else 0
    if sign == 0:
        return 0.0
    n = 0
    for x in reversed(r):
        if (x > 0 and sign > 0) or (x < 0 and sign < 0):
            n += 1
        else:
            break
    return float(n * sign)


def illiquidity(symbol, series, days, index, lookback, volumes, lows):
    """Amihud: mean |daily return| per dollar traded. Price impact.

    Scaled up because the raw ratio is ~1e-9 and the ranking only cares
    about order, not units.
    """
    if volumes is None:
        return None
    traded = volumes.get(symbol) or {}
    px = _closes(series, days, index, lookback)
    if len(px) < MIN_OBS:
        return None
    window = days[max(0, index - lookback):index + 1]
    ratios = []
    prev = None
    for day in window:
        close = series.get(day)
        dv = traded.get(day)
        if close is None or close <= 0:
            continue
        if prev is not None and dv and dv > 0:
            ratios.append(abs(close / prev - 1.0) / dv)
        prev = close
    if len(ratios) < MIN_OBS:
        return None
    return statistics.fmean(ratios) * 1e9


def acceleration(symbol, series, days, index, lookback, volumes, lows):
    """Short-horizon return minus long-horizon return. A second derivative."""
    long_px = _closes(series, days, index, lookback)
    short_px = _closes(series, days, index, max(2, lookback // 3))
    if len(long_px) < MIN_OBS or len(short_px) < 2:
        return None
    return (short_px[-1] / short_px[0] - 1.0) - (long_px[-1] / long_px[0] - 1.0)


def maxday(symbol, series, days, index, lookback, volumes, lows):
    """The largest single-day move in the window. Jackpot exposure."""
    r = _returns(series, days, index, lookback)
    if len(r) < MIN_OBS:
        return None
    return max(abs(x) for x in r)


def closetolow(symbol, series, days, index, lookback, volumes, lows):
    """Mean gap between the close and that day's low. Intraday pressure.

    A name that closes repeatedly near its low is being sold into the
    bell; one that closes well above it is being bought. Only computable
    because the corpus carries lows.
    """
    if lows is None:
        return None
    low_series = lows.get(symbol) or {}
    window = days[max(0, index - lookback):index + 1]
    gaps = []
    for day in window:
        close = series.get(day)
        low = low_series.get(day)
        if close and low and low > 0:
            gaps.append(close / low - 1.0)
    if len(gaps) < MIN_OBS:
        return None
    return statistics.fmean(gaps)


# Keyed in screen order. `ret` stays first because it is the control.
FEATURES: dict[str, Callable[..., float | None]] = {
    "ret": ret,
    "vol": vol,
    "volchange": volchange,
    "dollarvol": dollarvol,
    "fromhigh": fromhigh,
    "fromlow": fromlow,
    "skew": skew,
    "streak": streak,
    "illiquidity": illiquidity,
    "acceleration": acceleration,
    "maxday": maxday,
    "closetolow": closetolow,
}
