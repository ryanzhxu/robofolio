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

## Where the executions come from

The broker is tried first -- it is authoritative for price and
commission -- but its trade list only covers a trailing window, and a
halt discovered after that window closes leaves it reporting nothing for
the very session that needs recovering. When it is empty, this falls
back to the book's own `fills` table, written when each order was
placed. It is authoritative for nothing but its own record, which is the
whole reason it exists: `store_executions` resolves what `run.py`
recorded as an ambiguous zero-quantity SELL against the broker's current
holdings, rather than trusting either side blindly.

## Which trades and which positions are this arm's

The trade list and the positions snapshot are both the whole *account's*,
and two arms can share one account. So the executions are filtered to the
refs this arm placed, and every peer book's holdings are subtracted from
the account's before anything is written. Both halves matter: the first
decides what was paid, the second decides what is held.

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

from runner import broker, signals, store  # noqa: E402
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


def resolve_unknown_sell(symbol: str, held_before: dict[str, int], account: dict[str, int]) -> int:
    """How many shares a SELL of unknown quantity actually filled.

    `run.py`'s `_confirmed_quantity` writes a SELL's quantity as 0 whenever
    the positions snapshot had not yet caught up with the order at
    confirmation time -- an unconfirmed zero, not an observed one, because
    overstating a close's proceeds is the one direction that number must
    never err. By the time this tool runs, the broker's own current
    holding has caught up and is the one place left to settle it: whatever
    `held_before` no longer accounts for is what actually sold, whether
    that is all of it, none of it, or something in between.

    **`account` must already be this arm's share, not the whole account.**
    Two arms holding the same symbol is routine, not an edge case (both
    rank the same universe over the same broker account), so the caller
    has to subtract every peer's holding first -- `arm_positions`'s first
    return value -- or a peer's shares of this symbol are read as part of
    what this arm sold.
    """
    return held_before.get(symbol, 0) - account.get(symbol, 0)


def store_executions(
    conn: sqlite3.Connection, held_before: dict[str, int], account: dict[str, int]
) -> tuple[dict[str, broker.Fill], int]:
    """(executions keyed by ref, count of limit_fallback rows), read from
    this book's own `fills` table rather than the broker's trade list --
    for a session old enough that the broker no longer reports it, but
    recent enough that this book logged it when each order was placed.

    Same dict shape as `broker.fills_by_ref`, so `arm_executions`,
    `replay_cash` and `entry_prices` consume it unchanged. A SELL of
    quantity 0 or NULL goes through `resolve_unknown_sell` -- see that
    function for what `account` must already have had subtracted from it.
    A BUY recorded at quantity 0 or NULL is dropped rather than resolved:
    an *unconfirmed* open is always recorded at the submitted quantity in
    `run.py`, never 0, but `_confirmed_quantity` also has a branch where
    the broker itself confirms an execution of 0 shares, and nothing
    resolves a BUY's unknown fill the way a SELL resolves against current
    holdings. Never observed against the live book, but not provably
    impossible, so it is handled the same as any other unreplayable row:
    dropped, which leaves the position unpriced and `main` refuses rather
    than guessing.
    """
    rows = conn.execute(
        "select symbol, side, ref, fill_price, fill_source, quantity, commission from fills"
    ).fetchall()
    executions: dict[str, broker.Fill] = {}
    fallbacks = 0
    skipped = 0
    for symbol, side, ref, fill_price, fill_source, quantity, commission in rows:
        if not ref:
            # Cannot be keyed into the dict every consumer expects. Counted
            # and printed rather than dropped in silence, which is the
            # exact failure this tool exists to undo.
            skipped += 1
            continue
        if fill_source == "limit_fallback":
            fallbacks += 1
        if side == "SELL" and not quantity:
            quantity = resolve_unknown_sell(symbol, held_before, account)
        if not quantity or fill_price is None:
            continue
        executions[ref] = broker.Fill(
            quantity=Decimal(quantity),
            price=Decimal(fill_price),
            commission=Decimal(commission) if commission is not None else Decimal(0),
        )
    print(f"  local fills: {skipped} row(s) skipped (no ref)")
    return executions, fallbacks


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


def invalidation_for(
    book: str, symbol: str, entry_price: Decimal, cfg, *, fetcher=fetch_invalidation
) -> Decimal | None:
    """The stop level for a rebuilt position, by the rule its own book uses.

    `quant`'s stop is a pure function of the entry price -- `runner/quant.py`
    computes the live value the same way -- so it is derived here rather
    than routed through the signals service, which fails on ~29% of names
    and would hand back foreign stops on some positions and none on others.
    `signal`, and the empty book name a box predating per-arm books still
    carries, have no such rule: their invalidation is a property of the
    decision, not the entry price, so they still go through `fetcher`'s
    retry.

    `book` is a parameter rather than read off `cfg` so a caller can name a
    book without constructing a matching `Config`. Any name this function
    does not recognize raises instead of falling through to either rule --
    including `trend`, whose exit is the 200-day band rather than a
    per-position stop and does not exist yet. A wrong stop on an unattended
    book is silent until it fires or fails to fire, so the unknown case must
    refuse, not guess.
    """
    if book == "quant":
        return entry_price * (1 - cfg.quant_stop)
    if book in ("signal", ""):
        return fetcher(cfg.signals_base, symbol)
    raise ValueError(f"no stop rule for book {book!r}")


def parse_ref(ref: str, book: str) -> tuple[str, str, str] | None:
    """(day, symbol, side) from a client order ref, or None if unparseable.

    Two formats, because a book that traded before per-arm refs existed
    carries both: the original `{date}-{symbol}-{side}`, and
    `{date}-{book}-{symbol}-{side}` since 2026-12-19. The live quant book
    is exactly that mixed history -- it has traded since 2026-12-02 -- and
    a parser that understands only one of them keeps the newest ref of
    that format and silently ignores every ref of the other.

    Symbols can contain a hyphen (BRK-B), which is why the parts are
    joined rather than indexed: the date is the first three, the side is
    the last, and everything between is the symbol, optionally prefixed
    with the arm that placed it.

    With no `book` configured there is nothing to strip, so a box-mate's
    ref parses as a bare symbol of `value-ACN`. `arm_executions` is what
    rejects that, by asking the broker which symbol the ref really traded.
    """
    parts = ref.split("-")
    if len(parts) < 5:  # date (3) + symbol (>= 1) + side (1)
        return None
    day, side = "-".join(parts[:3]), parts[-1]
    symbol = "-".join(parts[3:-1])
    if book and symbol.startswith(f"{book}-"):
        symbol = symbol[len(book) + 1:]
    return day, symbol, side


def arm_executions(executions: dict, symbols: dict[str, str], book: str) -> dict:
    """Only the executions this arm placed, keyed by ref as they arrive.

    The trade list is the whole account's, so with two arms sharing one it
    carries the box-mate's fills too. Replaying those into this arm's cash
    and pricing this arm's positions off them attributes the box-mate's
    trading to this arm.

    A ref belongs to this arm when it names this arm, or when it names no
    arm at all -- that second case is this book's own pre-2026-12-19
    history. `symbols` maps each ref to the symbol the broker reports for
    it, and is the only thing that tells a box-mate's `{date}-value-ACN-SELL`
    apart from a bare hyphenated symbol: no broker row ever reports a
    symbol of `value-ACN`.
    """
    kept = {}
    for ref, fill in executions.items():
        parsed = parse_ref(ref, book)
        if parsed is None:
            continue
        if parsed[1] != symbols.get(ref, parsed[1]):
            continue
        kept[ref] = fill
    return kept


def arm_positions(
    account: dict[str, int], peers: dict[str, int]
) -> tuple[dict[str, int], dict[str, int]]:
    """(this arm's share of the account, any symbol the peers over-claim).

    The broker reports one quantity per symbol for the whole account, so
    writing it verbatim into one arm's book claims the box-mate's
    positions as this arm's. What is left after every peer's book is
    subtracted is this arm's.

    A negative remainder is returned rather than written: the peer book
    claiming more than the account holds is itself the thing a human has
    to fix, and a negative position would hide it.
    """
    share, overclaimed = {}, {}
    for symbol in sorted(set(account) | set(peers)):
        quantity = account.get(symbol, 0) - peers.get(symbol, 0)
        if quantity < 0:
            overclaimed[symbol] = quantity
        elif quantity:
            share[symbol] = quantity
    return share, overclaimed


def entry_prices(executions: dict, book: str) -> dict[str, tuple[Decimal, str]]:
    """{symbol: (price, opened_at)} from the most recent BUY per symbol.

    Sorted by ref, which sorts by date first because the date prefix is
    ISO and fixed-width -- so the newest BUY wins across both ref formats
    rather than the newest of whichever format the parser understood.
    """
    out: dict[str, tuple[Decimal, str]] = {}
    for ref, fill in sorted(executions.items()):
        if not ref.endswith("-BUY") or fill.price is None:
            continue
        parsed = parse_ref(ref, book)
        if parsed is None:
            continue
        day, symbol, _side = parsed
        out[symbol] = (fill.price, f"{day}T00:00:00")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="write (default is a dry run)")
    args = parser.parse_args()

    cfg = load_config(os.environ)
    account = broker.live_positions(cfg.gateway_base, cfg.account_id)
    trades = broker.trades(cfg.gateway_base, cfg.account_id)
    conn = sqlite3.connect(cfg.db_path)
    # The book's current positions -- not yet overwritten, since --apply
    # hasn't run -- which is exactly the pre-halt state a locally-sourced
    # unknown-quantity SELL has to be differenced against.
    before = {s: q for s, q in conn.execute("select symbol,quantity from positions")}

    # A peer book that has never been written contributes nothing; one
    # that exists and cannot be read is a sum this tool cannot verify, and
    # it must not rebuild against a guess. Computed before the fallback
    # below needs it: two arms holding the same symbol is routine, not an
    # edge case, so resolving a local SELL's unknown quantity against the
    # raw account would read a peer's shares of that symbol as part of
    # what this arm sold.
    try:
        peers = store.peer_positions(cfg.peer_db_paths)
    except sqlite3.Error as exc:
        print(f"a peer book exists but could not be read: {exc!r}", file=sys.stderr)
        return 1
    positions, overclaimed = arm_positions(account, peers)
    if overclaimed:
        print(
            f"the peer books claim more than the account holds: {overclaimed}; "
            "fix the peer book before rebuilding this one",
            file=sys.stderr,
        )
        return 1

    broker_fills = broker.fills_by_ref(trades)
    if broker_fills:
        print("  source : broker trade list")
        executions = arm_executions(
            broker_fills, {t.order_ref: t.symbol for t in trades if t.order_ref}, cfg.book,
        )
    else:
        # The broker's trade list only covers a trailing window; once it
        # closes on the session under recovery, the broker has nothing to
        # say about it. This book's own `fills` table still does.
        local_fills, fallbacks = store_executions(conn, before, positions)
        symbols = {ref: symbol for ref, symbol in conn.execute("select ref, symbol from fills")}
        executions = arm_executions(local_fills, symbols, cfg.book)
        print(f"  source : local fills table ({fallbacks} limit_fallback)")

    if not executions:
        print(
            "neither the broker nor the local fills table reports any executions; "
            "refusing to rebuild from nothing",
            file=sys.stderr,
        )
        return 1

    cash, buys, sells = replay_cash(cfg.allocation_usd, executions)
    prices = entry_prices(executions, cfg.book)

    before_cash = conn.execute("select value from state where key='uninvested'").fetchone()

    print(f"  executions replayed : {buys} buys, {sells} sells ({cfg.book or 'this book'})")
    print(f"  cash   {before_cash[0] if before_cash else '?':>18} -> {cash}")
    print(f"  book   {before}")
    print(f"  broker {account}")
    if peers:
        # Printed separately rather than folded into one figure: a number
        # matching no database on the box is unactionable.
        print(f"  peers  {peers}")
        print(f"  this arm's share {positions}")
    print()
    rows = []
    for symbol, quantity in sorted(positions.items()):
        price, opened = prices.get(symbol, (None, None))
        if price is None:
            print(f"  {symbol}: held but no BUY execution found; cannot price it", file=sys.stderr)
            return 1
        invalidation = invalidation_for(cfg.book, symbol, price, cfg)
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
