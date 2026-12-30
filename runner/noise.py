"""Three simulated books that ask whether crowd noise is worth trading.

    noise-stock   buys stocks whose Reddit mentions at least doubled in a
                  day, sells when mentions halve from their peak
    noise-crypto  buys the coins trending on CoinGecko, sells one when it
                  leaves the list
    spy-hold      buys SPY once and never sells: the bar for noise-stock
                  (btc-hold, in runner/crypto.py, is the bar for the coins)

An experiment, and deliberately a naive one: nothing here looks at price,
earnings or trend before buying.

No order is sent anywhere. This module has no broker and no exchange
login; it reads public prices and writes a fill in its own SQLite file,
charged what the trade would have cost. It stays off the IBKR paper
account on purpose: two books already reconcile against that, and a
mistake here must not be able to halt them.

Every source must answer completely before anything trades. A stock
absent from a half-read mention list looks exactly like one the crowd has
forgotten, and would be sold for it.
"""

import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Callable, Iterable

from runner import calendar, finnhub, http, killswitch, store

ROOT = Path.home() / "robofolio" / "noise"
CAPITAL = Decimal("10000")
STAKE = Decimal("1000")
SLIPPAGE_RATE = Decimal("0.001")

MENTIONS_URL = "https://apewisdom.io/api/v1.0/filter/all-stocks/page/{}"
TRENDING_URL = "https://api.coingecko.com/api/v3/search/trending"
KRAKEN_URL = "https://api.kraken.com/0/public/"

# Below this a doubling is two people, not a crowd.
MIN_MENTIONS = 10
# Real tickers that are nearly always something else in a Reddit comment:
# "0 DTE options", "AGI by 2030", "CD rates", "8am ET".
JARGON = frozenset("AGI AI ALL ARE CD DD DTE EOD ET IT ON OP OR SO".split())
_TICKER = re.compile(r"[A-Z]{1,5}([.-][A-Z])?")
# Kraken's own names for coins the rest of the world spells differently.
_KRAKEN_NAMES = {"XBT": "BTC", "XDG": "DOGE"}
# Two coins can share a ticker. The same coin is within a few percent
# across venues; a namesake is not.
_SAME_COIN = Decimal("0.10")
# Finnhub's free tier allows 60 calls a minute, shared with the other arms.
_QUOTE_WAIT_SECONDS = 1.0


@dataclass(frozen=True)
class Quote:
    bid: Decimal
    ask: Decimal


@dataclass(frozen=True)
class Holding:
    symbol: str
    quantity: Decimal
    cost: Decimal  # everything paid, fee included
    peak: int  # most mentions seen while held; 0 where it means nothing
    last_bid: Decimal


@dataclass(frozen=True)
class Plan:
    sell: tuple[str, ...]
    buy: tuple[str, ...]
    peaks: dict[str, int]


Prices = Callable[[str], Quote | None]
Market = Callable[[dict[str, Holding]], tuple[Plan, Prices]]


@dataclass(frozen=True)
class Book:
    """`book` and `allocation_usd` are named for `arm_summary.summary`."""

    book: str
    fee_flat: Decimal
    fee_rate: Decimal
    drawdown_limit: Decimal | None
    stake: Decimal = STAKE
    weekends: bool = False
    allocation_usd: Decimal = CAPITAL

    def db_path(self, root: Path) -> Path:
        return root / f"{self.book}.db"


# A dollar an order is what IBKR has charged the other stock arms; 0.8% is
# Kraken's entry tier, the same rate the BTC books pay.
STOCK = Book("noise-stock", Decimal("1"), Decimal(0), Decimal("0.60"))
COINS = Book("noise-crypto", Decimal(0), Decimal("0.008"), Decimal("0.60"), weekends=True)
SPY = Book("spy-hold", Decimal("1"), Decimal(0), None, stake=CAPITAL)
BOOKS = (STOCK, COINS, SPY)


# --- what the crowd is saying ------------------------------------------


def fetch_mentions(getter=http.get_json) -> list[tuple[str, int, int]]:
    """(ticker, mentions in 24h, mentions in the 24h before), every page."""
    first = getter(MENTIONS_URL.format(1))
    bodies = [first] + [getter(MENTIONS_URL.format(n)) for n in range(2, first["pages"] + 1)]
    rows = [r for body in bodies for r in body["results"]]
    # The list can shift by a row or two between pages; a missing page is
    # a hundred.
    if not rows or len(rows) < first["count"] * 0.95:
        raise RuntimeError(f"mention list incomplete: {len(rows)} of {first['count']}")
    return [(r["ticker"], int(r["mentions"]), int(r["mentions_24h_ago"] or 0)) for r in rows]


def plan_stocks(rows: Iterable[tuple[str, int, int]], held: dict[str, Holding]) -> Plan:
    """Buy the biggest jumps first; sell what has gone quiet."""
    rows = list(rows)
    now = {ticker: mentions for ticker, mentions, _ in rows}
    peaks = {s: max(h.peak, now.get(s, 0)) for s, h in held.items()}
    sell = tuple(s for s in held if now.get(s, 0) * 2 < peaks[s])
    jumps = sorted(
        ((mentions - before, ticker) for ticker, mentions, before in rows
         if mentions >= MIN_MENTIONS and mentions >= 2 * before
         and ticker not in held and ticker not in JARGON and _TICKER.fullmatch(ticker)),
        key=lambda jump: (-jump[0], jump[1]),
    )
    buy = tuple(ticker for _, ticker in jumps)
    return Plan(sell, buy, {**{t: now[t] for t in buy}, **peaks})


def plan_coins(trending: Iterable[str], held: dict[str, Holding]) -> Plan:
    trending = tuple(dict.fromkeys(trending))
    return Plan(
        tuple(s for s in held if s not in trending),
        tuple(s for s in trending if s not in held),
        {},
    )


# --- the three markets --------------------------------------------------


def stock_market(quote: Callable[[str], Decimal | None], getter=http.get_json) -> Market:
    def market(held):
        return plan_stocks(fetch_mentions(getter), held), _last_price(quote)
    return market


def spy_market(quote: Callable[[str], Decimal | None]) -> Market:
    def market(held):
        return Plan((), () if held else ("SPY",), {}), _last_price(quote)
    return market


def _last_price(quote: Callable[[str], Decimal | None]) -> Prices:
    def prices(symbol):
        try:
            price = quote(symbol)
        except Exception as exc:
            # One bad quote is one stock not traded today, not a failed run.
            print(f"quote for {symbol} failed: {type(exc).__name__}")
            price = None
        return None if price is None else Quote(price, price)
    return prices


def coin_market(getter=http.get_json) -> Market:
    def market(held):
        quotes = _kraken_quotes(getter)
        trending = []
        coins = getter(TRENDING_URL)["coins"]
        if not coins:
            raise RuntimeError("trending list is empty")
        for coin in coins:
            symbol = coin["item"]["symbol"].upper()
            if symbol not in quotes:
                continue
            elsewhere = Decimal(str(coin["item"]["data"]["price"]))
            if abs(quotes[symbol].bid - elsewhere) <= _SAME_COIN * elsewhere:
                trending.append(symbol)
        return plan_coins(trending, held), quotes.get
    return market


def _kraken_quotes(getter) -> dict[str, Quote]:
    """Bid and ask for every coin Kraken trades against the dollar."""
    pairs, ticks = (_kraken(getter, name) for name in ("AssetPairs", "Ticker"))
    quotes = {}
    for key, pair in pairs.items():
        base, _, against = pair.get("wsname", "").partition("/")
        if against != "USD" or pair.get("status") != "online" or key not in ticks:
            continue
        bid, ask = (Decimal(ticks[key][side][0]) for side in ("b", "a"))
        if bid > 0 and ask > 0:
            quotes[_KRAKEN_NAMES.get(base, base)] = Quote(bid, ask)
    return quotes


def _kraken(getter, name: str) -> dict:
    body = getter(KRAKEN_URL + name)
    if body.get("error"):
        raise RuntimeError(f"Kraken {name}: {body['error']}")
    return body["result"]


# --- one book -----------------------------------------------------------


def _init(conn, book: Book) -> None:
    store.init_schema(conn)
    # Its own table: `positions` holds whole shares, and a stop level that
    # means nothing here.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS holdings (
            symbol TEXT PRIMARY KEY, quantity TEXT NOT NULL, cost TEXT NOT NULL,
            peak INTEGER NOT NULL, last_bid TEXT NOT NULL
        )
        """
    )
    conn.execute("INSERT OR IGNORE INTO state VALUES ('cash', ?)", (str(book.allocation_usd),))
    conn.commit()


def _load(conn) -> tuple[Decimal, dict[str, Holding]]:
    rows = conn.execute("SELECT symbol, quantity, cost, peak, last_bid FROM holdings ORDER BY symbol")
    held = {s: Holding(s, Decimal(q), Decimal(c), p, Decimal(b)) for s, q, c, p, b in rows}
    return Decimal(store.get_state(conn, "cash")), held


def _record(conn, today, book, side, holding: Holding, cash, quoted, price, fee, pnl=None) -> None:
    """Holding, cash and fill together: `log_fill` commits all three."""
    try:
        if side == "BUY":
            conn.execute(
                "INSERT INTO holdings VALUES (?, ?, ?, ?, ?)",
                (holding.symbol, str(holding.quantity), str(holding.cost),
                 holding.peak, str(holding.last_bid)),
            )
        else:
            conn.execute("DELETE FROM holdings WHERE symbol = ?", (holding.symbol,))
        conn.execute("UPDATE state SET value = ? WHERE key = 'cash'", (str(cash),))
        entry = holding.cost / holding.quantity if side == "SELL" else None
        store.log_fill(
            conn, today, holding.symbol, side, f"{today}-{book.book}-{holding.symbol}-{side}",
            quoted, None, price, "simulated", str(holding.quantity), fee, entry, pnl,
        )
    except Exception:
        conn.rollback()
        raise
    print(f"{today} {book.book}: {side} {holding.quantity} {holding.symbol} @ {price}, fee {fee}"
          + ("" if pnl is None else f", pnl {pnl:.2f}"))


def run_book(conn, book: Book, market: Market, today: str) -> int:
    """Sell, buy, then record the mark. Returns the trades made."""
    cash, held = _load(conn)
    plan, prices = market(held)

    # Mark first: a holding with no quote today keeps its last one, so one
    # halted stock cannot stop the whole book from being valued.
    quotes = {}
    for symbol in held:
        quotes[symbol] = prices(symbol)
        if quotes[symbol] is None:
            print(f"{today} {book.book}: no price for {symbol}, keeping it at its last one")
        else:
            conn.execute("UPDATE holdings SET last_bid = ?, peak = ? WHERE symbol = ?",
                         (str(quotes[symbol].bid), plan.peaks.get(symbol, 0), symbol))
    conn.commit()
    cash, held = _load(conn)
    equity = _equity(cash, held)
    mark = killswitch.update_high_water_mark(conn, equity)
    if (book.drawdown_limit is not None and not killswitch.is_halted(conn)
            and killswitch.should_halt(equity, mark, book.drawdown_limit)):
        killswitch.trip(conn, f"equity {equity} against a {mark} peak, limit {book.drawdown_limit}")
    halted = killswitch.is_halted(conn)

    trades = 0
    for symbol in held if halted else plan.sell:
        quote, holding = quotes[symbol], held[symbol]
        if quote is None:
            continue
        price = quote.bid * (1 - SLIPPAGE_RATE)
        gross = price * holding.quantity
        fee = book.fee_flat + gross * book.fee_rate
        cash += gross - fee
        _record(conn, today, book, "SELL", holding, cash, quote.bid, price, fee,
                gross - fee - holding.cost)
        trades += 1
    for symbol in () if halted else plan.buy:
        spend = min(book.stake, cash)
        if spend < book.stake / 2:
            break
        quote = prices(symbol)
        if quote is None:
            print(f"{today} {book.book}: no price for {symbol}, not bought")
            continue
        price = quote.ask * (1 + SLIPPAGE_RATE)
        quantity = ((spend - book.fee_flat) / (price * (1 + book.fee_rate))).quantize(
            Decimal("0.00000001"), rounding=ROUND_DOWN)
        fee = book.fee_flat + price * quantity * book.fee_rate
        cost = price * quantity + fee
        cash -= cost
        _record(conn, today, book, "BUY",
                Holding(symbol, quantity, cost, plan.peaks.get(symbol, 0), quote.bid),
                cash, quote.ask, price, fee)
        trades += 1

    cash, held = _load(conn)
    equity = _equity(cash, held)
    mark = killswitch.update_high_water_mark(conn, equity)
    store.log_run_mark(conn, today, equity, mark, cash, len(held))
    print(f"{today} {book.book}: equity {equity:.2f}, cash {cash:.2f}, holding {', '.join(held) or 'nothing'}")
    return trades


def _equity(cash: Decimal, held: dict[str, Holding]) -> Decimal:
    return cash + sum(h.quantity * h.last_bid for h in held.values())


def run(markets: dict[str, Market], root: Path = ROOT, day: date | None = None) -> int:
    """Every book, each on its own: one failing must not stop the others."""
    day = day or calendar.now_et().date()
    today = day.isoformat()
    root.mkdir(parents=True, exist_ok=True)
    failed = 0
    for book in BOOKS:
        conn = store.connect(str(book.db_path(root)))
        try:
            _init(conn, book)
            if not book.weekends and not calendar.is_trading_day(day):
                store.log_run_outcome(conn, today, "skipped", 0, "not a US trading day")
                continue
            trades = run_book(conn, book, markets[book.book], today)
            status = "halted" if killswitch.is_halted(conn) else "ok"
            store.log_run_outcome(conn, today, status, trades, f"{trades} trade(s)")
        except Exception as exc:
            failed += 1
            detail = f"{type(exc).__name__}: {exc}"
            print(f"{today} {book.book}: FAILED {detail}")
            conn.rollback()
            store.log_run_outcome(conn, today, "degraded", 0, detail)
        finally:
            conn.close()
    return 1 if failed else 0


def main() -> int:
    key = os.environ.get("ROBOFOLIO_FINNHUB_KEY", "")

    def quote(symbol):
        time.sleep(_QUOTE_WAIT_SECONDS)
        return finnhub.quote(symbol, key)

    return run({
        STOCK.book: stock_market(quote), COINS.book: coin_market(), SPY.book: spy_market(quote),
    })


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
