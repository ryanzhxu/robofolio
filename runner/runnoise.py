"""Two noise books that place orders on the quant box's IBKR paper account.

    noise-stock  buys stocks whose Reddit mentions at least doubled in a
                 day, sells when mentions halve from their peak
    spy-hold     buys SPY once and never sells: the bar for noise-stock

`python3 -m runner.runnoise`, from cron after the quant run. The coins are
in runner/noise.py: IBKR cannot trade most of them.

An experiment, and deliberately a naive one: nothing here looks at price,
earnings or trend before buying.

They share an account with the quant book, so all three must list each
other as peers or each halts on the others' shares. The peer list comes
from the quant book's own configuration and a run refuses to order
anything unless both of these books are on it.

`--settle` runs after the close, when no DAY order can fill any more, and
books whatever filled late and unbooks whatever never filled. Without it
either would halt the quant book the next morning, half an hour before
this one next ran.
"""

import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterable

from runner import book, broker, calendar, decide, http, killswitch, noise, run, runquant, store
from runner.config import Config, load_config

MENTIONS_URL = "https://apewisdom.io/api/v1.0/filter/all-stocks/page/{}"
# Below this a doubling is two people, not a crowd.
MIN_MENTIONS = 10
# Real tickers that are nearly always something else in a Reddit comment:
# "0 DTE options", "AGI by 2030", "CD rates", "8am ET".
JARGON = frozenset("AGI AI ALL ARE CD DD DTE EOD ET IT ON OP OR SO".split())
# No share classes: IBKR reports "BRK.B" back as "BRK B", so holding one
# would halt every book on the account at the next reconciliation.
_TICKER = re.compile(r"[A-Z]{1,5}")

# Wider than the other arms' 0.2%: a stock the crowd has just found moves
# while the order is in flight. It caps the price; it is not the price paid.
LIMIT_SLIPPAGE = Decimal("0.01")
# Held back from every day's buying: IBKR's commission is at most 1% of an
# order, and cash below zero trips the halt.
_COMMISSION_ROOM = Decimal("0.99")
_PEAKS_KEY = "mention_peaks"


@dataclass(frozen=True)
class Plan:
    sell: tuple[str, ...]
    buy: tuple[str, ...]
    peaks: dict[str, int]


@dataclass(frozen=True)
class Arm:
    """`book` and `allocation_usd` are named for `arm_summary.summary`."""

    book: str
    stake: Decimal
    drawdown_limit: Decimal
    plan: Callable[[dict[str, int], Callable], Plan]
    allocation_usd: Decimal = Decimal("10000")

    def db_path(self, root: Path) -> Path:
        return root / f"{self.book}.db"


def fetch_mentions(getter=http.get_json) -> list[tuple[str, int, int]]:
    """(ticker, mentions in 24h, mentions in the 24h before), every page.

    A stock absent from a half-read list looks exactly like one the crowd
    has forgotten, and would be sold for it, so a short list raises.
    """
    first = getter(MENTIONS_URL.format(1))
    bodies = [first] + [getter(MENTIONS_URL.format(n)) for n in range(2, first["pages"] + 1)]
    rows = [r for body in bodies for r in body["results"]]
    # The list can shift by a row or two between pages; a missing page is
    # a hundred.
    if not rows or len(rows) < first["count"] * 0.95:
        raise RuntimeError(f"mention list incomplete: {len(rows)} of {first['count']}")
    return [(r["ticker"], int(r["mentions"]), int(r["mentions_24h_ago"] or 0)) for r in rows]


def plan_stocks(rows: Iterable[tuple[str, int, int]], held: dict[str, int]) -> Plan:
    """Buy the biggest jumps first; sell what has gone quiet.

    `held` maps each holding to the most mentions seen since it was bought.
    """
    rows = list(rows)
    now = {ticker: mentions for ticker, mentions, _ in rows}
    peaks = {s: max(peak, now.get(s, 0)) for s, peak in held.items()}
    sell = tuple(s for s in held if now.get(s, 0) * 2 < peaks[s])
    jumps = sorted(
        ((mentions - before, ticker) for ticker, mentions, before in rows
         if mentions >= MIN_MENTIONS and mentions >= 2 * before
         and ticker not in held and ticker not in JARGON and _TICKER.fullmatch(ticker)),
        key=lambda jump: (-jump[0], jump[1]),
    )
    buy = tuple(ticker for _, ticker in jumps)
    return Plan(sell, buy, {**{t: now[t] for t in buy}, **peaks})


def _plan_noise(held, getter) -> Plan:
    return plan_stocks(fetch_mentions(getter), held)


def _plan_spy(held, _getter) -> Plan:
    return Plan((), () if held else ("SPY",), {})


# A limit of 1 is no limit: only losing everything reaches it, and a
# benchmark that can sell has stopped being one.
BOOKS = (
    Arm("noise-stock", Decimal("1000"), Decimal("0.60"), _plan_noise),
    Arm("spy-hold", Decimal("10000"), Decimal("1"), _plan_spy),
)


def arm_config(quant: Config, arm: Arm, root: Path) -> Config:
    """The quant book's connection settings with this book's money and peers."""
    own = str(arm.db_path(root))
    peers = tuple(p for p in (quant.db_path, *quant.peer_db_paths) if p != own)
    return replace(
        quant, book=arm.book, db_path=own, peer_db_paths=peers,
        allocation_usd=arm.allocation_usd, per_position_usd=arm.stake,
        drawdown_limit=arm.drawdown_limit, limit_slippage=LIMIT_SLIPPAGE,
        healthcheck_url=None,
    )


def execute(deps: run.Deps, cfg: Config, arm: Arm, today: date, getter=http.get_json) -> run.RunOutcome:
    """One book's session. Never raises; every failure is a RunOutcome."""
    try:
        outcome = _execute(deps, cfg, arm, today, getter)
    except Exception as exc:
        outcome = run._stop(deps, today, "degraded", f"unhandled error: {exc!r}")
    run._record_run_outcome(deps, today, outcome)
    return outcome


def _execute(deps, cfg, arm, today, getter) -> run.RunOutcome:
    if killswitch.is_halted(deps.conn):
        return run._stop(deps, today, "halted", "halt flag is set; only a human clears it")
    if not calendar.is_trading_day(today):
        return run._stop(deps, today, "skipped", "not a US trading day")
    if not run._safely(deps, "auth status check", deps.authenticated, False):
        return run._stop(deps, today, "degraded", "gateway session is not authenticated")

    bk = run.load_book(deps.conn, cfg)
    if not cfg.dry_run:
        bk = run._settle_late_fills(deps, cfg, bk)
        outcome = run._preflight(deps, cfg, bk, today)
        if outcome is not None:
            return outcome

    prices = {}
    for symbol in book.held_symbols(bk):
        price = _price(deps, symbol)
        if price is None:
            return run._stop(deps, today, "degraded", f"no price for {symbol}, which is held")
        prices[symbol] = price

    equity = book.equity(bk, prices)
    mark = killswitch.update_high_water_mark(deps.conn, equity)
    store.log_run_mark(deps.conn, today.isoformat(), equity, mark, bk.uninvested, len(bk.positions))
    if killswitch.should_halt(equity, mark, cfg.drawdown_limit):
        # Sold before the flag is set: `_place_actions` obeys the flag, and
        # it books what the broker really filled, so the books that share
        # this account still reconcile tomorrow.
        reason = f"equity {equity} against a {mark} peak, limit {cfg.drawdown_limit}"
        closes = [_close(p, prices, cfg, "loss limit") for p in bk.positions]
        sold = run._place_actions(deps, cfg, bk, {}, {}, closes, today, None, prices)
        killswitch.trip(deps.conn, reason)
        return run._stop(deps, today, "halted", f"{reason}; {sold.detail}", sold.actions_taken)

    peaks = json.loads(store.get_state(deps.conn, _PEAKS_KEY) or "{}")
    plan = arm.plan({s: peaks.get(s, 0) for s in book.held_symbols(bk)}, getter)
    store.set_state(deps.conn, _PEAKS_KEY, json.dumps(plan.peaks))

    actions = [_close(p, prices, cfg, "chatter faded") for p in bk.positions if p.symbol in plan.sell]
    actions += _opens(deps, cfg, plan.buy, bk.uninvested * _COMMISSION_ROOM, prices)
    deps.log(f"{len(plan.buy)} candidate(s), {len(actions)} order(s) to place")
    return run._place_actions(
        deps, cfg, bk, {}, {a.symbol: a.reason for a in actions}, actions, today, None, prices
    )


def _close(position, prices, cfg, reason) -> decide.Action:
    limit = decide.sell_limit(prices[position.symbol], cfg.limit_slippage)
    return decide.Action(position.symbol, "close", position.quantity, limit, reason)


def _opens(deps, cfg, symbols, cash, prices) -> list[decide.Action]:
    """Whole shares, best candidate first, until the cash is gone.

    Today's sales fund nothing until tomorrow, as in the other books.
    """
    actions = []
    for symbol in symbols:
        if cash < cfg.per_position_usd / 2:
            break
        price = _price(deps, symbol)
        if price is None:
            deps.log(f"{symbol}: no price, not bought")
            continue
        limit = decide.buy_limit(price, cfg.limit_slippage)
        quantity = decide.size_position(min(cfg.per_position_usd, cash), limit)
        if quantity == 0:
            deps.log(f"{symbol}: one share costs more than a position, not bought")
            continue
        prices[symbol] = price
        cash -= quantity * limit
        actions.append(decide.Action(symbol, "open", quantity, limit, "chatter jumped"))
    return actions


def _price(deps, symbol) -> Decimal | None:
    return run._safely(deps, f"quote for {symbol}", lambda: deps.live_quote(symbol), None)


def _never_filled(deps, cfg, bk) -> dict[str, broker.Fill]:
    """Buys the book assumed had filled, and that now never can.

    With no execution to read, a buy is booked as filled, because minutes
    after ordering its absence proves nothing. After the close it does:
    the order has expired. Both signs are required -- no execution, and an
    account short by exactly that many shares.
    """
    executions = broker.fills_by_ref(deps.fills())
    live = deps.live_positions()
    believed = run._believed_positions(bk, run._peer_positions(cfg.peer_db_paths)[0])
    return {
        ref: broker.Fill(Decimal(0), Decimal(price), Decimal(0))
        for ref, (symbol, side, quantity, price, source, _fee, _entry)
        in store.recorded_fills(deps.conn).items()
        if side == "BUY" and source == "limit_fallback" and quantity and ref not in executions
        and live.get(symbol, 0) == believed.get(symbol, 0) - quantity
    }


def settle(deps: run.Deps, cfg: Config) -> None:
    if cfg.dry_run:
        return
    if not run._safely(deps, "auth status check", deps.authenticated, False):
        deps.log("not settled: gateway session is not authenticated")
        return
    bk = run._settle_late_fills(deps, cfg, run.load_book(deps.conn, cfg))
    if not run._agrees_with_broker(deps, cfg, bk):
        bk = run._apply_executions(deps, bk, _never_filled(deps, cfg, bk))
    agrees = run._agrees_with_broker(deps, cfg, bk)
    deps.log(f"settled after the close; account {'matches' if agrees else 'DOES NOT MATCH'} the books")


def _wire(conn: sqlite3.Connection, cfg: Config) -> run.Deps:
    deps = run._wire(conn, cfg)

    def unused(*_args, **_kwargs):
        raise AssertionError("the noise books must not use the signals service")

    def live_positions():
        # The book before this one may have traded seconds ago.
        run._safely(deps, "refreshing positions",
                    lambda: broker.refresh_positions(cfg.gateway_base, cfg.account_id), None)
        return deps.live_positions()

    return replace(
        deps, screen=unused, entry=unused, live_positions=live_positions,
        live_quote=runquant._throttled(deps.live_quote, time.sleep),
        log=lambda message: run._stdout_log(f"{cfg.book}: {message}"),
    )


def main(argv: list[str], root: Path = noise.ROOT) -> int:
    if argv not in ([], ["--settle"]):
        print("usage: python3 -m runner.runnoise [--settle]", file=sys.stderr)
        return 2
    quant = load_config(os.environ)
    unlisted = [str(a.db_path(root)) for a in BOOKS if str(a.db_path(root)) not in quant.peer_db_paths]
    if not quant.db_path or unlisted:
        print(f"refusing to run: ROBOFOLIO_PEER_DB_PATHS must list {', '.join(unlisted)}", file=sys.stderr)
        return 1
    root.mkdir(parents=True, exist_ok=True)
    failed = 0
    for arm in BOOKS:
        cfg = arm_config(quant, arm, root)
        conn = store.connect(cfg.db_path)
        try:
            store.init_schema(conn)
            deps = _wire(conn, cfg)
            if argv:
                settle(deps, cfg)
            elif execute(deps, cfg, arm, run.resolve_run_date()).status not in ("ok", "skipped"):
                failed += 1
        except Exception as exc:
            failed += 1
            print(f"{arm.book}: FAILED {exc!r}")
        finally:
            conn.close()
    return 1 if failed else 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main(sys.argv[1:]))
