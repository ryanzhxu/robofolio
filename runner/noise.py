"""A simulated book that buys the coins the crowd is searching for.

    noise-crypto  buys the coins trending on CoinGecko that Kraken trades,
                  sells one when it leaves the list; btc-hold, in
                  runner/crypto.py, is its bar

The stock half of the experiment is runner/runnoise.py, on IBKR. This one
sends no order anywhere: it reads Kraken's public bid and ask and writes a
fill in its own SQLite file, charged what the trade would have cost.

Every source must answer completely before anything trades. A coin absent
from a half-read list looks exactly like one the crowd has forgotten, and
would be sold for it.
"""

import os
import sys
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Iterable

from runner import calendar, http, killswitch, store

ROOT = Path.home() / "robofolio" / "noise"
CAPITAL = Decimal("10000")
STAKE = Decimal("1000")
FEE_RATE = Decimal("0.008")  # Kraken's entry tier, as the BTC books pay
SLIPPAGE_RATE = Decimal("0.001")

TRENDING_URL = "https://api.coingecko.com/api/v3/search/trending"
KRAKEN_URL = "https://api.kraken.com/0/public/"

# Kraken's own names for coins the rest of the world spells differently.
_KRAKEN_NAMES = {"XBT": "BTC", "XDG": "DOGE"}
# Two coins can share a ticker. The same coin is within a few percent
# across venues; a namesake is not.
_SAME_COIN = Decimal("0.10")


@dataclass(frozen=True)
class Quote:
    bid: Decimal
    ask: Decimal


@dataclass(frozen=True)
class Holding:
    symbol: str
    quantity: Decimal
    cost: Decimal  # everything paid, fee included
    last_bid: Decimal


@dataclass(frozen=True)
class Plan:
    sell: tuple[str, ...]
    buy: tuple[str, ...]


@dataclass(frozen=True)
class Book:
    """`book` and `allocation_usd` are named for `arm_summary.summary`."""

    book: str
    drawdown_limit: Decimal
    allocation_usd: Decimal = CAPITAL

    def db_path(self, root: Path) -> Path:
        return root / f"{self.book}.db"


COINS = Book("noise-crypto", Decimal("0.60"))


def plan_coins(trending: Iterable[str], held: dict[str, Holding]) -> Plan:
    trending = tuple(dict.fromkeys(trending))
    return Plan(
        tuple(s for s in held if s not in trending),
        tuple(s for s in trending if s not in held),
    )


def fetch_trending(quotes: dict[str, Quote], getter=http.get_json) -> list[str]:
    """Trending coins that Kraken trades, most searched first."""
    coins = getter(TRENDING_URL)["coins"]
    if not coins:
        raise RuntimeError("trending list is empty")
    trending = []
    for coin in coins:
        symbol = coin["item"]["symbol"].upper()
        if symbol not in quotes:
            continue
        elsewhere = Decimal(str(coin["item"]["data"]["price"]))
        if abs(quotes[symbol].bid - elsewhere) <= _SAME_COIN * elsewhere:
            trending.append(symbol)
    return trending


def fetch_quotes(getter=http.get_json) -> dict[str, Quote]:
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


def _init(conn, book: Book) -> None:
    store.init_schema(conn)
    # Its own table: `positions` holds whole shares.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS holdings (
            symbol TEXT PRIMARY KEY, quantity TEXT NOT NULL, cost TEXT NOT NULL,
            last_bid TEXT NOT NULL
        )
        """
    )
    conn.execute("INSERT OR IGNORE INTO state VALUES ('cash', ?)", (str(book.allocation_usd),))
    conn.commit()


def _load(conn) -> tuple[Decimal, dict[str, Holding]]:
    rows = conn.execute("SELECT symbol, quantity, cost, last_bid FROM holdings ORDER BY symbol")
    held = {s: Holding(s, Decimal(q), Decimal(c), Decimal(b)) for s, q, c, b in rows}
    return Decimal(store.get_state(conn, "cash")), held


def _record(conn, today, book, side, holding: Holding, cash, quoted, price, fee, pnl=None) -> None:
    """Holding, cash and fill together: `log_fill` commits all three."""
    try:
        if side == "BUY":
            conn.execute(
                "INSERT INTO holdings VALUES (?, ?, ?, ?)",
                (holding.symbol, str(holding.quantity), str(holding.cost), str(holding.last_bid)),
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


def run_book(conn, book: Book, quotes: dict[str, Quote], trending: list[str], today: str) -> int:
    """Sell, buy, then record the mark. Returns the trades made."""
    cash, held = _load(conn)
    plan = plan_coins(trending, held)

    # Mark first: a holding with no quote today keeps its last one, so one
    # delisted coin cannot stop the whole book from being valued.
    for symbol in held:
        if symbol in quotes:
            conn.execute("UPDATE holdings SET last_bid = ? WHERE symbol = ?",
                         (str(quotes[symbol].bid), symbol))
        else:
            print(f"{today} {book.book}: no price for {symbol}, keeping it at its last one")
    conn.commit()
    cash, held = _load(conn)
    equity = _equity(cash, held)
    mark = killswitch.update_high_water_mark(conn, equity)
    if (not killswitch.is_halted(conn)
            and killswitch.should_halt(equity, mark, book.drawdown_limit)):
        killswitch.trip(conn, f"equity {equity} against a {mark} peak, limit {book.drawdown_limit}")
    halted = killswitch.is_halted(conn)

    trades = 0
    for symbol in held if halted else plan.sell:
        if symbol not in quotes:
            continue
        quote, holding = quotes[symbol], held[symbol]
        price = quote.bid * (1 - SLIPPAGE_RATE)
        gross = price * holding.quantity
        fee = gross * FEE_RATE
        cash += gross - fee
        _record(conn, today, book, "SELL", holding, cash, quote.bid, price, fee,
                gross - fee - holding.cost)
        trades += 1
    for symbol in () if halted else plan.buy:
        spend = min(STAKE, cash)
        if spend < STAKE / 2:
            break
        quote = quotes[symbol]
        price = quote.ask * (1 + SLIPPAGE_RATE)
        quantity = (spend / (price * (1 + FEE_RATE))).quantize(
            Decimal("0.00000001"), rounding=ROUND_DOWN)
        fee = price * quantity * FEE_RATE
        cost = price * quantity + fee
        cash -= cost
        _record(conn, today, book, "BUY",
                Holding(symbol, quantity, cost, quote.bid),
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


def run(getter=http.get_json, root: Path = ROOT, today: str | None = None) -> int:
    today = today or calendar.now_et().date().isoformat()
    root.mkdir(parents=True, exist_ok=True)
    conn = store.connect(str(COINS.db_path(root)))
    try:
        _init(conn, COINS)
        quotes = fetch_quotes(getter)
        trades = run_book(conn, COINS, quotes, fetch_trending(quotes, getter), today)
        status = "halted" if killswitch.is_halted(conn) else "ok"
        store.log_run_outcome(conn, today, status, trades, f"{trades} trade(s)")
        return 0
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        print(f"{today} {COINS.book}: FAILED {detail}")
        conn.rollback()
        store.log_run_outcome(conn, today, "degraded", 0, detail)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(run())
