"""Daily adjusted bars, from the chart feed the signals Worker already uses.

Stdlib only, like everything else here. No pandas, no yfinance -- the box
has no venv and is not getting one.

## Why a whole-window refetch, and never an append

An adjusted price series is **retroactively restated every time the
company pays a dividend**. That is not a quirk to work around; it is what
"adjusted" means. Measured on 2026-11-16 against the monorepo's
backtesting corpus (built 2026-07-13 with `yfinance auto_adjust=True`)
versus the same dates fetched today:

    symbol   corpus close / today's adjusted close
    AAPL     1.00162
    KO       1.00597
    PFE      1.03235

The ratio is *constant across the entire two-year overlap* and tracks
dividend yield. So the July corpus and a bar fetched today are not two
pieces of one series -- they are two different scalings of it.

Appending would therefore splice a **0.2% to 3.2% phantom step** into the
history at the seam, sized by how much the name yields. For a strategy
that measures deviations of a couple of percent, that is not noise, it is
a manufactured signal, and it would be strongest in exactly the
dividend-paying names a mean-reversion book tends to hold.

Hence: every refresh fetches the complete window in one request and
**overwrites** the cache. The series is then internally consistent by
construction, there is no seam to reason about, no dedup, and no
idempotency to get wrong. One request per symbol per day is affordable at
our universe size, and a rolling two years is ample for the horizons the
quant design targets.

The corpus keeps its value for *research* -- 36 years against our 2 --
where pandas and yfinance are already in use and the restatement is
handled by refetching there too.

## Adjustment basis

Matched deliberately to the corpus so backtest and live agree: the
chart feed returns raw OHLCV plus a separate `adjclose`, and this applies
`adjclose / close` to open, high, low and close. That is what
`auto_adjust=True` does, which is what `backtesting/free_price_dataset.py`
calls. **Volume is left raw** -- stated because it is the one place the
two could silently diverge, and no strategy here reads volume yet.

The final bar of the current session comes back with null fields until
the session closes. Those rows are dropped, not carried as zeros.
"""

import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from runner import http

CHART_BASE = "https://query1.finance.yahoo.com/v8/finance/chart"

# Two years is enough for the mean-reversion horizons the quant design
# targets and keeps one request per symbol small. Raising it costs
# nothing per request; the cache file grows linearly.
DEFAULT_RANGE = "2y"

_FIELDS = ("date", "open", "high", "low", "close", "volume")


@dataclass(frozen=True)
class Bar:
    date: str  # ISO date, UTC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def parse_chart(body: Any) -> list[Bar]:
    """Adjusted bars from a chart response, oldest first.

    Tolerant by design, in the style of signals.py: a malformed or
    incomplete row is skipped rather than failing the symbol, because one
    null bar must not cost a whole history.
    """
    try:
        result = body["chart"]["result"][0]
        stamps = result["timestamp"]
        quote = result["indicators"]["quote"][0]
        adjclose = result["indicators"]["adjclose"][0]["adjclose"]
    except (KeyError, IndexError, TypeError):
        return []

    bars: list[Bar] = []
    for index, stamp in enumerate(stamps):
        try:
            raw_close = _decimal(quote["close"][index])
            adjusted = _decimal(adjclose[index])
            opened = _decimal(quote["open"][index])
            high = _decimal(quote["high"][index])
            low = _decimal(quote["low"][index])
            volume = quote["volume"][index]
        except (KeyError, IndexError, TypeError):
            continue
        if None in (raw_close, adjusted, opened, high, low) or raw_close <= 0:
            # The in-progress bar of the current session, or a gap.
            continue
        factor = adjusted / raw_close
        bars.append(
            Bar(
                date=datetime.fromtimestamp(stamp, timezone.utc).date().isoformat(),
                open=opened * factor,
                high=high * factor,
                low=low * factor,
                close=adjusted,
                volume=int(volume or 0),
            )
        )
    return bars


def fetch_bars(
    symbol: str,
    range_: str = DEFAULT_RANGE,
    *,
    getter: Callable[..., Any] = http.get_json,
) -> list[Bar]:
    """The complete window for `symbol`, in one request."""
    url = f"{CHART_BASE}/{symbol}?range={range_}&interval=1d"
    return parse_chart(getter(url))


def cache_path(cache_dir: Path, symbol: str) -> Path:
    """One CSV per symbol. `/` cannot appear in a path component."""
    return Path(cache_dir) / f"{symbol.replace('/', '_')}.csv"


def write_cache(path: Path, bars: list[Bar]) -> None:
    """Overwrite the snapshot. Never append -- see the module docstring.

    Written to a temporary file and moved into place so a crash mid-write
    cannot leave a half a history behind, which would read as a real
    series and be acted on.
    """
    if not bars:
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".csv.tmp")
    with temporary.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(_FIELDS)
        for bar in bars:
            writer.writerow(
                [bar.date, bar.open, bar.high, bar.low, bar.close, bar.volume]
            )
    temporary.replace(path)


def read_cache(path: Path) -> list[Bar]:
    """The cached snapshot, or [] if absent or unreadable.

    Same column order as the monorepo's corpus
    (`date,open,high,low,close,volume`), so a corpus file can be read by
    this function unchanged -- which is what makes the backtest and the
    live runner comparable at all.
    """
    path = Path(path)
    if not path.exists():
        return []
    bars: list[Bar] = []
    try:
        with path.open(newline="") as handle:
            for row in csv.DictReader(handle):
                close = _decimal(row.get("close"))
                opened = _decimal(row.get("open"))
                high = _decimal(row.get("high"))
                low = _decimal(row.get("low"))
                if None in (close, opened, high, low):
                    continue
                try:
                    volume = int(Decimal(row.get("volume") or 0))
                except InvalidOperation:
                    volume = 0
                bars.append(
                    Bar(
                        date=row.get("date", ""),
                        open=opened,
                        high=high,
                        low=low,
                        close=close,
                        volume=volume,
                    )
                )
    except OSError:
        return []
    return bars


def load_bars(
    symbol: str,
    cache_dir: Path,
    range_: str = DEFAULT_RANGE,
    *,
    getter: Callable[..., Any] = http.get_json,
) -> tuple[list[Bar], str]:
    """(bars, source) -- fetched fresh, or the last snapshot if that fails.

    Degrading to yesterday's window is the right failure for a daily
    strategy: a day-old two-year history is almost the same history,
    whereas returning nothing would look like a symbol with no data and
    could silently drop it from the universe. The source is returned so
    the caller can log which one it used, as `_resolve_price` already does
    for prices.
    """
    path = cache_path(cache_dir, symbol)
    try:
        fresh = fetch_bars(symbol, range_, getter=getter)
    except Exception:
        fresh = []
    if fresh:
        write_cache(path, fresh)
        return fresh, "chart"
    cached = read_cache(path)
    if cached:
        return cached, "cache"
    return [], "unavailable"


def closes(bars: list[Bar]) -> list[Decimal]:
    """Just the adjusted closes, oldest first."""
    return [bar.close for bar in bars]
