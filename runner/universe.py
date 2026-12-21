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

**Tickers go stale, and a stale one is invisible rather than loud.** A
renamed ticker fetches no bars, so the ranking silently drops the name,
and resolves to no US contract, so nothing could be ordered against it
anyway. Nothing fails; the universe just quietly gets smaller. The
supervisor's `conids` check is the only thing that surfaces it, and it
had been reporting these three for eleven days before anyone read it.
Measured 2026-12-21 against Yahoo chart, Finnhub quote, and the live
gateway's `secdef/search`:

    BK   -> BNY    0 bars, no US contract; BNY Mellon's current ticker
    MMC  -> MRSH   404, quote None; Marsh McLennan's current ticker
    EQR  -> dropped 1 bar, and no US listing under any name form tried

`EQR` has no successor in the search index, so it is removed rather than
renamed. If it reappears it can go back in; a name the gateway cannot
resolve is a name the strategy could never have traded.
"""

UNIVERSE: tuple[str, ...] = (
    # --- technology, software, semis -------------------------------------
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "ORCL", "CRM", "ADBE",
    "AMD", "INTC", "QCOM", "TXN", "MU", "AMAT", "LRCX", "KLAC", "ADI", "NXPI",
    "MRVL", "ON", "MCHP", "SWKS", "TER", "CDNS", "SNPS", "ANSS", "INTU", "NOW",
    "PANW", "CRWD", "ZS", "OKTA", "DDOG", "SNOW", "MDB", "NET", "FTNT", "ANET",
    "CSCO", "IBM", "ACN", "CTSH", "DELL", "HPQ", "HPE", "WDC", "STX", "NTAP",
    "SMCI", "PLTR", "SHOP", "PYPL", "ADSK", "EA", "TTWO", "RBLX", "APP", "SPOT",
    "UBER", "LYFT", "DASH", "ABNB", "BKNG", "EXPE", "ZM", "DOCU", "TEAM", "WDAY",
    "VEEV", "HUBS", "TWLO", "PINS", "SNAP", "MTCH", "ETSY", "EBAY",
    # --- financials -------------------------------------------------------
    "BRK-B", "JPM", "BAC", "WFC", "C", "GS", "MS", "SCHW", "BLK", "BX",
    "KKR", "APO", "ARES", "AXP", "V", "MA", "COF", "DFS", "SYF", "USB",
    "PNC", "TFC", "MTB", "FITB", "HBAN", "RF", "KEY", "CFG", "ZION", "CMA",
    "ALLY", "AIG", "MET", "PRU", "AFL", "ALL", "PGR", "TRV", "CB", "HIG",
    "CINF", "L", "WRB", "AON", "MRSH", "AJG", "BRO", "ICE", "CME", "NDAQ",
    "CBOE", "SPGI", "MCO", "MSCI", "FDS", "TROW", "BEN", "IVZ", "AMP", "RJF",
    "STT", "BNY", "NTRS",
    # --- healthcare -------------------------------------------------------
    "JNJ", "PFE", "MRK", "ABBV", "LLY", "BMY", "AMGN", "GILD", "BIIB", "REGN",
    "VRTX", "MRNA", "ZTS", "TMO", "DHR", "ABT", "SYK", "BSX", "MDT", "EW",
    "ISRG", "ZBH", "BAX", "BDX", "RMD", "DXCM", "ALGN", "IDXX", "A", "WAT",
    "MTD", "CRL", "IQV", "CVS", "CI", "ELV", "UNH", "HUM", "CNC", "MOH",
    "HCA", "UHS", "DVA", "LH", "DGX", "MCK", "COR", "CAH",
    # --- consumer staples -------------------------------------------------
    "PG", "KO", "PEP", "CL", "KMB", "CHD", "CLX", "EL", "KHC", "GIS",
    "K", "HSY", "SJM", "CAG", "CPB", "MKC", "HRL", "TSN", "ADM", "BG",
    "MO", "PM", "STZ", "TAP", "KDP", "MNST", "CELH", "WMT", "COST", "TGT",
    "KR", "DG", "DLTR", "BJ", "ROST", "TJX", "BURL",
    # --- consumer discretionary, apparel, restaurants ---------------------
    "ANF", "AEO", "URBN", "LULU", "NKE", "DECK", "CROX", "SKX", "VFC", "RL",
    "PVH", "UAA", "HD", "LOW", "MCD", "SBUX", "CMG", "YUM", "DPZ", "DRI",
    "TXRH", "WEN", "SHAK", "WING", "CAVA", "DKNG", "MGM", "LVS", "WYNN", "CZR",
    "RCL", "CCL", "NCLH", "MAR", "HLT", "F", "GM", "TSLA", "RIVN", "LCID",
    "STLA", "LEA", "BWA", "APTV",
    # --- energy -----------------------------------------------------------
    "XOM", "CVX", "COP", "EOG", "SLB", "HAL", "BKR", "OXY", "DVN", "FANG",
    "APA", "PSX", "VLO", "MPC", "DINO", "OKE", "WMB", "KMI", "TRGP", "LNG",
    "EQT", "AR", "CTRA",
    # --- industrials, transport -------------------------------------------
    "CAT", "DE", "BA", "GE", "HON", "MMM", "UPS", "FDX", "LMT", "RTX",
    "NOC", "GD", "LHX", "TDG", "HEI", "TXT", "EMR", "ETN", "PH", "ROK",
    "DOV", "ITW", "PNR", "XYL", "IR", "CMI", "PCAR", "WAB", "CSX", "UNP",
    "NSC", "ODFL", "JBHT", "CHRW", "XPO", "SAIA", "LUV", "DAL", "UAL", "AAL",
    "ALK", "URI", "FAST", "GWW", "MAS", "BLDR", "PWR", "J", "ACM",
    # --- materials --------------------------------------------------------
    "LIN", "APD", "SHW", "PPG", "ECL", "DOW", "LYB", "DD", "CE", "EMN",
    "ALB", "FMC", "MOS", "CF", "NTR", "NUE", "STLD", "CLF", "X", "RS",
    "CMC", "NEM", "FCX", "AA", "SCCO", "GOLD", "AEM", "WPM", "VMC", "MLM",
    # --- utilities --------------------------------------------------------
    "NEE", "DUK", "SO", "D", "AEP", "EXC", "XEL", "ED", "EIX", "WEC",
    "ES", "DTE", "PPL", "CMS", "AEE", "CNP", "NI", "LNT", "EVRG", "PNW",
    "AES", "SRE", "PCG", "FE", "ETR",
    # --- REITs ------------------------------------------------------------
    "AMT", "CCI", "SBAC", "EQIX", "DLR", "PLD", "SPG", "O", "WELL", "VTR",
    "AVB", "MAA", "ESS", "UDR", "CPT", "INVH", "AMH", "PSA", "EXR",
    "CUBE", "IRM", "VICI", "GLPI",
    # --- telecom, media ---------------------------------------------------
    "T", "VZ", "TMUS", "CMCSA", "CHTR", "DIS", "NFLX", "WBD", "PARA", "FOXA",
    "LYV", "OMC", "IPG", "NYT",
)
