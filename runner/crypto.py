"""Three BTC paper books on the Kraken CLI: two rules and buy-and-hold.

    btc-200d  long above the 200-day average +3%, cash below it -3%
    btc-20d   long on a close above the prior 20-day high, cash on a
              close below the prior 10-day low
    btc-hold  buys once and never sells: the bar the other two must beat

Paper only, by construction. `kraken order ...` outside a paper workspace
places a real order, so `Kraken` refuses any command other than
`kraken paper ...` and `kraken ohlc`, and starts the process with an empty
environment and its own HOME, so no credential on the box can reach it.

Kraken's paper workspace is the only record of cash and coin. The SQLite
file beside it holds what the daily email reads -- marks, fills, the
high-water mark and the halt flag -- and is never used to decide what is
held. The target is replayed from completed daily candles on every run, so
a missed or repeated run cannot leave a book out of step: the next one
compares target with holdings and trades the difference.

Cron runs this after the 00:00 UTC daily close and again at 18:10, which
retries a failed run and freshens the mark before the email goes out.
"""

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Callable, Sequence

from runner import killswitch, store

PAIR = "BTCUSD"
CAPITAL = Decimal("10000")
# Kraken CLI's own paper default, stated here so an upgrade cannot change
# what the three books are charged halfway through the comparison.
FEE_RATE = Decimal("0.008")
SLIPPAGE_RATE = Decimal("0.001")
# Room for the price to move between the candle and the fill. An order one
# cent too large is rejected whole.
CASH_BUFFER = Decimal("0.995")

ROOT = Path.home() / "robofolio" / "crypto"
BINARY = Path.home() / "kraken-cli" / "kraken"


@dataclass(frozen=True)
class Candle:
    time: int
    high: Decimal
    low: Decimal
    close: Decimal


def trend_target(candles: Sequence[Candle], days: int = 200,
                 band: Decimal = Decimal("0.03")) -> bool:
    """True if the 200-day rule is long after the last candle."""
    _require(candles, days)
    closes = [c.close for c in candles]
    held = False
    for i in range(days - 1, len(closes)):
        average = sum(closes[i - days + 1:i + 1]) / days
        if closes[i] > average * (1 + band):
            held = True
        elif closes[i] < average * (1 - band):
            held = False
    return held


def breakout_target(candles: Sequence[Candle], entry: int = 20,
                    leave: int = 10) -> bool:
    """True if the breakout rule is long after the last candle."""
    _require(candles, entry + 1)
    held = False
    for i in range(entry, len(candles)):
        close = candles[i].close
        if close > max(c.high for c in candles[i - entry:i]):
            held = True
        elif close < min(c.low for c in candles[i - leave:i]):
            held = False
    return held


def hold_target(candles: Sequence[Candle]) -> bool:
    return True


def _require(candles: Sequence[Candle], count: int) -> None:
    if len(candles) < count:
        raise ValueError(f"{len(candles)} completed candles, need {count}")


@dataclass(frozen=True)
class Book:
    """`book` and `allocation_usd` are named for `arm_summary.summary`."""

    book: str
    target: Callable[[Sequence[Candle]], bool]
    # Wide because BTC is: the 20-day rule's backtest since 2018 fell 54%,
    # so the stock arms' 10% would halt these on an ordinary month. None is for
    # the benchmark, which stops being one if it can sell.
    drawdown_limit: Decimal | None
    allocation_usd: Decimal = CAPITAL

    def db_path(self, root: Path) -> Path:
        return root / f"{self.book}.db"


BOOKS = (
    Book("btc-200d", trend_target, Decimal("0.60")),
    Book("btc-20d", breakout_target, Decimal("0.60")),
    Book("btc-hold", hold_target, None),
)


class Kraken:
    def __init__(self, binary: Path = BINARY, home: Path = ROOT / "kraken-home",
                 runner=subprocess.run):
        self._binary, self._home, self._runner = binary, home, runner

    def __call__(self, *args: str) -> dict:
        if args[0] not in ("paper", "ohlc"):
            raise ValueError(f"refusing a non-paper command: {args[0]}")
        done = self._runner(
            [str(self._binary), *args, "-o", "json"],
            capture_output=True, text=True, timeout=30,
            env={"HOME": str(self._home), "PATH": "/usr/bin:/bin",
                 "KRAKEN_NO_UPDATE_CHECK": "1"},
        )
        if done.returncode != 0:
            raise RuntimeError(
                f"kraken {' '.join(args[:2])}: {(done.stdout or done.stderr).strip()[:300]}"
            )
        return json.loads(done.stdout, parse_float=Decimal)


def fetch_candles(kraken) -> tuple[list[Candle], Decimal]:
    """(completed daily candles, latest price).

    The final row is today's unfinished candle. Its close is the current
    price, which sizes an order; it must never decide one.
    """
    data = kraken("ohlc", PAIR, "--interval", "1440")
    rows = data["candles"]
    done = [
        Candle(r["time"], Decimal(r["high"]), Decimal(r["low"]), Decimal(r["close"]))
        for r in rows if r["time"] <= data["last"]
    ]
    return done, Decimal(rows[-1]["close"])


def _balances(kraken, book: Book) -> tuple[Decimal, Decimal]:
    held = kraken("paper", "balance", "--workspace", book.book)["balances"]
    return tuple(
        Decimal(held.get(asset, {}).get("total", "0")) for asset in ("USD", "BTC")
    )


def _equity(kraken, book: Book) -> Decimal:
    status = kraken("paper", "status", "--workspace", book.book)
    if not status["valuation_complete"]:
        raise RuntimeError("Kraken could not price the workspace")
    return Decimal(status["current_value"])


def _ensure_workspace(conn, kraken, book: Book) -> None:
    """Create the workspace on the first run, and only then.

    Recreating a lost one would hand the book a fresh $10,000 and read as a
    recovery, so after the first run a missing workspace is an error.
    """
    if store.get_state(conn, "workspace_created"):
        return
    try:
        kraken("paper", "init", book.book, "--capital", str(CAPITAL),
               "--fee-rate", str(FEE_RATE), "--slippage-rate", str(SLIPPAGE_RATE))
    except RuntimeError as exc:
        # A first run that died between creating it and recording that it had.
        if "already exists" not in str(exc):
            raise
    store.set_state(conn, "workspace_created", "1")


def _order(conn, kraken, book: Book, today: str, side: str,
           volume: Decimal, quoted: Decimal) -> None:
    fill = kraken("paper", side, PAIR, str(volume), "--workspace", book.book)
    if fill.get("action") != "market_order_filled":
        raise RuntimeError(f"{side} not filled: {fill}")
    price, fee, cost = (Decimal(fill[k]) for k in ("price", "fee", "cost"))
    entry = pnl = None
    if side == "sell":
        bought = conn.execute(
            "SELECT fill_price, commission FROM fills WHERE side = 'BUY'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if bought:
            entry = Decimal(bought[0])
            pnl = cost - fee - (entry * volume + Decimal(bought[1]))
    store.log_fill(conn, today, PAIR, side.upper(), fill["trade_id"], quoted, None,
                   price, "simulated", str(volume), fee, entry, pnl)
    print(f"{today} {book.book}: {side} {volume} BTC @ {price}, fee {fee}")


def run_book(conn, kraken, book: Book, candles: Sequence[Candle],
             price: Decimal, today: str) -> int:
    """Bring one book to its target and record its mark. Orders placed."""
    _ensure_workspace(conn, kraken, book)
    cash, coin = _balances(kraken, book)
    equity = _equity(kraken, book)
    mark = killswitch.update_high_water_mark(conn, equity)
    if (book.drawdown_limit is not None and not killswitch.is_halted(conn)
            and killswitch.should_halt(equity, mark, book.drawdown_limit)):
        killswitch.trip(
            conn, f"equity {equity} against a {mark} peak, limit {book.drawdown_limit}"
        )

    want = book.target(candles) and not killswitch.is_halted(conn)
    orders = 0
    if want and not coin:
        volume = (cash * CASH_BUFFER / (price * (1 + SLIPPAGE_RATE) * (1 + FEE_RATE))
                  ).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
        _order(conn, kraken, book, today, "buy", volume, price)
        orders = 1
    elif coin and not want:
        _order(conn, kraken, book, today, "sell", coin, price)
        orders = 1
    if orders:
        cash, coin = _balances(kraken, book)
        equity = _equity(kraken, book)
        mark = killswitch.update_high_water_mark(conn, equity)
    store.log_run_mark(conn, today, equity, mark, cash, 1 if coin else 0)
    print(f"{today} {book.book}: equity {equity}, {'long' if coin else 'cash'}")
    return orders


def run(kraken, root: Path = ROOT, today: str | None = None) -> int:
    """Every book, each on its own: one failing must not stop the others."""
    today = today or datetime.now(timezone.utc).date().isoformat()
    root.mkdir(parents=True, exist_ok=True)
    (root / "kraken-home").mkdir(mode=0o700, exist_ok=True)
    candles, price, problem = [], Decimal(0), None
    try:
        candles, price = fetch_candles(kraken)
    except Exception as exc:
        problem = exc
    failed = 0
    for book in BOOKS:
        conn = store.connect(str(book.db_path(root)))
        try:
            store.init_schema(conn)
            if problem:
                raise problem
            orders = run_book(conn, kraken, book, candles, price, today)
            status = "halted" if killswitch.is_halted(conn) else "ok"
            store.log_run_outcome(conn, today, status, orders, f"{orders} order(s)")
        except Exception as exc:
            failed += 1
            detail = f"{type(exc).__name__}: {exc}"
            print(f"{today} {book.book}: FAILED {detail}")
            store.log_run_outcome(conn, today, "degraded", 0, detail)
        finally:
            conn.close()
    return 1 if failed else 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(run(Kraken()))
