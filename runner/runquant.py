"""The quant book's daily run: a second strategy on the same execution path.

`python3 -m runner.runquant [--once]`, from cron on the quant box, the
same way `runner.run` runs on the signal box.

## Why a separate entry point rather than a flag on `runner.run`

`runner.run._execute` is built around the signals service: it screens,
fetches an assessment per symbol, corrects the assessment against
nearest support, and grades the day's signal health. None of that
exists for the quant book, which needs daily bars and sector labels and
nothing else. Threading a second path through three hundred lines of
signal-specific code would put the one strategy that currently works at
risk of a change meant for the one that does not.

What *is* shared is everything below the decision -- and deliberately
so. `_place_actions` and `_confirm_fills` carry three hard-won fill
accounting fixes (stale snapshots, execution-versus-snapshot authority,
and the close-side fallback), and the kill switch, the book, the
decision log and the order-ref scheme are all strategy-agnostic.
Re-implementing any of it here would mean re-earning those fixes.

So: this module owns "what to trade", `runner.run` owns "how to trade
it", and the seam is a list of `decide.Action`.

## Two accounts, two usernames, no shared session

This runs against `ryanzhxupaperquant` on the quant box, where
`runner.run` runs against `ryanzhu8paper` on the signal box. IBKR
permits one session per *username*, so the two must never be pointed at
the same credentials -- a second gateway authenticating as the same user
logs the first one out. That is also why this is not simply a second
cron entry on one box.

## There is no measured edge in this strategy

See `runner/quant.py`. The honest expectation is zero alpha; the
purpose is a live comparison against the signal book on the same
execution path. Read that docstring before drawing a conclusion from a
good week.
"""

import datetime
import os
import sqlite3
import sys
import time
from decimal import Decimal
from pathlib import Path

from runner import bars as bars_module
from runner import book, calendar, killswitch, quant, run, sectors, store, universe
from runner.bars import Bar
from runner.config import Config, load_config

# Where `bars.load_bars` keeps its per-symbol snapshots. The quant book
# reads ~435 symbols a session, so a cache is not an optimisation: a
# cold run that lost the network mid-universe would otherwise rank an
# arbitrary subset and call it the cross-section.
CACHE_DIR = Path(os.environ.get("ROBOFOLIO_BARS_CACHE") or Path.home() / ".robofolio" / "bars")

# Below this many ranked candidates the cross-section is not a
# cross-section. A sector median needs peers, and a day where the bars
# feed mostly failed would otherwise produce a confident ranking over
# whatever happened to load. Reported as degraded rather than traded.
MIN_RANKED = 50

# Live quotes per minute this run will ask for. Finnhub's free tier
# allows 60, and the key is shared with the signal box -- whose log
# already carries 42 rate-limit responses, so the budget is demonstrably
# tight rather than theoretically tight.
#
# A rate-limited quote comes back as None, and a None quote silently
# drops a candidate. So the failure of *not* throttling is not an error
# in the log, it is a book that quietly opens fewer positions than it
# chose to -- which is why this is paced in code rather than left to the
# schedule. The schedules are staggered as well; see
# deploy/robofolio-quant.cron.
QUOTE_PER_MINUTE = 50


def _throttled(quote, sleep, per_minute: int = QUOTE_PER_MINUTE):
    """`quote`, paced to at most `per_minute` calls.

    Spaced evenly rather than burst-then-wait: a burst of 60 inside one
    second is within a per-minute budget arithmetically and gets
    rate-limited anyway, because the limiter is a window and not a
    quota.

    `sleep` is injected so tests do not actually wait, the same reason
    `Deps.sleep` exists.
    """
    interval = 60.0 / per_minute
    last = [0.0]

    def throttled(symbol: str):
        wait = interval - (time.monotonic() - last[0])
        if wait > 0:
            sleep(wait)
        last[0] = time.monotonic()
        return quote(symbol)

    return throttled


def _load_universe_bars(deps: run.Deps, symbols: list[str]) -> tuple[dict[str, list[Bar]], int]:
    """Daily bars per symbol, plus a count of the ones that failed.

    A symbol that cannot be loaded is skipped rather than fatal: one
    name missing costs one candidate, where aborting costs the whole
    session including the mark-to-market the kill switch runs on. The
    count is returned so the caller can refuse to trade a day where the
    feed largely failed -- the distinction `MIN_RANKED` enforces.
    """
    loaded: dict[str, list[Bar]] = {}
    failed = 0
    for symbol in symbols:
        try:
            bars, _source = deps.bars(symbol)
        except Exception as exc:
            deps.log(f"{symbol}: bars unavailable: {exc!r}")
            failed += 1
            continue
        if bars:
            loaded[symbol] = bars
        else:
            failed += 1
    return loaded, failed


def _mark_and_check(deps: run.Deps, cfg: Config, bk: book.Book,
                    prices: dict[str, Decimal], today: datetime.date) -> run.RunOutcome | None:
    """Mark the book to market and trip the kill switch if it has breached.

    Runs *before* the day's orders are placed, so a book already past
    the drawdown limit does not get to add positions on its way out.

    A held position with no price means equity cannot be computed. That
    is reported as degraded rather than guessed at: valuing it at zero
    would trip the switch spuriously and skipping it would hide a real
    loss, which is exactly the choice `book.equity` refuses to make for
    its caller.
    """
    try:
        equity = book.equity(bk, prices)
    except KeyError as exc:
        return run._stop(deps, today, "degraded",
                         f"cannot mark the book to market, no price for {exc}")
    mark = killswitch.update_high_water_mark(deps.conn, equity)
    deps.log(f"equity {equity}, high-water mark {mark}")
    run._safely(
        deps,
        "recording the run's mark",
        lambda: store.log_run_mark(
            deps.conn, today.isoformat(), equity, mark,
            bk.uninvested, len(bk.positions),
        ),
        None,
    )
    if killswitch.should_halt(equity, mark, cfg.drawdown_limit):
        reason = (f"drawdown {killswitch.drawdown(equity, mark):.4f} reached the "
                  f"{cfg.drawdown_limit} limit (equity {equity}, mark {mark})")
        killswitch.trip(deps.conn, reason)
        return run._stop(deps, today, "halted", reason)
    return None


def execute(deps: run.Deps, cfg: Config, today: datetime.date) -> run.RunOutcome:
    """One session. Never raises; every failure is a RunOutcome."""
    try:
        outcome = _execute(deps, cfg, today)
    except Exception as exc:
        outcome = run._stop(deps, today, "degraded", f"unhandled error: {exc!r}")
    run._record_run_outcome(deps, today, outcome)
    return outcome


def _execute(deps: run.Deps, cfg: Config, today: datetime.date) -> run.RunOutcome:
    mode = "dry-run" if cfg.dry_run else "live"
    deps.log(f"quant run {today.isoformat()} starting in {mode} mode")

    # The same first three gates as the signal book, in the same order
    # and for the same reasons. `is_halted` reports unreadable state as
    # halted, so a corrupt database stops the run.
    if killswitch.is_halted(deps.conn):
        return run._stop(deps, today, "halted", "halt flag is set; only a human clears it")
    if not calendar.is_trading_day(today):
        return run._stop(deps, today, "skipped", "not a US trading day")
    if not run._safely(deps, "auth status check", deps.authenticated, False):
        return run._stop(deps, today, "degraded", "gateway session is not authenticated")

    bk = run.load_book(deps.conn, cfg)
    deps.log(f"book: {bk.uninvested} uninvested, holding {book.held_symbols(bk) or 'nothing'}")

    if not cfg.dry_run:
        bk = run._settle_late_fills(deps, bk)
        outcome = run._preflight(deps, cfg, bk, today)
        if outcome is not None:
            return outcome

    labels = sectors.load()
    if not labels:
        return run._stop(deps, today, "degraded",
                         "no sector labels; run research/sectors.py and redeploy")

    symbols = list(universe.UNIVERSE)
    bars_by_symbol, failed = _load_universe_bars(deps, symbols)
    deps.log(f"bars: {len(bars_by_symbol)} of {len(symbols)} symbols loaded, {failed} failed")

    actions, candidates, prices = quant.decide_all(
        bk, bars_by_symbol, labels, cfg, today, deps.live_quote
    )
    # `of M` matters more than it looks: M is held names plus the
    # shortlist, so it moves between 60 and 80 as positions bounce out of
    # the loser ranking. A bare `quoted N` therefore has no fixed healthy
    # value to compare against, and a rate-limited session -- the one
    # failure here that is silent -- is invisible without the denominator.
    attempted = len(quant.quote_targets(bk, candidates, cfg))
    deps.log(f"ranked {len(candidates)} candidates; "
             f"quoted {len(prices)} of {attempted}; {len(actions)} actions")
    for candidate in candidates[:cfg.max_positions]:
        deps.log(f"  {candidate.symbol}: {candidate.raw_return:+.4f} raw, "
                 f"{candidate.score:+.4f} vs {candidate.sector}")

    # A thin cross-section is not a cheap signal, it is a different
    # signal. Exits still run -- a position must never be trapped by a
    # bad data day -- but nothing new is opened.
    thin = len(candidates) < MIN_RANKED
    if thin:
        deps.log(f"only {len(candidates)} ranked candidates, below the {MIN_RANKED} "
                 "minimum; exits only")
        actions = [action for action in actions if action.kind == "close"]

    outcome = _mark_and_check(deps, cfg, bk, prices, today)
    if outcome is not None:
        return outcome

    stops = {
        candidate.symbol: quant.stop_price(prices[candidate.symbol], cfg.quant_stop)
        for candidate in candidates if candidate.symbol in prices
    }
    labels_for_log = {action.symbol: action.reason[:60] for action in actions}
    health = f"only {len(candidates)} ranked candidates" if thin else None
    return run._place_actions(
        deps, cfg, bk, stops, labels_for_log, actions, today, health, prices
    )


def _wire(conn: sqlite3.Connection, cfg: Config) -> run.Deps:
    """Production Deps for the quant book.

    The signal-only dependencies are present because `Deps` is shared
    with `runner.run`, and they raise rather than returning something
    plausible. A silent stub would turn "the quant run reached the
    signals service" -- which would mean this module had drifted into
    code it must not use -- into an empty screen and a quiet no-op day.
    """
    signal_deps = run._wire(conn, cfg)

    def signal_only(*_args, **_kwargs):
        raise AssertionError("the quant run must not use a signals-service dependency")

    return run.replace(
        signal_deps,
        screen=signal_only,
        entry=signal_only,
        live_quote=_throttled(signal_deps.live_quote, time.sleep),
        bars=lambda symbol: bars_module.load_bars(symbol, CACHE_DIR),
    )


def main(argv: list[str]) -> int:
    """Exit codes match `runner.run`: 0 clean, 1 degraded or halted, 2 usage."""
    for arg in argv:
        if arg != "--once":
            print("usage: python3 -m runner.runquant [--once]", file=sys.stderr)
            return 2

    cfg: Config | None = None
    try:
        cfg = load_config(os.environ)
        run._ping(cfg, "/start")
        if not cfg.db_path:
            raise RuntimeError(
                "ROBOFOLIO_DB_PATH is not set; refusing to run without durable state"
            )
        conn = store.connect(cfg.db_path)
        try:
            store.init_schema(conn)
            outcome = execute(_wire(conn, cfg), cfg, run.resolve_run_date())
        finally:
            conn.close()
    except Exception as exc:
        print(f"quant run failed before it could start: {exc!r}", file=sys.stderr)
        if cfg is not None:
            run._ping(cfg, "/fail")
        return 1

    # The same line runner.run emits, and deliberately the same wording:
    # deploy/daily_digest.py parses "run finished: " to report the day's
    # verdict, so a book that does not log it reports "no runner entry
    # today" after a flawless session -- indistinguishable from a run
    # that never fired.
    run._stdout_log(
        f"run finished: {outcome.status}, {outcome.actions_taken} action(s), "
        f"{outcome.detail}"
    )
    run._ping(cfg, "" if outcome.status in ("ok", "skipped") else "/fail")
    return 0 if outcome.status in ("ok", "skipped") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
