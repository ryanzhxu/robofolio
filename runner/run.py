"""Orchestration: the one module allowed to import every other one.

A run is a short-lived process that does nine things in a fixed order, and
can stop at any of them:

1. halt flag set            -> halted   (nothing else is read; fail closed)
2. not a US trading day     -> skipped
3. gateway not authenticated-> degraded (do not log in; that is IBeam's job)
4. live only: the account the gateway reports is not the configured one
                            -> halted
5. live only: broker positions disagree with the believed book
                            -> halted
6. screen, assess held u screened, resolve a price per symbol. A day that
   could not have acted at all -- zero screener candidates, or not one
   recognised assessment -- is `degraded`, not `ok`
7. equity -> high-water mark -> drawdown. A breach trips the halt *first*,
   then best-effort flattens, then stops.
8. per action: re-check the halt flag, place (live) or simulate (dry-run)
9. every decision is written to the decisions table

The ordering in step 7 is load-bearing: the halt is persisted before any
flattening is attempted, so a broker error or a crash mid-flatten still
leaves the strategy halted.

Everything this run reaches outside the process arrives through `Deps`, a
dataclass of callables -- including the clock and the logger -- so the whole
orchestration is testable with no network and no real time.

Three fail-closed rules run through all of it. First, any failure to
determine equity (a missing price for a held symbol, a zero high-water
mark) ends the run without trading: the kill switch's only input is that
number, and trading while unable to compute it is the one failure the
design calls unacceptable. Second, dry-run cannot reach the order endpoint
at all -- the live branch is the only caller of `deps.place_order`, and it
is guarded by `cfg.dry_run`.

Third, the strategy never spends cash it does not hold. The allocation is
10,000 inside an account holding roughly a hundred times that, and nothing
in IBKR enforces the difference, so it is enforced here twice over: opens
are sized against settled cash only -- a close decided today never funds a
buy today, because a DAY limit sell priced off yesterday's close often does
not fill -- and the finished book is checked for negative uninvested cash
before it is persisted, which halts rather than carrying an overspend
forward invisibly.

Fill quantities differ by mode, deliberately. The gateway's order response
carries no fill information, so `OrderResult.filled_quantity` is 0 meaning
"unknown at submission", not "confirmed zero". In live mode the broker is
authoritative: after the run's orders are placed, `live_positions` is
re-read and the book takes its quantities from that. When the broker
reports nothing at all -- which is also what a wrong field name in that
response would look like -- the submitted quantity stands and the
discrepancy is logged loudly, because an empty read must never be mistaken
for "every position closed". In dry-run the limit price is assumed to fill
in full, which is optimistic and must be stated alongside any dry-run
result.
"""

import datetime
import os
import sqlite3
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Callable

from runner import (
    book,
    broker,
    calendar,
    decide,
    finnhub,
    killswitch,
    monitor,
    nearsupport,
    signals,
    store,
    universe,
)
from runner.bars import Bar
from runner.book import Book, Position
from runner.config import Config, load_config

# Retained only for the live contract check in contract/. The strategy no
# longer screens: `limit` makes the service slice its universe *before*
# fetching, so no request can see more than ~20 names, and the screen ranks
# on fundamentals rather than proximity to support. Candidates now come from
# runner/universe.py. See that module for the measurements behind this.
SCREEN_UNIVERSE = "SP500"
SCREEN_LIMIT = 20

# Paper fills are recorded without commission: the submission response does
# not report one, and inventing a number would make the book wrong in a way
# that looks precise. Flagged with the optimistic-fill caveat.
COMMISSION = Decimal("0")

# Symbol column used for rows that describe the run rather than a position.
_RUN_SCOPE = "*"

_CLEAN_STATUSES = ("ok", "skipped")


def _stdout_log(message: str) -> None:
    print(f"{calendar.now_et().isoformat(timespec='seconds')} {message}", flush=True)


@dataclass(frozen=True)
class Deps:
    """Everything the run reaches outside its own process.

    Only `log` and `now` have defaults. The outward calls are deliberately
    required: a default would let a future field quietly do the wrong thing
    in production wiring.
    """

    conn: sqlite3.Connection
    authenticated: Callable[[], bool]
    accounts: Callable[[], list[str]]
    live_positions: Callable[[], dict[str, int]]
    fills: Callable[[], list[broker.Trade]]
    screen: Callable[[], list[str]]
    entry: Callable[[str], signals.EntrySignal]
    quote: Callable[[str], Decimal | None]
    live_quote: Callable[[str], Decimal | None]
    place_order: Callable[[str, str, int, Decimal, str], broker.OrderResult]
    # The quant book's input, and the only optional outward call. It is
    # optional because the signal book never loads bars and the quant
    # book never screens; `runner/runquant.py` supplies this one and
    # replaces `screen` and `entry` with stubs that raise.
    #
    # `Bar` is imported by name rather than reached through the module,
    # and that is load-bearing rather than style. In `x: ann = value`
    # CPython assigns `x` *before* evaluating `ann`, so a field named
    # `bars` annotated with `bars.Bar` resolves `bars` to this field's
    # own `None` default and raises at import. Python 3.12 -- which CI
    # and both Oracle boxes run -- evaluates annotations eagerly and
    # fails; 3.14+ defers them under PEP 649 and does not, so a laptop
    # on a newer interpreter will not reproduce it.
    bars: Callable[[str], tuple[list[Bar], str]] | None = None
    log: Callable[[str], None] = _stdout_log
    now: Callable[[], datetime.datetime] = calendar.now_et
    sleep: Callable[[float], Any] = time.sleep


@dataclass(frozen=True)
class RunOutcome:
    status: str  # "ok" | "skipped" | "halted" | "degraded"
    actions_taken: int
    detail: str


def order_ref(run_date: datetime.date, symbol: str, side: str, book: str) -> str:
    """The client-side order id. Stable for a (date, symbol, side, book), so a
    re-run on the same day cannot place the same order twice. When the book is
    named, it is included to allow multiple arms to trade the same symbol on the
    same day without collision."""
    if book:
        return f"{run_date.isoformat()}-{book}-{symbol}-{side}"
    return f"{run_date.isoformat()}-{symbol}-{side}"


def resolve_run_date() -> datetime.date:
    """Today in New York -- never `date.today()`, which on a UTC box is the
    wrong trading day for the last five hours of every evening."""
    return calendar.now_et().date()


def load_book(conn: sqlite3.Connection, cfg: Config) -> Book:
    """Rebuild the book from the store's primitive rows.

    `store` knows nothing about `book.Position`, which keeps it free of a
    circular import; this module owns the conversion in both directions.
    """
    positions = tuple(
        Position(
            symbol=symbol,
            quantity=int(quantity),
            entry_price=Decimal(entry_price),
            invalidation_level=None if invalidation is None else Decimal(invalidation),
            opened_at=opened_at,
        )
        for symbol, quantity, entry_price, invalidation, opened_at in store.load_positions(conn)
    )
    stored_cash = store.get_state(conn, store.UNINVESTED_KEY)
    if stored_cash is None and positions:
        # Absent state is not a fresh start. Defaulting to the full
        # allocation here would hand the strategy a second allocation's
        # worth of buying power on top of the stock it already holds, and
        # ratchet the high-water mark to an equity that never existed.
        raise RuntimeError(
            f"the {store.UNINVESTED_KEY!r} state row is missing while "
            f"{len(positions)} position(s) are stored; refusing to assume the "
            "full allocation is uninvested. Restore the cash figure before running"
        )
    uninvested = Decimal(stored_cash) if stored_cash is not None else cfg.allocation_usd
    return Book(uninvested=uninvested, positions=positions)


def save_book(conn: sqlite3.Connection, bk: Book) -> None:
    """Persist cash and positions together. `store.save_book` is one
    transaction, so a death mid-write leaves the previous book intact
    rather than new positions beside the old, pre-trade cash figure."""
    store.save_book(conn, _position_rows(bk), str(bk.uninvested))


def _position_rows(bk: Book) -> list[tuple]:
    return [
        (
            p.symbol,
            p.quantity,
            str(p.entry_price),
            None if p.invalidation_level is None else str(p.invalidation_level),
            p.opened_at,
        )
        for p in bk.positions
    ]


def execute(deps: Deps, cfg: Config, today: datetime.date) -> RunOutcome:
    """One day's run. Never raises: an unanticipated failure is a degraded
    run, which by construction has placed no order -- every order lives
    inside `_place_actions`, which handles its own failures."""
    try:
        outcome = _execute(deps, cfg, today)
    except Exception as exc:
        detail = f"unhandled error: {exc!r}"
        deps.log(f"run ended without completing: {detail}")
        _record(deps, today, _RUN_SCOPE, "", "error", detail)
        outcome = RunOutcome("degraded", 0, detail)
    _record_run_outcome(deps, today, outcome)
    return outcome


def _execute(deps: Deps, cfg: Config, today: datetime.date) -> RunOutcome:
    mode = "dry-run" if cfg.dry_run else "live"
    deps.log(f"run {today.isoformat()} starting in {mode} mode")

    # 1. The halt flag. Read before anything else, and `is_halted` reports
    #    unreadable state as halted, so a corrupt database stops the run
    #    rather than reading as a fresh start.
    if killswitch.is_halted(deps.conn):
        return _stop(deps, today, "halted", "halt flag is set; only a human clears it")

    # 2. Weekends and US market holidays.
    if not calendar.is_trading_day(today):
        return _stop(deps, today, "skipped", "not a US trading day")

    # 3. The session. Never log in; a dead session means skip the run.
    if not _safely(deps, "auth status check", deps.authenticated, False):
        return _stop(deps, today, "degraded", "gateway session is not authenticated")

    bk = load_book(deps.conn, cfg)
    deps.log(f"book: {bk.uninvested} uninvested, holding {book.held_symbols(bk) or 'nothing'}")

    # 4 and 5 are live-only. In dry-run the broker holds nothing by
    # definition, so asserting against it would halt on day two.
    if not cfg.dry_run:
        bk = _settle_late_fills(deps, cfg, bk)
        outcome = _preflight(deps, cfg, bk, today)
        if outcome is not None:
            return outcome

    # 6. Candidates, assessments, and a price per symbol.
    try:
        screened = deps.screen()
    except Exception as exc:
        return _stop(deps, today, "degraded", f"screener unreachable: {exc!r}")
    deps.log(f"screened {len(screened)} candidates: {', '.join(screened) or 'none'}")

    symbols = decide.assess_set(book.held_symbols(bk), screened)
    # The screener's rank, kept so the decision log can show which names
    # the day preferred. The cap and the cash guard bind in `symbols`
    # order, so without this a reader cannot tell a deliberate ranking
    # from an accident of iteration.
    ranks = {symbol: position for position, symbol in enumerate(screened, start=1)}
    entries: dict[str, signals.EntrySignal] = {}
    prices: dict[str, Decimal] = {}
    held_symbols = set(book.held_symbols(bk))
    unreachable: list[str] = []
    blind_held: list[str] = []
    for symbol in symbols:
        try:
            signal = deps.entry(symbol)
        except Exception as exc:
            # A screened symbol is skipped. With a 20-name universe
            # aborting was nearly free; over ~100 names it is not. One
            # flaky symbol would cost the whole day, and the service does
            # return the occasional 500 -- measured on WBA, 2026-11-16.
            # Skipping a candidate costs at most one opportunity;
            # aborting costs every opportunity plus the mark-to-market
            # the kill switch runs on.
            #
            # A *held* symbol used to abort the run on the reasoning that
            # a position whose assessment is unknown cannot be exited
            # correctly. That reasoning does not survive contact with
            # `decide.position_exits`: the stop, the take-profit and the
            # maximum hold read only what is stored on the position plus
            # a live price, and the price comes from Finnhub, not from
            # this service. Aborting therefore blocked exits it did not
            # need to -- for *every* position, not just this one -- and
            # it cost a real exit. It aborted 3 of 12 live sessions
            # (CDNS 18 Nov, IBM 25 Nov, MSFT 30 Nov 2026).
            #
            # So the day degrades to exits-only instead: the exact
            # argument already made for candidates, which applies with
            # more force here. What is genuinely lost is the entry table
            # -- `buy_now` and `add` -- and the `avoid` exit, which is an
            # assessment rather than a property of the position.
            if symbol in held_symbols:
                blind_held.append(symbol)
                # Priced here rather than in a pass after the loop. This
                # book issues ~435 quote calls a session against a
                # 60/minute free tier and its log already carries 42
                # rate-limit responses, so quote order is a budget. A
                # held position's price is worth more than any
                # candidate's -- it is what the kill switch marks the
                # book with, and what its own exits are priced from --
                # and resolving it last put it behind every candidate.
                # Measured: MMC 2026-11-30, 429 by the time its turn
                # came, so the session could not mark the book at all.
                price, source = _resolve_price(deps, symbol)
                if price is not None:
                    prices[symbol] = price
                deps.log(
                    f"{symbol}: held, entry signal unreachable, exits only "
                    f"({exc!r}); price {price} from {source}"
                )
                continue
            unreachable.append(symbol)
            deps.log(f"{symbol}: skipped, entry signal unreachable: {exc!r}")
            continue

        # The service reads its *deepest* support level when asking whether
        # price is near support, so `buy_now` is effectively unreachable.
        # This re-evaluates the service's own rule, with its own thresholds,
        # against the nearest support instead. See runner/nearsupport.py --
        # including why this is a temporary workaround.
        corrected = nearsupport.corrected_assessment(signal, cfg.entry_support_band)
        if corrected is not None:
            deps.log(
                f"{symbol}: corrected {signal.assessment} -> {corrected}; "
                f"{nearsupport.explain(signal)}"
            )
            signal = replace(signal, assessment=corrected)

        entries[symbol] = signal
        price, source = _resolve_price(deps, signal.symbol, signal.current_price)
        if price is not None:
            prices[symbol] = price
        deps.log(f"{symbol}: {signal.assessment}, price {price} from {source}")

    if unreachable:
        deps.log(f"{len(unreachable)} candidate(s) skipped as unreachable: {', '.join(unreachable)}")
    symbols = [s for s in symbols if s in entries]

    # 6a. Could this day have acted at all? Both clients tolerate a
    #     response that changed shape -- `fetch_screen` returns [] for an
    #     unrecognised body and `fetch_entry` yields assessment "" -- which
    #     is right at the parsing layer but, left alone here, produces a
    #     green success ping every day while the strategy is structurally
    #     incapable of acting. That is the one silent-failure mode the
    #     dead-man's switch cannot see, because the runner is running.
    #
    #     A day where every symbol returns a *valid* assessment that
    #     happens not to act is a normal quiet day and stays `ok`.
    signal_health = _signal_health(screened, [entries[s].assessment for s in symbols])
    if signal_health is not None:
        deps.log(f"SIGNALS UNUSABLE: {signal_health}")
    if blind_held:
        # Downgrades the day to `degraded` without stopping it. A session
        # that could exit but not enter is not a success, and the monitor
        # has to see the difference.
        #
        # Appended rather than assigned: an empty screen and a blind held
        # position are independently true, and the digest reads this
        # string. Overwriting would have hidden whichever came second.
        exits_only = (
            f"entry signal unreachable for held {', '.join(blind_held)}; "
            "exits only, nothing opened"
        )
        deps.log(f"EXITS ONLY: {exits_only}")
        signal_health = (
            exits_only if signal_health is None else f"{signal_health}; also {exits_only}"
        )

    # 7. Equity, high-water mark, drawdown. Any failure here means the kill
    #    switch has no input, so the run stops without trading.
    try:
        equity = book.equity(bk, prices)
        high_water_mark = killswitch.update_high_water_mark(deps.conn, equity)
        breached = killswitch.should_halt(equity, high_water_mark, cfg.drawdown_limit)
    except Exception as exc:
        return _stop(
            deps,
            today,
            "degraded",
            f"strategy equity could not be determined, refusing to trade: {exc!r}",
        )
    deps.log(f"equity {equity}, high-water mark {high_water_mark}")
    _safely(
        deps,
        "recording the run's mark",
        lambda: store.log_run_mark(
            deps.conn, today.isoformat(), equity, high_water_mark,
            bk.uninvested, len(bk.positions),
        ),
        None,
    )

    if breached:
        reason = (
            f"drawdown {killswitch.drawdown(equity, high_water_mark)} reached the "
            f"{cfg.drawdown_limit} limit (equity {equity}, high-water mark {high_water_mark})"
        )
        killswitch.trip(deps.conn, reason)  # persisted before anything is attempted
        deps.log(f"KILL SWITCH TRIPPED: {reason}")
        _record(deps, today, _RUN_SCOPE, "", "halted", reason)
        flattened = _safely(
            deps,
            "flattening open positions",
            lambda: _flatten(deps, cfg, bk, prices, today),
            0,
        )
        return RunOutcome("halted", flattened, reason)

    # 8. Decide, then place. Decisions are made against a projection of the
    #    book so "already held" holds within one run;
    #    the real book only moves on a fill.
    actions = _decide_all(deps, cfg, bk, entries, prices, symbols, ranks, today, blind_held)
    if blind_held:
        # Exits ran above; entries are dropped. A candidate's own signal
        # is fine, so this is not a data problem with the candidate -- it
        # is a refusal to take on new risk on a day the book cannot see
        # one of the positions it already holds. The blind name may also
        # be due an `avoid` exit that would have freed a slot and cash,
        # and opening against a cap computed without it would spend an
        # allocation the book might not have. Same posture `runquant`
        # takes on a thin cross-section.
        dropped = [a.symbol for a in actions if a.kind == "open"]
        if dropped:
            deps.log(f"exits only; {len(dropped)} open(s) dropped: {', '.join(dropped)}")
        actions = [a for a in actions if a.kind == "close"]
    stops = {symbol: signal.invalidation_level for symbol, signal in entries.items()}
    labels = {symbol: signal.assessment for symbol, signal in entries.items()}
    for symbol in blind_held:
        labels.setdefault(symbol, "signal unreachable")
    return _place_actions(
        deps, cfg, bk, stops, labels, actions, today, signal_health, prices
    )


def _signal_health(screened: list[str], assessments: list[str]) -> str | None:
    """Why today's signals were unusable, or None if they were usable.

    Checked after the entries are fetched rather than before, so the kill
    switch still gets its equity reading and a held position is still
    marked to market on a day the screener has gone quiet.
    """
    if not screened:
        return (
            "the screener returned zero candidates, so no new position could be "
            "considered today; this universe returns exactly 20 names, so an empty "
            "result means the /screen/opportunities response changed shape"
        )
    if not any(a in signals.KNOWN_ASSESSMENTS for a in assessments):
        return (
            f"not one of the {len(assessments)} assessed symbol(s) returned a "
            "recognised entry assessment, so no decision was possible; check the "
            "/entry response's entry_assessment field"
        )
    return None


def _peer_positions(paths: Iterable[str]) -> tuple[dict[str, int], str | None]:
    """Every box-mate arm's holdings, summed, and the one book that failed.

    Read one peer at a time, rather than handing the whole list to
    `store.peer_positions` in one call, so a failure can name the path
    that failed -- `sqlite3.Error`'s own message does not carry it, and
    with several peers a human cannot otherwise tell which book is
    corrupt.

    The failure is returned rather than raised because the two callers owe
    it different answers: `_preflight` halts on an unreadable peer, while
    `_confirm_fills` is already past the orders and can only report it.
    """
    peers: dict[str, int] = {}
    for path in paths:
        try:
            found = store.peer_positions([path])
        except sqlite3.Error as exc:
            return peers, f"could not read peer book at {path!r}: {exc!r}"
        for symbol, quantity in found.items():
            peers[symbol] = peers.get(symbol, 0) + quantity
    return peers, None


def _settle_late_fills(deps: Deps, cfg: Config, bk: Book) -> Book:
    """Settle against the broker, asking again while the answer looks short.

    On 2026-12-30 the one call here came back without two sales the broker
    listed when asked again later that day. Nothing failed and nothing was
    logged; the book simply stayed wrong and the run halted. So one reply
    is not trusted: ask again until there are executions and the book
    agrees with the broker, or the budget runs out and `_preflight` halts.
    """
    for attempt in range(_SETTLE_ATTEMPTS):
        if attempt:
            deps.sleep(_EXECUTION_POLL_WAIT_SECONDS)
        executions = broker.fills_by_ref(
            _safely(deps, "broker executions before reconciling", deps.fills, [])
        )
        bk = _apply_executions(deps, bk, executions)
        if executions and _agrees_with_broker(deps, cfg, bk):
            return bk
        deps.log(
            f"settling, attempt {attempt + 1} of {_SETTLE_ATTEMPTS}: the broker reports "
            f"{len(executions)} order(s) with executions"
        )
    return bk


def _believed_positions(bk: Book, peers: dict[str, int]) -> dict[str, int]:
    believed = {p.symbol: p.quantity for p in bk.positions}
    for symbol, quantity in peers.items():
        believed[symbol] = believed.get(symbol, 0) + quantity
    return believed


def _agrees_with_broker(deps: Deps, cfg: Config, bk: Book) -> bool:
    """The comparison `_preflight` halts on, asked without halting."""
    live = _safely(deps, "broker positions while settling", deps.live_positions, None)
    peers, unreadable = _peer_positions(cfg.peer_db_paths)
    if live is None or unreadable is not None:
        return False
    return {s: q for s, q in live.items() if q != 0} == _believed_positions(bk, peers)


def _apply_executions(deps: Deps, bk: Book, executions: dict[str, broker.Fill]) -> Book:
    """Book what filled after an earlier run stopped looking.

    A DAY limit order can fill at any point in the session, and the run
    that placed it is long gone. On 2026-12-24 two closes filled 43 and 49
    seconds after polling ended: the book kept the shares, never saw the
    cash, and halted on reconciliation every day afterwards, because
    nothing ever asked the broker about those orders again.

    So ask, before reconciling. A row whose quantity the broker disagrees
    with, or that was priced at its limit for want of an execution, is
    replaced by the execution, and the book moves by the *difference* from
    what that row already booked. Rewriting the row is what makes this safe
    to repeat, so row and book are saved in one transaction.

    This cannot hide a real mismatch. Only this arm's own refs count, a
    correction the book cannot absorb is refused, and `_preflight` still
    compares the result with the broker's positions.
    """
    recorded = store.recorded_fills(deps.conn)
    corrections = []
    for ref, fill in sorted(executions.items()):
        if ref not in recorded:
            continue
        symbol, side, quantity, price, source, commission, entry = recorded[ref]
        late = int(fill.quantity) - quantity
        if source == "simulated" or (late == 0 and source != "limit_fallback"):
            continue
        paid = fill.commission or Decimal(commission or 0)
        sign = 1 if side == "SELL" else -1
        cash = (sign * fill.quantity * fill.price - paid) - (
            sign * quantity * Decimal(price or 0) - Decimal(commission or 0)
        )
        held = next((p for p in bk.positions if p.symbol == symbol), None)
        remaining = (0 if held is None else held.quantity) - sign * late
        if remaining < 0 or (late and held is None):
            deps.log(
                f"{symbol}: cannot settle {ref}, the broker filled {fill.quantity} against "
                f"{quantity} booked but the book holds {0 if held is None else held.quantity}"
            )
            continue
        if held is not None:
            # The entry price is this order's only if it bought the whole
            # position; otherwise it belongs to more than one order.
            whole = side == "BUY" and held.quantity == quantity
            moved = replace(
                held, quantity=remaining, entry_price=fill.price if whole else held.entry_price
            )
            bk = replace(bk, positions=tuple(
                moved if p is held else p for p in bk.positions if p is not held or remaining
            ))
        bk = replace(bk, uninvested=bk.uninvested + cash)
        realized = None
        if side == "SELL" and entry is not None:
            realized = (fill.price - Decimal(entry)) * fill.quantity - paid
        corrections.append(store.FillCorrection(
            ref, int(fill.quantity), fill.price, paid, "broker", realized
        ))
        deps.log(
            f"{symbol}: settled {ref}, booked {quantity} @ {price}, "
            f"broker {fill.quantity} @ {fill.price}; cash {cash:+}"
        )
    if corrections:
        store.save_settlement(
            deps.conn, corrections, _position_rows(bk), str(bk.uninvested)
        )
    return bk


def _preflight(deps: Deps, cfg: Config, bk: Book, today: datetime.date) -> RunOutcome | None:
    """Live-mode config assertion, account assertion and reconciliation.

    No condition here trips the sticky halt flag, because none of them heal
    on their own: the next run re-reads the same config, the same accounts
    and the same broker positions and halts again. They are logged and
    reported as `halted`, so the monitor raises them, and a human fixes the
    cause rather than also having to clear a flag.
    """
    # Order refs are derived from the arm's name, so two arms sharing an
    # empty one emit byte-identical cOIDs and `broker.fills_by_ref`
    # attributes each arm's executions to the other -- writing one arm's
    # price, quantity and commission into the other's book, which no later
    # check can untangle. `supervise.check_config` reports this too, but
    # the supervisor cannot halt, cannot write, its cron line discards its
    # exit code, and its first pass is 10:40 -- after both arms have run.
    # Reporting is not enough for a misconfiguration that corrupts cost
    # data on the first day.
    if cfg.peer_db_paths and not cfg.book:
        return _stop(
            deps,
            today,
            "halted",
            "ROBOFOLIO_PEER_DB_PATHS is set but ROBOFOLIO_BOOK is empty; arms "
            "without a name emit byte-identical order refs and cross-attribute "
            "each other's fills",
        )

    accounts = deps.accounts()
    if accounts != [cfg.account_id]:
        return _stop(
            deps,
            today,
            "halted",
            f"account assertion failed: gateway reports {accounts}, configured for {cfg.account_id!r}",
        )

    reported = {s: q for s, q in deps.live_positions().items() if q != 0}
    own = {p.symbol: p.quantity for p in bk.positions}
    # The broker reports one quantity per symbol for the whole account, so
    # with more than one arm sharing it the believed side is this arm's book
    # summed with every peer's. A peer that has never run contributes
    # nothing (see store.peer_positions); a peer book that cannot be read at
    # all becomes a halt here rather than an exception escaping -- a
    # traceback out of preflight kills the run before the kill switch has
    # marked the book to market, which is strictly worse than halting.
    peers, unreadable = _peer_positions(cfg.peer_db_paths)
    if unreadable is not None:
        return _stop(deps, today, "halted", unreadable)
    if reported != _believed_positions(bk, peers):
        return _stop(
            deps,
            today,
            "halted",
            f"position reconciliation failed: broker holds {reported}, "
            f"this arm believes {own}, its peers believe {peers}",
        )
    return None


def _resolve_price(
    deps: Deps, symbol: str, fallback: Decimal | None = None
) -> tuple[Decimal | None, str]:
    """Price for a decision, and which source it came from.

    Order: Finnhub, then an IBKR quote, then `/entry.current_price`.

    Takes a bare symbol rather than an `EntrySignal` because a held name
    whose signal is unreachable still needs a price -- for its own exits
    and for the mark-to-market the kill switch runs on -- and by
    definition has no signal to read `current_price` off. `fallback`
    carries that field when there is one.

    Finnhub leads because it is the only source measured to be live during
    trading. Mid-session on 2026-11-13: the signal box's IBKR snapshot
    returned no price fields at all, the quant box's was flagged `DPB`
    (delayed ~15 minutes), and Finnhub was 0.1-0.6 minutes old with prices
    moving. IBKR serves the last close when the market is shut and withholds
    live quotes during it -- the signature of no real-time subscription --
    so the venue we execute at cannot tell us where the market is.

    Pricing limits at one venue off another venue's quote is a genuine
    compromise. The alternative on the signal box is yesterday's close,
    which is worse: the design predicted limits derived from it would "sit
    away from the market and simply not fill", and every run so far did
    exactly that.

    IBKR stays second rather than being dropped -- it is the execution
    venue, so when it has a price that price is the most relevant one, and
    a 15-minute-old quote still beats a day-old close.

    Which source was used is logged per symbol, so a day where nothing
    filled is explainable.
    """
    live = _safely(
        deps, f"finnhub quote for {symbol}", lambda: deps.live_quote(symbol), None
    )
    if live is not None:
        return live, "finnhub"
    quoted = _safely(deps, f"ibkr quote for {symbol}", lambda: deps.quote(symbol), None)
    if quoted is not None:
        return quoted, "ibkr_quote"
    if fallback is not None:
        return fallback, "entry_current_price"
    return None, "no price available"


def _rank_label(symbol: str, ranks: dict[str, int]) -> str:
    """How today's screen ranked `symbol`, for the decision log.

    There are more candidates than the cash can buy, so
    a log that does not say which names were preferred cannot be used to
    reconstruct why a day opened what it opened -- and reconstructable
    decisions are the experiment's actual output.
    """
    rank = ranks.get(symbol)
    if rank is None:
        return "held, not in today's screen"
    return f"screen rank {rank}/{len(ranks)}"


def _decide_all(
    deps: Deps,
    cfg: Config,
    bk: Book,
    entries: dict[str, signals.EntrySignal],
    prices: dict[str, Decimal],
    symbols: list[str],
    ranks: dict[str, int],
    today: datetime.date,
    blind_held: list[str] = (),
) -> list[decide.Action]:
    """Every decision for the day, logged, in `assess_set` order.

    That order is the screener's ranking, and it is the order the cap and
    the cash guard bind in -- so it is what decides which opens get taken
    on a day with more candidates than capacity. Each decision records the
    rank it was considered at.

    Two separate things are carried forward, and keeping them separate is
    the point.

    `projected` carries each accepted decision so the next symbol sees the
    holdings this run would create. It is never
    persisted -- the book itself only changes on a fill.

    `available` is cash **actually on hand**: `bk.uninvested` decremented by
    the opens accepted so far, and nothing else. In particular a close
    decided today does not credit its proceeds, because these are DAY limit
    orders priced off the last daily close and the design says they will
    "frequently sit away from the market and simply not fill". Funding a buy
    from a sell that never fills spends money the strategy does not have,
    which means borrowing the account's unallocated ~990,000 -- trading
    beyond the allocation, the failure the design says voids the experiment.

    There is no limit on how many positions a book holds, so this is the
    only thing that stops buying: an open is cut to what `available` covers,
    and dropped when under half the usual size is left.
    """
    projected = bk
    available = bk.uninvested
    actions: list[decide.Action] = []
    opened_at = deps.now().isoformat(timespec="seconds")

    # Held names with no assessment, first and exits-only. First because
    # an exit must never queue behind an entry; exits-only because
    # `position_exits` is precisely the part of the decision that does
    # not need the signals service. No cash guard applies -- a close
    # spends nothing, and its proceeds are deliberately not credited to
    # this run.
    for symbol in blind_held:
        position = next((p for p in bk.positions if p.symbol == symbol), None)
        price = prices.get(symbol)
        if position is None or price is None:
            continue
        action = decide.position_exits(position, cfg, price, today)
        if action is None:
            deps.log(f"{symbol}: no exit due, held with no assessment")
            _record(deps, today, symbol, "", "none", "held, no assessment, no exit due")
            continue
        _record(deps, today, symbol, "", action.kind, f"exits only: {action.reason}")
        actions.append(action)

    for symbol in symbols:
        signal = entries[symbol]
        action = decide.decide(signal, projected, cfg, prices.get(symbol), today)
        if action.kind == "open":
            cost = action.limit_price * action.quantity
            # What is left buys a smaller position rather than nothing, while
            # it is at least half the usual size: below that the $1.00
            # commission minimum starts to outweigh the trade. 1% is kept
            # back for that commission, because a book that ends below zero
            # cash trips the kill switch.
            affordable = decide.size_position(
                available * Decimal("0.99"), action.limit_price
            )
            if cost > available >= cfg.per_position_usd / 2 and affordable:
                action = replace(action, quantity=affordable)
                cost = action.limit_price * affordable
            if cost > available:
                reason = (
                    f"insufficient uninvested allocation: {cost} needed, "
                    f"{available} available in settled cash"
                )
                deps.log(f"{symbol}: open dropped, {reason}")
                action = decide.Action(symbol, "none", 0, None, reason)
            else:
                available -= cost
        detail = f"{_rank_label(symbol, ranks)}: {action.reason}"
        _record(deps, today, symbol, signal.assessment, action.kind, detail)
        if action.kind == "none":
            continue
        deps.log(f"{symbol}: {action.kind} {action.quantity} @ {action.limit_price} -- {detail}")
        projected = _apply_fill(projected, action, action.quantity, signal.invalidation_level, opened_at)
        actions.append(action)
    return actions


def _apply_fill(
    bk: Book,
    action: decide.Action,
    quantity: int,
    invalidation_level: Decimal | None,
    opened_at: str,
    price: Decimal | None = None,
    commission: Decimal = COMMISSION,
) -> Book:
    """Move the book by a fill of `quantity`.

    `price` is what the broker says was paid. It defaults to the action's
    limit only because dry-run has no broker to ask -- and that default is
    optimistic twice over, since a limit is a worst case and a simulated
    fill pays no commission. Live callers pass both.
    """
    if quantity <= 0:
        return bk
    paid = action.limit_price if price is None else price
    if action.kind == "open":
        return book.apply_buy(
            bk, action.symbol, quantity, paid, commission, invalidation_level, opened_at
        )
    return book.apply_sell(bk, action.symbol, quantity, paid, commission)


def _place_actions(
    deps: Deps,
    cfg: Config,
    bk: Book,
    stops: dict[str, Decimal | None],
    labels: dict[str, str],
    actions: list[decide.Action],
    today: datetime.date,
    signal_health: str | None,
    quotes: Mapping[str, Decimal] = {},
) -> RunOutcome:
    """Place or simulate every action, then persist the resulting book.

    `signal_health` is a reason the day's signals were unusable, and it
    downgrades an otherwise clean run to `degraded` -- a day the strategy
    could not have acted on must not report success to the monitor.

    `stops` and `labels` replace the `EntrySignal` this used to take.
    Only two fields were ever read off it -- `invalidation_level`, to
    record on the position, and `assessment`, as the decision log's
    reason column -- so they are passed as plain per-symbol maps.

    That is what lets a second strategy reuse this function, which
    matters more than the tidiness: the fill accounting below took three
    separate bug fixes to get right (stale snapshots, execution-versus-
    snapshot authority, and the close-side fallback) and must not be
    reimplemented next to it.

    `labels` is whatever the strategy wants recorded as the reason --
    the signals service's assessment for the signal book, the
    cross-sectional rank for the quant one.
    """
    opened_at = deps.now().isoformat(timespec="seconds")
    submitted: list[tuple[decide.Action, str]] = []
    held_before = {p.symbol: p.quantity for p in bk.positions}
    provisional: dict[str, int] = {}
    taken = 0
    errors: list[str] = []
    halted_mid_run = False

    for action in actions:
        # The kill switch is re-checked before *every* order, not once per
        # run: a halt arriving mid-run must stop the rest of it.
        if killswitch.is_halted(deps.conn):
            halted_mid_run = True
            deps.log("halt flag set mid-run; placing no further orders")
            break

        side = "BUY" if action.kind == "open" else "SELL"
        ref = order_ref(today, action.symbol, side, cfg.book)

        if cfg.dry_run:
            _record_fill(
                deps, today, action, side, ref, quotes.get(action.symbol),
                action.limit_price, "simulated", action.quantity, Decimal(0), bk,
            )
            bk = _apply_fill(bk, action, action.quantity, stops.get(action.symbol), opened_at)
            taken += 1
            detail = f"simulated {side} {action.quantity} @ {action.limit_price} (ref {ref})"
            deps.log(f"{action.symbol}: {detail}")
            _record(deps, today, action.symbol, labels.get(action.symbol, ""), f"{action.kind}:simulated", detail)
            continue

        try:
            result = deps.place_order(
                action.symbol, side, action.quantity, action.limit_price, ref
            )
        except Exception as exc:
            errors.append(f"{action.symbol}: order failed ({exc!r})")
            deps.log(f"{action.symbol}: order failed, book unchanged: {exc!r}")
            _record(deps, today, action.symbol, labels.get(action.symbol, ""), "order_failed", repr(exc))
            continue

        if not result.submitted:
            errors.append(f"{action.symbol}: order not submitted ({result.message})")
            deps.log(f"{action.symbol}: order not submitted, book unchanged: {result.message}")
            _record(deps, today, action.symbol, labels.get(action.symbol, ""), "order_rejected", result.message)
            continue

        taken += 1
        submitted.append((action, side))
        # filled_quantity is 0 for every submission the gateway accepts, so
        # treat anything positive as information and the ordered quantity as
        # the provisional estimate until the broker is re-read below.
        provisional[action.symbol] = (
            result.filled_quantity if result.filled_quantity > 0 else action.quantity
        )
        detail = (
            f"{side} {action.quantity} @ {action.limit_price} "
            f"submitted as {result.order_id} (ref {ref})"
        )
        deps.log(f"{action.symbol}: {detail}")
        _record(deps, today, action.symbol, labels.get(action.symbol, ""), f"{action.kind}:submitted", detail)

    if submitted:
        bk = _confirm_fills(
            deps, cfg, bk, stops, submitted, held_before, provisional, opened_at, today,
            quotes,
        )

    # The solvency invariant, checked on the finished book rather than on a
    # projection, because a broker-confirmed quantity can differ from
    # anything decided earlier. Negative uninvested cash means positions
    # were funded from the account's unallocated capital, so the book is
    # halted and *not* persisted -- a negative book carried forward would
    # keep the overspend invisible, and the next run's reconciliation would
    # pass because book and broker agree on the positions.
    if bk.uninvested < 0:
        reason = (
            f"book would carry negative uninvested cash ({bk.uninvested}): positions "
            "funded beyond the strategy's allocation. The book was not persisted; "
            "reconcile against the broker before clearing the halt"
        )
        deps.log(f"KILL SWITCH TRIPPED: {reason}")
        killswitch.trip(deps.conn, reason)
        return _stop(deps, today, "halted", reason, actions_taken=taken)

    save_book(deps.conn, bk)
    deps.log(
        f"book after the run: {bk.uninvested} uninvested, "
        f"holding {book.held_symbols(bk) or 'nothing'}"
    )

    if halted_mid_run:
        return _stop(deps, today, "halted", "halt flag set mid-run", actions_taken=taken)
    reasons = ([signal_health] if signal_health is not None else []) + errors
    if reasons:
        return _stop(deps, today, "degraded", "; ".join(reasons), actions_taken=taken)
    return _stop(deps, today, "ok", f"{taken} action(s) executed", actions_taken=taken)


def _confirm_fills(
    deps: Deps,
    cfg: Config,
    bk: Book,
    stops: dict[str, Decimal | None],
    submitted: list[tuple[decide.Action, str]],
    held_before: dict[str, int],
    provisional: dict[str, int],
    opened_at: str,
    today: datetime.date,
    quotes: Mapping[str, Decimal] = {},
) -> Book:
    """Apply live fills to the book, with the broker as the authority.

    Read once after all of the run's orders are placed, so the book records
    what the broker actually reports rather than what was requested.
    """
    reported = _safely(deps, "broker positions after ordering", deps.live_positions, {})
    if not reported:
        deps.log(
            "broker reported no positions after ordering; recording the submitted "
            "quantities instead. An empty read is not proof the account is flat -- "
            "verify the /portfolio positions response fields."
        )
    # `reported` is the whole account, so a box-mate's shares of the same
    # symbol sit inside it and the before-side has to match that scope.
    # Differencing an account total against this arm's book alone reads a
    # close of 10 beside a peer's 50 as -40, clamps it to "no fill", and
    # leaves the book holding stock it has already sold -- after which both
    # arms halt on the next reconciliation, which is the one thing one book
    # per arm exists to prevent.
    peers, unreadable = _peer_positions(cfg.peer_db_paths)
    if unreadable is not None:
        # The orders are already placed; there is nothing left to halt. The
        # uncorrected difference is the pre-peer behaviour, which leans the
        # safe way on a close -- the position stays and no proceeds are
        # credited -- and the next run halts on reconciliation.
        deps.log(f"{unreadable}; fills are attributed without it")
    account_before = dict(held_before)
    for symbol, quantity in peers.items():
        account_before[symbol] = account_before.get(symbol, 0) + quantity
    executions = _await_executions(deps, [order_ref(today, a.symbol, side, cfg.book) for a, side in submitted])
    for action, side in submitted:
        fill = executions.get(order_ref(today, action.symbol, side, cfg.book))
        quantity = _confirmed_quantity(
            deps, action, reported, account_before.get(action.symbol, 0),
            provisional[action.symbol], fill,
        )
        if fill is None:
            # Falls back to the limit and no commission, which is what the
            # book did for every run before this. Logged because it is a
            # guess: the limit is a worst case, so the book then overstates
            # what was spent, and a real commission goes unrecorded.
            deps.log(
                f"{action.symbol}: no execution found for this order; recording at the "
                f"limit {action.limit_price} with no commission"
            )
            price, commission = None, COMMISSION
        else:
            price, commission = fill.price, fill.commission
            deps.log(
                f"{action.symbol}: filled {fill.quantity} @ {fill.price} "
                f"(limit was {action.limit_price}, commission {fill.commission})"
            )
        _record_fill(
            deps, today, action, side, order_ref(today, action.symbol, side, cfg.book),
            quotes.get(action.symbol), action.limit_price,
            "limit_fallback" if fill is None else "broker",
            quantity,
            commission,
            bk,
            fill_price=action.limit_price if price is None else price,
        )
        try:
            bk = _apply_fill(
                bk,
                action,
                quantity,
                stops.get(action.symbol),
                opened_at,
                price,
                commission,
            )
        except ValueError as exc:
            deps.log(f"{action.symbol}: could not apply fill of {quantity}, book unchanged: {exc!r}")
    return bk


# The trades endpoint does not report an execution the instant the order
# is submitted. Measured in production on 2026-11-17: MSFT was submitted
# and the executions read back in the same second, found nothing, and the
# book fell back to the limit price -- which is exactly the drift that
# reading executions was added to remove. The first budget, about eight
# seconds, covered that lag but not an order that rests before it fills:
# on 2026-12-24 two filled 51 and 57 seconds after the rest. Two minutes is
# nothing to a daily run, and `_settle_late_fills` picks up what it misses.
#
# Five seconds is IBKR's documented pacing for this endpoint. Asking
# faster risks a 429 and a lockout of the whole session.
_EXECUTION_POLL_ATTEMPTS = 25
_EXECUTION_POLL_WAIT_SECONDS = 5.0

# How many times to ask before reconciling. A quiet week, with nothing to
# report, costs the whole budget -- under half a minute, once a day.
_SETTLE_ATTEMPTS = 6


def _await_executions(deps: Deps, refs: list[str]) -> dict[str, broker.Fill]:
    """Executions for `refs`, waiting for the endpoint to catch up.

    Returns as soon as every submitted ref is present, so a fast report
    costs nothing. Gives up after the budget and returns whatever arrived;
    the caller already falls back to the limit price per missing ref and
    says so in the log.

    How long it actually took is logged, because the right wait is not
    known -- it is being measured here rather than assumed, and the log is
    the only place that measurement can come from on an unattended box.
    """
    if not refs:
        return {}
    wanted = set(refs)
    executions: dict[str, broker.Fill] = {}
    for attempt in range(_EXECUTION_POLL_ATTEMPTS):
        executions = broker.fills_by_ref(
            _safely(deps, "broker executions after ordering", deps.fills, [])
        )
        if wanted <= executions.keys():
            if attempt:
                waited = attempt * _EXECUTION_POLL_WAIT_SECONDS
                deps.log(f"executions reported after ~{waited:.0f}s ({len(wanted)} order(s))")
            return executions
        if attempt < _EXECUTION_POLL_ATTEMPTS - 1:
            deps.sleep(_EXECUTION_POLL_WAIT_SECONDS)
    missing = sorted(wanted - executions.keys())
    if missing:
        budget = (_EXECUTION_POLL_ATTEMPTS - 1) * _EXECUTION_POLL_WAIT_SECONDS
        deps.log(
            f"no execution reported within ~{budget:.0f}s for: {', '.join(missing)}; "
            "the book falls back to the limit for those"
        )
    return executions


def _confirmed_quantity(
    deps: Deps,
    action: decide.Action,
    reported: dict[str, int],
    held_before: int,
    provisional: int,
    fill: broker.Fill | None = None,
) -> int:
    """How many shares actually moved, per the broker where it can say.

    `reported` and `held_before` are both **account-wide**: the broker
    reports one quantity per symbol for the whole account, so the
    before-side is this arm's book plus every box-mate arm's, and the
    caller is responsible for summing them. Differencing an account total
    against one arm's book attributes a box-mate's shares to this arm.

    Sources in order of authority:

    1. **The execution.** If the broker reported a fill for this order's
       `cOID`, that is what moved. Nothing outranks it.
    2. **The positions snapshot**, but only when it *supports* a fill.
    3. **The submitted quantity**, when neither of the above can say.

    The third case is the important one, and it reverses what this used to
    do. The old rule was "a non-empty `reported` means a symbol missing
    from it genuinely holds nothing" -- which is false whenever the
    positions endpoint lags the order, because an older holding keeps
    `reported` non-empty while the new ones are still absent.

    That happened in production on 2026-11-19. Four positions were opened,
    MSFT was already held, so `reported` was non-empty and believed; the
    four new symbols were missing from it and were each recorded as a zero
    fill. The book kept 8,335 of cash it no longer had, the broker held
    four positions the book had never heard of, and the next run would
    have halted on reconciliation.

    The `contractDesc` bug used to hide this: `reported` was always empty,
    so this fell through to the provisional quantity and happened to be
    right. Fixing #10 activated the broken branch.

    Which way to lean is decided by one rule: **never overstate cash**.
    That number feeds the settled-cash guard, the one thing standing
    between a 10,000 allocation and the ~1,000,000 sitting in the account,
    so the conservative direction is whichever leaves it lower. That flips
    by side, and getting it backwards for closes is a mistake this
    function made in draft:

    - an **open** that may have filled is recorded as filled. Cash is
      spent, stock is held. If the order really missed, the next
      reconciliation finds a position the broker does not have.
    - a **close** that may have filled is recorded as *not* filled. The
      position stays on the book and no cash appears. Assuming the sale
      went through would credit proceeds that may not exist, which is
      precisely the overstatement this rule exists to prevent.

    Both directions are caught by the next reconciliation. Only one of
    them can overspend in the meantime.
    """
    if fill is not None and fill.quantity is not None:
        settled = max(0, min(int(fill.quantity), action.quantity))
        if settled != action.quantity:
            deps.log(
                f"{action.symbol}: broker executed {fill.quantity} of "
                f"{action.quantity} ordered"
            )
        return settled

    if not reported:
        return provisional

    held_now = reported.get(action.symbol, 0)
    filled = held_now - held_before if action.kind == "open" else held_before - held_now

    if filled <= 0 and action.kind == "open":
        # The snapshot does not show the new holding. It may simply be
        # stale -- an older position keeps `reported` non-empty while a
        # just-opened one is still absent -- so this must not conclude the
        # order failed and hand the cash back.
        deps.log(
            f"{action.symbol}: no execution and the positions snapshot does not "
            f"show the {action.quantity} ordered yet; recording the submitted "
            "quantity, for the next run to reconcile"
        )
        return provisional

    clamped = max(0, min(filled, action.quantity))
    if clamped != filled:
        deps.log(
            f"{action.symbol}: broker reports {held_now} shares, outside the "
            f"{action.quantity} ordered; recording {clamped} and leaving the "
            "difference for the next run to reconcile"
        )
    elif clamped == 0:
        deps.log(f"{action.symbol}: no fill recorded; the broker reports {held_now} shares")
    elif clamped != action.quantity:
        deps.log(f"{action.symbol}: partial fill, {clamped} of {action.quantity}")
    return clamped


def _flatten(
    deps: Deps,
    cfg: Config,
    bk: Book,
    prices: dict[str, Decimal],
    today: datetime.date,
) -> int:
    """Best-effort close of every open position after a halt.

    Called only once the halt is already persisted. Each position is
    attempted independently so one failure does not abandon the rest, and
    no failure here changes the run's outcome.
    """
    closed = 0
    for position in bk.positions:
        price = prices.get(position.symbol)
        if price is None:
            deps.log(f"{position.symbol}: cannot flatten, no price available")
            continue
        action = decide.Action(
            position.symbol, "close", position.quantity, price, "flattening after halt"
        )
        ref = order_ref(today, position.symbol, "SELL", cfg.book)

        if not cfg.dry_run:
            try:
                result = deps.place_order(position.symbol, "SELL", position.quantity, price, ref)
            except Exception as exc:
                deps.log(f"{position.symbol}: flattening order failed: {exc!r}")
                _record(deps, today, position.symbol, "", "flatten_failed", repr(exc))
                continue
            if not result.submitted:
                deps.log(f"{position.symbol}: flattening order not submitted: {result.message}")
                _record(deps, today, position.symbol, "", "flatten_rejected", result.message)
                continue

        bk = _apply_fill(bk, action, position.quantity, None, "")
        closed += 1
        verb = "simulated" if cfg.dry_run else "submitted"
        detail = f"{verb} SELL {position.quantity} @ {price} (ref {ref})"
        deps.log(f"{position.symbol}: flattening, {detail}")
        _record(deps, today, position.symbol, "", "flatten", detail)

    save_book(deps.conn, bk)
    if closed and not cfg.dry_run:
        deps.log(
            "the book now assumes the flattening orders fill at their limit; "
            "confirm against the broker before clearing the halt"
        )
    return closed


def _safely(deps: Deps, label: str, call: Callable[[], Any], fallback: Any) -> Any:
    """Run `call`, and on any failure log it and return `fallback`.

    Only used where the fallback is the safe answer: "not authenticated",
    "no quote", "no broker positions", "nothing flattened".
    """
    try:
        return call()
    except Exception as exc:
        deps.log(f"{label} failed ({exc!r}); continuing as {fallback!r}")
        return fallback


def _record(
    deps: Deps,
    today: datetime.date,
    symbol: str,
    assessment: str,
    action: str,
    detail: str,
) -> None:
    """Append to the decision log. Swallows its own failures: a run must not
    die because it could not write a log row, and the same message has
    already gone to stdout."""
    try:
        store.log_decision(deps.conn, today.isoformat(), symbol, assessment, action, detail)
    except Exception as exc:
        deps.log(f"could not write a decision row for {symbol}: {exc!r}")


def _record_fill(
    deps: Deps,
    today: datetime.date,
    action: decide.Action,
    side: str,
    ref: str,
    quote: Decimal | None,
    limit_price: Decimal | None,
    fill_source: str,
    quantity: int,
    commission: Decimal,
    bk: Book,
    fill_price: Decimal | None = None,
) -> None:
    """Persist one order's quote, limit and fill. Never changes the run.

    Wrapped in `_safely` for the same reason `_ping` is: this is
    observation, and a failed write must not cost an order or a book.

    `bk` must be the book *before* the fill is applied, because a close
    reads its entry price from the position this fill is about to remove.
    Realised P&L is `(exit - entry) * quantity - exit commission`; the
    entry-side commission was already expensed against cash when the
    position opened, so charging it again here would double-count it.
    """
    price = action.limit_price if fill_price is None else fill_price
    entry_price = None
    realized = None
    if action.kind == "close":
        position = next((p for p in bk.positions if p.symbol == action.symbol), None)
        if position is not None and price is not None:
            entry_price = position.entry_price
            realized = (price - position.entry_price) * quantity - commission
    _safely(
        deps,
        f"recording the fill for {action.symbol}",
        lambda: store.log_fill(
            deps.conn, today.isoformat(), action.symbol, side, ref,
            quote, limit_price, price, fill_source, quantity, commission,
            entry_price, realized,
        ),
        None,
    )


def _stop(
    deps: Deps,
    today: datetime.date,
    status: str,
    detail: str,
    actions_taken: int = 0,
) -> RunOutcome:
    deps.log(f"run {status}: {detail}")
    _record(deps, today, _RUN_SCOPE, "", status, detail)
    return RunOutcome(status, actions_taken, detail)


def _wire(conn: sqlite3.Connection, cfg: Config) -> Deps:
    """The production Deps: real HTTP clients against the configured bases."""

    def live_quote(symbol: str) -> Decimal | None:
        return finnhub.quote(symbol, cfg.finnhub_key or "")

    def quote(symbol: str) -> Decimal | None:
        conid = broker.resolve_conid(cfg.gateway_base, symbol)
        if conid is None:
            return None
        return broker.quote(cfg.gateway_base, conid)

    def place_order(
        symbol: str, side: str, quantity: int, limit_price: Decimal, ref: str
    ) -> broker.OrderResult:
        conid = broker.resolve_conid(cfg.gateway_base, symbol)
        if conid is None:
            return broker.OrderResult(False, None, 0, f"no contract id for {symbol}")
        return broker.place_limit_order(
            cfg.gateway_base, cfg.account_id, conid, side, quantity, limit_price, ref
        )

    return Deps(
        conn=conn,
        authenticated=lambda: broker.is_authenticated(cfg.gateway_base),
        accounts=lambda: broker.list_accounts(cfg.gateway_base),
        live_positions=lambda: broker.live_positions(cfg.gateway_base, cfg.account_id),
        fills=lambda: broker.trades(
            cfg.gateway_base, cfg.account_id, days=broker.MAX_TRADE_DAYS
        ),
        screen=lambda: list(universe.UNIVERSE),
        entry=lambda symbol: signals.fetch_entry(cfg.signals_base, symbol),
        quote=quote,
        live_quote=live_quote,
        place_order=place_order,
    )


def _ping(cfg: Config, suffix: str) -> None:
    """Tell the dead-man's switch the run happened. Observation, not
    control: a ping must never raise and never block an exit.

    `monitor.ping` already never raises and already returns False rather
    than an exception, but this still ignores its result -- a failed ping
    must not change what the caller does next.
    """
    monitor.ping(cfg.healthcheck_url, suffix)


def main(argv: list[str]) -> int:
    """0 for a clean run (`ok` or `skipped`), 1 for `degraded` or `halted`,
    2 for a usage error. Nothing escapes as an exception.

    Loading the config is inside the guard: a malformed `ROBOFOLIO_*` number
    raises, and cron would otherwise see a raw traceback. Such a failure
    cannot be pinged, because the ping URL is itself part of the config --
    the dead-man's switch still alerts on the missed window, which is
    exactly what it is for.
    """
    for arg in argv:
        if arg != "--once":  # accepted and ignored: the process is one-shot already
            print("usage: python3 -m runner.run [--once]", file=sys.stderr)
            return 2

    cfg: Config | None = None
    try:
        cfg = load_config(os.environ)
        _ping(cfg, "/start")
        if not cfg.db_path:
            raise RuntimeError("ROBOFOLIO_DB_PATH is not set; refusing to run without durable state")
        conn = store.connect(cfg.db_path)
        try:
            store.init_schema(conn)
            outcome = execute(_wire(conn, cfg), cfg, resolve_run_date())
        finally:
            # Nothing after `execute` touches the database, and process
            # exit would close it anyway -- but closing it explicitly
            # keeps the test suite's output free of a finalizer warning.
            conn.close()
    except Exception as exc:
        _stdout_log(f"run aborted before trading: {exc!r}")
        if cfg is not None:
            _ping(cfg, "/fail")
        return 1

    _stdout_log(f"run finished: {outcome.status}, {outcome.actions_taken} action(s), {outcome.detail}")
    if outcome.status in _CLEAN_STATUSES:
        _ping(cfg, "")
        return 0
    _ping(cfg, "/fail")
    return 1

def _record_run_outcome(deps: Deps, today: datetime.date, outcome: RunOutcome) -> None:
    """Persist the session's outcome. Observation only; never raises.

    Called from the single top-level exit so every path leaves a row --
    including a day that skipped as a non-trading day, which never
    computes equity. Without that row a deliberate no-op day is
    indistinguishable from a run that never happened, which is precisely
    the distinction the healthcheck exists to make and the one the
    equity series needs in order to have no gaps.
    """
    _safely(
        deps,
        "recording the run's outcome",
        lambda: store.log_run_outcome(
            deps.conn, today.isoformat(), outcome.status,
            outcome.actions_taken, outcome.detail,
        ),
        None,
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
