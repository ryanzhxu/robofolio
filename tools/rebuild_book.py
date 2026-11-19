"""Rebuild the strategy book from the broker's own executions.

The recovery path for when the book and the broker disagree. The broker
is authoritative for what is held and what was paid; this reconstructs
the book from that record rather than patching individual rows by hand.

Written after 2026-11-19, when four opened positions were recorded as
zero fills because the positions snapshot lagged the orders (fixed in
#22). The book held 8,335 of cash it had already spent and the broker
held four positions the book had never heard of. The next run would have
halted on reconciliation -- correctly, but with no way forward.

## How cash is reconstructed

Not by adjusting the current figure, which is the number in doubt.
Replayed from the allocation through every execution the broker reports:

    cash = allocation
           - sum(buy quantity x price + commission)
           + sum(sell quantity x price - commission)

So the result depends only on the broker's record and the configured
allocation, and is reproducible from them.

## What it cannot recover

Invalidation levels are not in any broker record -- they come from the
signals service and are a property of the decision, not the trade. They
are refetched at current values, which will differ slightly from the
levels in force when each position was opened. Stated because it means a
rebuilt book is not bit-identical to one that was never broken, and the
stops will sit at today's levels rather than the original ones.

Dry run by default. `--apply` writes, after a backup.
"""

import argparse
import os
import shutil
import sqlite3
import sys
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner import broker, signals  # noqa: E402
from runner.config import load_config  # noqa: E402


def replay_cash(allocation: Decimal, executions: dict) -> tuple[Decimal, int, int]:
    """(cash, buys, sells) from the allocation through every execution."""
    cash, buys, sells = allocation, 0, 0
    for ref, fill in executions.items():
        if fill.quantity is None or fill.price is None:
            continue
        notional = fill.quantity * fill.price
        commission = fill.commission or Decimal(0)
        if ref.endswith("-BUY"):
            cash -= notional + commission
            buys += 1
        elif ref.endswith("-SELL"):
            cash += notional - commission
            sells += 1
    return cash, buys, sells


# The signals service returns 503 under load often enough that a single
# attempt leaves positions without a stop -- observed while rebuilding on
# 2026-11-19, where ADBE failed on the first try and succeeded on a
# retry. A recovery tool must not quietly hand back a book whose
# positions cannot be stopped out.
_INVALIDATION_ATTEMPTS = 4
_INVALIDATION_WAIT_SECONDS = 3.0


def fetch_invalidation(base: str, symbol: str) -> Decimal | None:
    """The invalidation level for `symbol`, retried through the 503s."""
    for attempt in range(_INVALIDATION_ATTEMPTS):
        try:
            return signals.fetch_entry(base, symbol).invalidation_level
        except Exception:
            if attempt < _INVALIDATION_ATTEMPTS - 1:
                time.sleep(_INVALIDATION_WAIT_SECONDS)
    return None


def entry_prices(executions: dict) -> dict[str, tuple[Decimal, str]]:
    """{symbol: (price, opened_at)} from the most recent BUY per symbol."""
    out: dict[str, tuple[Decimal, str]] = {}
    for ref, fill in sorted(executions.items()):
        if not ref.endswith("-BUY") or fill.price is None:
            continue
        # "2026-11-19-ACN-BUY" -> date, symbol
        parts = ref.split("-")
        day, symbol = "-".join(parts[:3]), "-".join(parts[3:-1])
        out[symbol] = (fill.price, f"{day}T00:00:00")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="write (default is a dry run)")
    args = parser.parse_args()

    cfg = load_config(os.environ)
    positions = broker.live_positions(cfg.gateway_base, cfg.account_id)
    executions = broker.fills_by_ref(broker.trades(cfg.gateway_base, cfg.account_id))
    if not executions:
        print("the broker reports no executions; refusing to rebuild from nothing", file=sys.stderr)
        return 1

    cash, buys, sells = replay_cash(cfg.allocation_usd, executions)
    prices = entry_prices(executions)

    conn = sqlite3.connect(cfg.db_path)
    before = {s: q for s, q in conn.execute("select symbol,quantity from positions")}
    before_cash = conn.execute("select value from state where key='uninvested'").fetchone()

    print(f"  executions replayed : {buys} buys, {sells} sells")
    print(f"  cash   {before_cash[0] if before_cash else '?':>18} -> {cash}")
    print(f"  book   {before}")
    print(f"  broker {positions}")
    print()
    rows = []
    for symbol, quantity in sorted(positions.items()):
        price, opened = prices.get(symbol, (None, None))
        if price is None:
            print(f"  {symbol}: held but no BUY execution found; cannot price it", file=sys.stderr)
            return 1
        invalidation = fetch_invalidation(cfg.signals_base, symbol)
        if invalidation is None:
            print(f"  {symbol}: invalidation unavailable; this position will have no stop")
        rows.append((symbol, quantity, str(price), None if invalidation is None else str(invalidation), opened))
        print(f"  {symbol:6} {quantity:>4} @ {price:>9}  opened {opened[:10]}  invalidation {invalidation}")

    if not args.apply:
        print("\ndry run; pass --apply to write")
        return 0

    backup = f"{cfg.db_path}.bak-before-rebuild"
    shutil.copy2(cfg.db_path, backup)
    print(f"\nbackup {backup}")
    conn.execute("delete from positions")
    conn.executemany(
        "insert into positions(symbol,quantity,entry_price,invalidation_level,opened_at)"
        " values(?,?,?,?,?)", rows,
    )
    conn.execute("insert into state(key,value) values('uninvested',?)"
                 " on conflict(key) do update set value=excluded.value", (str(cash),))
    conn.commit()

    after = {s: q for s, q in conn.execute("select symbol,quantity from positions")}
    print(f"  book now {after}")
    print(f"  reconciles: {after == positions}")
    return 0 if after == positions else 1


if __name__ == "__main__":
    sys.exit(main())
