"""The names the strategy considers each day.

**Why this is a static list in the client rather than a screen.** Two
measured reasons, both from 2026-11-16:

  - `/screen/opportunities` cannot return more than ~20 names. The
    service applies `limit` by slicing the universe *before* fetching
    (`tickers.slice(0, limit ?? 25)`), so the request's limit caps how
    many names are ever examined, not how many come back.
  - It selects on the wrong axis for this strategy. The screen ranks by
    fundamentals and only *then* labels entry, so a name sitting on its
    support is invisible unless it also ranks top-20 on growth and
    valuation. Measured: across a broad sample the screen's own labels
    were 60 `short_term_trade_only` to 0 `buy_now`.

So for a dip-to-support strategy the screener contributes nothing it
cannot get from `/entry` directly, and costs the universe. A static list
is the honest v1.

**This is also meant to be replaced**, by a server-side near-support
screen once `buy_zone_probe.py` has established the real hit rate. Until
then the list is deliberately plain: no ranking, no weighting, no
cleverness. The position cap and the settled-cash guard decide what gets
taken, in iteration order.

Breadth, not conviction, is the point: a near-support rule fires on
roughly 1% of names per day, so 20 names finds nothing and ~100 finds
one or two. These are liquid US large caps spanning sectors, chosen so
that something is always somewhere in its range rather than all of them
being near highs together.

`BRK-B` is spelled with the hyphen the data providers use;
`broker.ibkr_symbol` translates it to `BRK B` for the gateway.
"""

UNIVERSE: tuple[str, ...] = (
    # mega-cap tech
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "ORCL", "CRM", "ADBE",
    # financials
    "JPM", "BAC", "WFC", "GS", "MS", "C", "SCHW", "AXP", "USB", "PNC",
    "BRK-B", "V", "MA",
    # healthcare / pharma
    "JNJ", "PFE", "MRK", "ABBV", "LLY", "BMY", "GILD", "AMGN", "CVS", "UNH",
    # consumer staples
    "KO", "PEP", "PG", "CL", "KMB", "GIS", "HSY", "MO", "KHC",
    # consumer discretionary / retail
    "WMT", "TGT", "COST", "HD", "LOW", "NKE", "SBUX", "MCD", "DG", "DLTR",
    # energy
    "XOM", "CVX", "COP", "SLB", "HAL", "OXY", "DVN", "EOG", "PSX", "VLO",
    # industrials
    "CAT", "DE", "BA", "GE", "HON", "MMM", "UPS", "FDX", "LMT", "RTX",
    # materials
    "LIN", "APD", "SHW", "NEM", "FCX", "DOW", "LYB", "MOS", "CF", "PPG",
    # telecom / media / utilities
    "T", "VZ", "TMUS", "DIS", "CMCSA", "NEE", "DUK", "SO", "D", "AEP",
    # beaten-down / high-beta, where a near-support rule is likeliest to fire
    "INTC", "PYPL", "SNAP", "ROKU", "CHWY", "F", "GM", "MRNA", "ZM",
)
