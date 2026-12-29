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

Both sources, merged, because they are good at different things.

The broker is authoritative for price and commission -- `fills_by_ref`
documents what trusting the book's own numbers cost on the first live
day. But its trade list does not reach back far: run against the live
quant box on 2026-12-20 it returned 44 rows covering only the 2026-12-14
session, not the 2026-12-02 opens and not the 11th. How far it reaches
is unmeasured -- one session fits that observation as well as any number
of days, and that call sent no `days` parameter, so what was seen was the
gateway's default. It now asks for the documented maximum of seven.

The book's own `fills` table, written when each order was placed, is the
only record that covers the whole history. It is authoritative for
nothing but that, which is the whole reason `store_executions` resolves
what `run.py` recorded as an ambiguous zero-quantity SELL against the
broker's current holdings rather than trusting either side blindly.

So the local table is the base and the broker is overlaid on it by ref.
Choosing one fails in both directions. The broker alone replays only the
sessions still inside its window: on the live book that was 19 buys of
40, and 100,960.77 of proposed cash against a true -7,136.94 -- wrong by
roughly the entire allocation, because every 2026-12-02 purchase was
invisible. The local table alone carries recorded limits in place of
fills wherever the broker had not reported an execution yet.

`main` reports what each source contributed rather than which one won: an
operator approving `--apply` is approving two claims at once, that the
history is complete and that the prices are real.

## Which trades and which positions are this arm's

The trade list and the positions snapshot are both the whole *account's*,
and two arms can share one account. So the executions are filtered to the
refs this arm placed, and every peer book's holdings are subtracted from
the account's before anything is written. Both halves matter: the first
decides what was paid, the second decides what is held.

## What it cannot recover

A rebuilt book is not bit-identical to one that was never broken, and the
difference is in the stops. Neither book's stop rule reads anything the
broker reports:

  - `quant`'s stop is derived here by the same function the live book
    stops out on, but from a different input: the live run computes it
    from the decision-time quote and this computes it from the fill. The
    two differ by quote-to-fill slippage -- sub-1% on every fill measured
    so far, but not zero.
  - `signal`'s invalidation is a property of the decision, not the trade,
    and exists nowhere but the signals service. It is refetched at
    current values, so those stops sit at today's levels rather than the
    ones in force when each position was opened.

Dry run by default. `--apply` writes, after a backup.
"""

import argparse
import os
import shutil
import sqlite3
import sys
import time
from collections import Counter
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from runner import broker, quant, signals, store  # noqa: E402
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


def resolve_unknown_sell(
    symbol: str, held_before: dict[str, int], arm_share: dict[str, int]
) -> int | None:
    """How many shares a SELL of unknown quantity actually filled, or None
    when the difference cannot answer that.

    `run.py`'s `_confirmed_quantity` writes a SELL's quantity as 0 whenever
    the positions snapshot had not yet caught up with the order at
    confirmation time -- an unconfirmed zero, not an observed one, because
    overstating a close's proceeds is the one direction that number must
    never err. By the time this tool runs, the broker's own current
    holding has caught up and is the one place left to settle it: whatever
    `held_before` no longer accounts for is what actually sold, whether
    that is all of it, none of it, or something in between.

    A symbol sold and re-bought in the same session breaks that: this arm
    now holds *more* than the book did, the difference is negative, and a
    negative is none of those three. Refused rather than returned, the way
    `arm_positions` refuses a negative remainder -- `replay_cash` would
    otherwise read it as a sale that *charged* the book for its own
    proceeds. The sale's notional is then missing from the replay, which
    leaves cash understated; the caller names the symbol so a human reading
    the dry run can see which one.

    **`arm_share` must already be this arm's share, not the whole
    account.** Two arms holding the same symbol is routine, not an edge
    case (both rank the same universe over the same broker account), so the
    caller has to subtract every peer's holding first --
    `arm_positions`'s first return value -- or a peer's shares of this
    symbol are read as part of what this arm sold.
    """
    quantity = held_before.get(symbol, 0) - arm_share.get(symbol, 0)
    return None if quantity < 0 else quantity


@dataclass(frozen=True)
class LocalFills:
    """This book's own record of a session, and what it had to leave out.

    Everything but `executions` exists to be printed: a row this tool
    cannot replay, and does not name, reproduces the silent-wrong-number
    failure it was written to undo.
    """

    executions: dict[str, broker.Fill]
    fallback_refs: frozenset[str]  # priced at the limit, not at a fill
    simulated: int                 # dry-run rows, excluded from the replay
    no_ref: int                    # unkeyable, so unreplayable
    # (ref, symbol), not just the symbol: whether the proceeds are really
    # missing depends on whether the *broker* reported that ref, which the
    # caller can only ask with the ref in hand.
    unresolvable_sells: tuple[tuple[str, str], ...]


def held_before_unknown_sells(
    rows: list[tuple], reported: dict[str, broker.Fill], held_before: dict[str, int]
) -> dict[str, int]:
    """What this arm would still hold had no unknown-quantity SELL filled.

    Bought less sold, from this book's own rows, for every symbol it has a
    BUY for. `held_before` -- the current `positions` table -- answers that
    only until the book is next rewritten: once a rebuild drops a sold
    symbol, differencing against it reads the sale as nothing at all. That
    left 9,109.82 out of the proposal on 2026-12-29, for two 2026-12-14
    sales a rebuild had already accounted for once. It is kept for a symbol
    with no BUY row, whose position predates the `fills` table.
    """
    net: dict[str, int] = {}
    bought = set()
    for symbol, side, ref, _price, source, quantity, _commission in rows:
        if source == "simulated":
            continue
        shares = int(reported[ref].quantity) if ref in reported else int(quantity or 0)
        net[symbol] = net.get(symbol, 0) + (shares if side == "BUY" else -shares)
        if side == "BUY":
            bought.add(symbol)
    return held_before | {symbol: net[symbol] for symbol in bought}


def store_executions(
    conn: sqlite3.Connection,
    held_before: dict[str, int],
    arm_share: dict[str, int],
    reported: dict[str, broker.Fill] = {},
) -> LocalFills:
    """This book's own `fills` table as executions -- the base the broker's
    trade list is overlaid on, because this is the only record that covers
    every session the book has traded rather than the last few days of it.

    `executions` has the same dict shape as `broker.fills_by_ref`, so
    `arm_executions`, `replay_cash` and `entry_prices` consume it
    unchanged. A SELL of quantity 0 or NULL takes the broker's quantity if
    `reported` has its ref, and otherwise goes through
    `resolve_unknown_sell` -- see that function for what `arm_share` must
    already have had subtracted from it. Two of those for one symbol cannot
    be told apart, so unless neither sold anything both are unresolvable.

    `simulated` rows are excluded outright. `run.py` writes one for every
    dry-run order, at the submitted quantity with the limit as the fill
    price and a commission of 0, and replaying them spends cash on orders
    that were never placed and prices positions off them. Both new arms
    run dry before they trade, so both carry such rows before their first
    real order. `supervise.check_fill_sources` excludes them for the same
    reason.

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
    held_before = held_before_unknown_sells(rows, reported, held_before)
    unknown = Counter(
        symbol for symbol, side, ref, _price, source, quantity, _commission in rows
        if side == "SELL" and not quantity and ref and ref not in reported
        and source != "simulated"
    )
    executions: dict[str, broker.Fill] = {}
    fallback_refs: set[str] = set()
    unresolvable: list[tuple[str, str]] = []
    simulated = 0
    no_ref = 0
    for symbol, side, ref, fill_price, fill_source, quantity, commission in rows:
        if fill_source == "simulated":
            simulated += 1
            continue
        if not ref:
            # Cannot be keyed into the dict every consumer expects. Counted
            # and printed rather than dropped in silence, which is the
            # exact failure this tool exists to undo.
            no_ref += 1
            continue
        if fill_source == "limit_fallback":
            fallback_refs.add(ref)
        if side == "SELL" and not quantity:
            if ref in reported:
                quantity = int(reported[ref].quantity)
            else:
                quantity = resolve_unknown_sell(symbol, held_before, arm_share)
                if quantity and unknown[symbol] > 1:
                    quantity = None
            if quantity is None:
                unresolvable.append((ref, symbol))
                continue
        if not quantity or fill_price is None:
            continue
        executions[ref] = broker.Fill(
            quantity=Decimal(quantity),
            price=Decimal(fill_price),
            commission=Decimal(commission) if commission is not None else Decimal(0),
        )
    return LocalFills(
        executions=executions,
        fallback_refs=frozenset(fallback_refs),
        simulated=simulated,
        no_ref=no_ref,
        unresolvable_sells=tuple(unresolvable),
    )


def merge_executions(
    local: dict[str, broker.Fill], reported: dict[str, broker.Fill]
) -> dict[str, broker.Fill]:
    """Every ref either source knows about, priced by the broker where it
    reports one.

    Keyed by ref, so the two line up without matching on symbol, side or
    time -- the ref is what both sides were written against.

    The overlay is the whole row rather than only the price and the
    commission. Where the broker reports a ref it is the authority on what
    filled as much as on what was paid: pairing a locally-resolved quantity
    with a broker price yields a notional neither source vouches for, and
    `fills_by_ref` already drops any row without a usable quantity, so a
    ref present here is one the broker genuinely executed. A ref the local
    table dropped as unreplayable reappears for the same reason -- the
    broker saying it executed settles a question the local row could not.

    `local` is the base and not the other way round: it is the only
    complete history, and overlaying it on the broker would lose nothing
    but would read as though the broker's coverage were the thing being
    filled in.

    The one field the broker does not automatically win is a commission of
    zero. `fills_by_ref` folds an absent or unparseable commission to 0 by
    design -- faithful parsing, where a number that will not parse reads as
    unknown rather than raising -- so a 0 there means *unreported* as often
    as it means free, and taking it over a recorded one understates cost in
    the single number the drawdown kill switch reads. A recorded commission
    is a documented $1.00-per-order assumption rather than an observation,
    so preferring it can overstate cost slightly; that is the direction
    this book errs in everywhere else.
    """
    merged = dict(local)
    for ref, fill in reported.items():
        base = merged.get(ref)
        if base is not None and not fill.commission and base.commission:
            fill = replace(fill, commission=base.commission)
        merged[ref] = fill
    return merged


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
    book: str, symbol: str, entry_price: Decimal, cfg, *, fetcher=None
) -> Decimal | None:
    """The stop level for a rebuilt position, by the rule its own book uses.

    `quant`'s stop is a pure function of the entry price, so it is derived
    here rather than routed through the signals service, which fails on
    ~29% of names and would hand back foreign stops on some positions and
    none on others. `quant.stop_price` is called rather than re-expressed
    so the two cannot drift; the *input* still differs from the live run's,
    which prices the stop off the decision-time quote rather than the fill.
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

    `fetcher` defaults to None and is resolved here rather than bound as a
    default argument: bound at definition time, patching the module's
    `fetch_invalidation` does not intercept it, and a test meaning to stub
    the service reaches it for real.
    """
    if book == "quant":
        return quant.stop_price(entry_price, cfg.quant_stop)
    if book in ("signal", ""):
        return (fetcher or fetch_invalidation)(cfg.signals_base, symbol)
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
    history. `symbols` maps each ref to the symbol reported for it, and is
    the only thing that tells a box-mate's `{date}-value-ACN-SELL` apart
    from a bare hyphenated symbol: no row anywhere reports a symbol of
    `value-ACN`.

    The comparison runs through `broker.ibkr_symbol` because the gateway
    spells a share class with a space where the universe uses a hyphen --
    BRK-B is BRK B, verified against the live gateway -- and nothing
    translates back. Compared literally, every BRK-B ref the broker reports
    fails this check and leaves the replay, which is a hole in the cash
    figure rather than a rejected box-mate. Normalising cannot let a
    box-mate through: `value-ACN` normalises to `value ACN`, still not
    `ACN`.
    """
    kept = {}
    for ref, fill in executions.items():
        parsed = parse_ref(ref, book)
        if parsed is None:
            continue
        reported = symbols.get(ref)
        if reported is not None and (
            broker.ibkr_symbol(parsed[1]) != broker.ibkr_symbol(reported)
        ):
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


def entry_prices(executions: dict, book: str) -> dict[str, tuple[Decimal, str, str]]:
    """{symbol: (price, opened_at, ref)} from the most recent BUY per symbol.

    Sorted by ref, which sorts by date first because the date prefix is
    ISO and fixed-width -- so the newest BUY wins across both ref formats
    rather than the newest of whichever format the parser understood.

    The winning ref is returned alongside the price so the caller can say
    where that price came from: of two BUYs for one symbol only one sets
    the entry, and only that one's `fill_source` describes it.
    """
    out: dict[str, tuple[Decimal, str, str]] = {}
    for ref, fill in sorted(executions.items()):
        if not ref.endswith("-BUY") or fill.price is None:
            continue
        parsed = parse_ref(ref, book)
        if parsed is None:
            continue
        day, symbol, _side = parsed
        out[symbol] = (fill.price, f"{day}T00:00:00", ref)
    return out


def net_shares(executions: dict, book: str) -> dict[str, int]:
    """{symbol: shares bought less shares sold} across the whole replay.

    The quantity half of `replay_cash`, which only tracks money. A symbol
    whose net differs from what this arm is recorded as holding is a replay
    that does not add up, and the 2026-12-20 defect had exactly that shape:
    ACN netting -10 shares and AMAT -5 against a held 0, because the opens
    were outside the broker's window and the closes were inside it.

    Printed rather than refused on, because a held position legitimately
    can have no BUY row at all. `positions` predates `fills` by nineteen
    days (c840972, 2026-11-11, against 1496b7f, 2026-11-30), the signal
    book was rebuilt on 2026-11-19 in between, and `run.py` wraps
    `_record_fill` in `_safely`, which swallows a failed write. So a
    history beginning before the table covered it nets negative by
    construction, and refusing on that would brick exactly the books this
    tool exists to recover. What refuses instead is a row the table *has*
    and cannot replay -- see `main`.
    """
    out: dict[str, int] = {}
    for ref, fill in executions.items():
        parsed = parse_ref(ref, book)
        if parsed is None or fill.quantity is None:
            continue
        _day, symbol, side = parsed
        signed = int(fill.quantity) * (1 if side == "BUY" else -1)
        out[symbol] = out.get(symbol, 0) + signed
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="write (default is a dry run)")
    parser.add_argument(
        "--accept-drift", action="store_true",
        help="write even though the replayed shares do not match the holding",
    )
    args = parser.parse_args()

    cfg = load_config(os.environ)
    # Echoed before anything else. Every number below is derived from these
    # three, all three live in `~/.env.<arm>` rather than the shared
    # `~/.env`, and two of them have a default that still produces a
    # plausible-looking proposal: `allocation_usd` 10,000 and `book` "",
    # the latter routing every position to the signals service.
    print(f"  book       {cfg.book or '(unset)'}")
    print(f"  database   {cfg.db_path or '(unset)'}")
    print(f"  allocation {cfg.allocation_usd}")
    if not cfg.book or not cfg.db_path:
        print(
            "ROBOFOLIO_BOOK and ROBOFOLIO_DB_PATH must both be set: an unidentified book "
            "has no stop rule, and there is nothing to rebuild without a database. Run as\n"
            "  cd ~/robofolio && set -a && . ~/.env && . ~/.env.<arm> && set +a"
            " && python3 tools/rebuild_book.py",
            file=sys.stderr,
        )
        return 1

    account = broker.live_positions(cfg.gateway_base, cfg.account_id)
    trades = broker.trades(cfg.gateway_base, cfg.account_id, days=broker.MAX_TRADE_DAYS)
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
    local_symbols = {ref: symbol for ref, symbol in conn.execute("select ref, symbol from fills")}
    broker_symbols = {t.order_ref: t.symbol for t in trades if t.order_ref}

    # A ref the two sources name different instruments for, after
    # normalising the gateway's share-class spelling. That is not a
    # disagreement about one field: it says the ref-to-trade mapping itself
    # is broken, which makes the price on that broker row exactly as
    # untrustworthy as the symbol on it. Taking the price while rejecting
    # the symbol is the one combination that cannot be right -- it would
    # price an ACN position off MSFT's fill -- so the overlay is skipped
    # and the local row is kept whole.
    #
    # Kept rather than refused on: the row is internally consistent, being
    # this arm's own record of its own order, and one anomalous broker row
    # must not block the recovery of an otherwise sound book. It is printed
    # instead, loudly.
    contradicted = {
        ref: (local_symbols[ref], broker_symbols[ref])
        for ref in sorted(local_symbols.keys() & broker_symbols.keys())
        if broker.ibkr_symbol(local_symbols[ref]) != broker.ibkr_symbol(broker_symbols[ref])
    }
    reported = {ref: f for ref, f in broker_fills.items() if ref not in contradicted}
    local = store_executions(conn, before, positions, reported)
    merged = merge_executions(local.executions, reported)
    # This arm's own table wins on *symbol*, unlike on price. The
    # cross-check in `arm_executions` exists to reject a box-mate's ref, and
    # no box-mate's ref is in this book's `fills` -- so for a ref this table
    # recorded, its own symbol is the answer and the check has nothing to
    # decide. The broker's spelling is what settles a ref this table has
    # never seen, which is the only case the check is for.
    symbols = broker_symbols | local_symbols
    executions = arm_executions(merged, symbols, cfg.book)

    # What each source contributed, not which one won. The two claims an
    # operator is approving separately: that the history is complete (the
    # local table's job) and that the prices are real (the broker's).
    # Counted against `executions` rather than the raw trade list, which is
    # account-wide: a box-mate's refs are not a hole in this arm's table.
    #
    # Printed before any refusal below, not after: a refusal that does not
    # show its working sends an operator to the database by hand, which is
    # the thing this tool exists to avoid.
    local_arm = local.executions.keys() & executions.keys()
    broker_arm = reported.keys() & executions.keys()
    repriced = local_arm & broker_arm
    broker_only = broker_arm - local_arm
    local_only = local_arm - broker_arm
    # `limit_fallback` describes the local row, not the merged one: a ref
    # the broker repriced is carrying a real fill now, so only the refs it
    # never reported are still priced at a worst case. This is both the
    # count printed below and what marks a position `[limit]`.
    at_limit = local_only & local.fallback_refs
    print(f"  executions {len(executions)} ref(s), from both sources:")
    print(f"    local fills table   {len(local_arm):>4}  the only record spanning "
          "every session")
    print(f"    broker trade list   {len(repriced):>4} repriced, {len(broker_only)} "
          "the local table never recorded")
    print(f"    no broker row       {len(local_only):>4}, of which {len(at_limit)} "
          "priced at a recorded limit")
    print(f"    excluded            {local.simulated:>4} simulated, {local.no_ref} with no ref")

    # A quantity the two sources disagree on. The broker wins -- `run.py`
    # records the *submitted* quantity when no execution was reported at
    # confirmation time, so a local quantity above the broker's is the
    # partial-fill-then-expiry shape -- but the notional moves by the
    # difference, and an operator should not have to derive that from the
    # cash figure.
    for ref in sorted(repriced):
        if local.executions[ref].quantity != reported[ref].quantity:
            print(f"    {ref}: the book recorded {local.executions[ref].quantity} shares, the "
                  f"broker {reported[ref].quantity}; replayed at the broker's")

    # Announced whether or not the local row survived. Gating this on
    # `ref in executions` left the conjunction silent: a row excluded from
    # `local.executions` -- simulated, a zero-quantity BUY, a NULL
    # fill_price -- whose ref the broker also contradicts is dropped from
    # the overlay here and was never in the local executions to begin with,
    # so nothing else mentions it. `dropped` cannot: it only inspects rows
    # that reached `local.executions`, which by construction this one never
    # did. A broker-reported execution leaving the replay in silence is the
    # failure class this tool exists to undo.
    for ref, (ours, theirs) in contradicted.items():
        disagreement = (f"    {ref}: the book recorded it against {ours}, the broker reports "
                        f"{theirs}; a ref naming two instruments cannot price either")
        if ref in executions:
            print(f"{disagreement}, so this row is replayed entirely from the book's own "
                  "record -- quantity, price and commission")
        else:
            print(f"{disagreement}, and this book's own row for it is not replayable, so "
                  "the execution is in neither source's reckoning")

    # Suppressed where that very ref reached the replay anyway: the sale is
    # then accounted for and the warning would be false, in exactly the case
    # merging the two sources was written to fix. Keyed on `executions`
    # rather than on the trade list, because a ref the broker supplied can
    # still have been dropped as a box-mate's.
    unresolved = tuple(s for ref, s in local.unresolvable_sells if ref not in executions)
    if unresolved:
        print("    unknown-quantity sell(s) of a symbol this arm now holds more of than "
              "the book did, so what filled cannot be derived and the proceeds are "
              f"missing from the replay: {', '.join(unresolved)}")

    # Two halves of one invariant: history this book knows it has and knows
    # it cannot replay. The 2026-12-20 defect was the first half -- 21 of 40
    # buys never arrived, and nothing said so. The second is a row the table
    # holds but cannot key, which is just as missing: measured, a BUY with
    # no ref whose position was later closed replays the sale and never the
    # purchase, for 11099.00 against a true 10098.00 and exit 0.
    #
    # Both refuse rather than report. A replay missing executions is a cash
    # figure wrong by their notional, not a book with a blemish. Neither can
    # fire on a history predating the `fills` table itself -- a row has to
    # exist to be counted here -- which is what keeps a book like the one
    # rebuilt on 2026-11-19 recoverable.
    dropped = sorted(local.executions.keys() - executions.keys())
    if dropped:
        print(
            f"{len(dropped)} row(s) of this book's own fills table could not be replayed: "
            f"{', '.join(dropped)}. Every one of them is a ref this arm placed, so the "
            "replayed cash would be short their notional; refusing rather than proposing "
            "a figure with a hole in it",
            file=sys.stderr,
        )
        return 1
    if local.no_ref:
        print(
            f"{local.no_ref} row(s) of this book's own fills table have no ref, so they "
            "cannot be keyed into the replay. They are executions this book recorded and "
            "cannot replay, which leaves the cash short their notional; refusing rather "
            "than proposing a figure with a hole in it",
            file=sys.stderr,
        )
        return 1

    if not executions:
        if merged:
            # Not the same diagnosis as an empty source, and it sends the
            # operator somewhere else entirely: the box-mate traded, this
            # arm did not.
            print(
                f"the broker and this book's fills table report {len(merged)} execution(s) "
                f"between them, none of them this arm's ({cfg.book}); refusing to rebuild "
                "from nothing",
                file=sys.stderr,
            )
        else:
            print(
                "neither the broker nor the local fills table reports any executions; "
                "refusing to rebuild from nothing",
                file=sys.stderr,
            )
        return 1

    cash, buys, sells = replay_cash(cfg.allocation_usd, executions)
    prices = entry_prices(executions, cfg.book)

    before_cash = conn.execute("select value from state where key='uninvested'").fetchone()

    print(f"  executions replayed : {buys} buys, {sells} sells ({cfg.book})")
    # The replay's share arithmetic against what is held. `replay_cash`
    # only tracks money, so a session's worth of missing opens shows up
    # there as a plausible figure and here as a symbol that sold shares it
    # never bought -- which is the shape the 2026-12-20 defect took.
    drift = {
        symbol: (net, positions.get(symbol, 0))
        for symbol, net in sorted(net_shares(executions, cfg.book).items())
        if net != positions.get(symbol, 0)
    }
    drifted = ", ".join(f"{s} {n}/{h}" for s, (n, h) in drift.items())
    if drift:
        print(f"  replayed net shares that do not match the holding (net, held): {drifted}")
    print(f"  cash   {before_cash[0] if before_cash else '?':>18} -> {cash}")
    print(f"  book   {before}")
    print(f"  broker {account}")
    if peers:
        # Printed separately rather than folded into one figure: a number
        # matching no database on the box is unactionable.
        print(f"  peers  {peers}")
        print(f"  this arm's share {positions}")
    if cash < 0:
        # Cash is replayed, not adjusted, so a negative is not a book that
        # overspent -- it is a wrong allocation or a wrong execution set,
        # and neither is something `--apply` should be offered for.
        print(
            f"replayed cash is negative ({cash}); the allocation or the execution source "
            "is wrong, and a negative uninvested balance is not a recoverable book",
            file=sys.stderr,
        )
        return 1
    print()
    rows = []
    marked = 0
    for symbol, quantity in sorted(positions.items()):
        price, opened, entry_ref = prices.get(symbol, (None, None, None))
        if price is None:
            print(f"  {symbol}: held but no BUY execution found; cannot price it", file=sys.stderr)
            return 1
        invalidation = invalidation_for(cfg.book, symbol, price, cfg)
        if invalidation is None:
            # Only reachable for a book whose stop comes from the signals
            # service, which is also the only book that reads the column:
            # `decide.position_exits` skips the stop check when it is NULL,
            # while `quant.exits` recomputes its floor from `entry_price`
            # every run and never reads it at all.
            print(f"  {symbol}: the signals service has no invalidation level for it; "
                  "this position will be written with no stop and cannot be stopped out")
        mark = ""
        if entry_ref in at_limit:
            mark = "  [limit]"
            marked += 1
        rows.append((symbol, quantity, str(price), None if invalidation is None else str(invalidation), opened))
        print(f"  {symbol:6} {quantity:>4} @ {price:>9}  opened {opened[:10]}"
              f"  invalidation {invalidation}{mark}")
    if marked:
        derived = " and the stop derived from it" if cfg.book == "quant" else ""
        print(f"\n  [limit] {marked} position(s) priced from a recorded limit rather than a "
              f"fill. The price is a worst case{derived}, and `run.py` records commission 0 "
              "on those rows -- so they overstate the entry and understate the cost at once.")

    if not args.apply:
        print("\ndry run; pass --apply to write")
        return 0

    # A replay whose shares do not add up is a cash figure wrong by their
    # notional. Overridable rather than fatal, because a position older
    # than the `fills` table drifts by construction.
    if drift and not args.accept_drift:
        print(
            f"refusing to write: the replayed shares do not match the holding "
            f"(net, held): {drifted}. The cash above is wrong by those shares unless they "
            "predate this book's fills table; correct the rows, or pass --accept-drift",
            file=sys.stderr,
        )
        return 1

    backup = f"{cfg.db_path}.bak-before-rebuild"
    shutil.copy2(cfg.db_path, backup)
    print(f"\nbackup {backup}")
    conn.execute("delete from positions")
    conn.executemany(
        "insert into positions(symbol,quantity,entry_price,invalidation_level,opened_at)"
        " values(?,?,?,?,?)", rows,
    )
    # Left stale, a row the broker still disagrees with would be settled into
    # the new cash figure a second time by the next run.
    for ref, (_symbol, side, _qty, _price, source, _comm, entry) in (
        store.recorded_fills(conn).items()
    ):
        fill = executions.get(ref)
        if fill is None or source == "simulated":
            continue
        realized = None
        if side == "SELL" and entry is not None:
            realized = (fill.price - Decimal(entry)) * fill.quantity - fill.commission
        store.correct_fill(conn, store.FillCorrection(
            ref, int(fill.quantity), fill.price, fill.commission,
            "broker" if ref in reported else source, realized,
        ))
    conn.execute("insert into state(key,value) values('uninvested',?)"
                 " on conflict(key) do update set value=excluded.value", (str(cash),))
    conn.commit()

    after = {s: q for s, q in conn.execute("select symbol,quantity from positions")}
    print(f"  book now {after}")
    print(f"  reconciles: {after == positions}")
    return 0 if after == positions else 1


if __name__ == "__main__":
    sys.exit(main())
