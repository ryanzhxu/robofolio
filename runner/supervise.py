"""The supervisor: hourly invariant checks, off market time.

## Why this exists

Every check here looks for something that actually went wrong in the week
of 2026-11-30, and in every case the system was happy to keep running:

- `secdef/search` returned a futures contract for 33-37 of the 435
  universe symbols, and the live order path took the first hit. `ZS`
  resolved to Soybean Futures on 2026-11-16 and the rejection was logged
  as "unexpected response from order endpoint", which read like a
  transport glitch for two weeks.
- The signals service dropped 432 of 435 candidates on 2026-12-01 and the
  run reported a normal-looking `degraded`.
- Three of the first 20 live orders recorded a limit instead of a fill,
  because the executions endpoint had not caught up.
- A book/broker mismatch is only discovered at 10:20, when it halts the
  session.

The common shape: a correctness problem that presents as a slightly
smaller book, or as a line in a log nobody reads that day. A strategy
cannot detect those, because from inside the run they all look like
ordinary quiet days.

## What it must never do

Observe and report. **Nothing here places an order, writes a book, sets
state, or clears a halt.** `tests/test_supervise.py` asserts that
structurally, by reading this file -- a future edit that reaches for the
order path has to delete that test deliberately.

## Why it runs on the trading boxes

The checks need the IBKR gateway, which listens on each box's localhost,
so running here needs no new credentials and no ssh fan-out. It is
stdlib-only like the rest of `runner/`, and it is a short-lived cron
process rather than a daemon -- README records a background task being
OOM-killed on these 954 MB boxes once already.

## Why the conid check rotates

Checking all 435 symbols means ~870 gateway calls, which is too much
hourly. Held positions are checked every run, because a held contract is
what an exit would be placed against; the rest of the universe rotates,
so the whole set is covered across a day. That matters more than it
sounds: IBKR's hit ordering is *not stable*, so "it resolved correctly
once" is not evidence that it still does.
"""

import datetime
import os
import sqlite3
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from runner import broker, calendar, killswitch, store, universe
from runner.config import Config, load_config

# Universe symbols to resolve per run, on top of every held position.
# 40 symbols is ~80 gateway calls; at hourly cadence the 435-name
# universe is covered about twice a day.
SLICE_SIZE = 40

# Fraction of recent non-simulated fills recorded at the limit rather
# than at a broker-reported price, above which the executions endpoint
# is not keeping up and the cost data is quietly degrading.
FALLBACK_WARN_RATE = 0.25

# How many recent fills the rate is measured over.
FILL_WINDOW = 40

_STATUS_ORDER = {"ok": 0, "warn": 1, "fail": 2}


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # "ok" | "warn" | "fail"
    detail: str


def worst(checks: Sequence[Check]) -> str:
    """The most severe status across `checks`; "fail" if there are none.

    An empty run means the supervisor did not actually check anything,
    which must not read the same as a clean bill of health.
    """
    if not checks:
        return "fail"
    return max(checks, key=lambda c: _STATUS_ORDER.get(c.status, 2)).status


def check_config(cfg: Config) -> Check:
    """Config invariants that nothing else enforces.

    The allocation one is the point. The strategy's allocation is a
    fiction it maintains itself -- the account holds roughly a hundred
    times it and IBKR enforces nothing -- so `per_position * cap` not
    exceeding it is the only thing standing between a typo and trading
    the account's unallocated capital.
    """
    if not cfg.db_path:
        return Check("config", "fail", "ROBOFOLIO_DB_PATH is not set")
    exposure = cfg.per_position_usd * cfg.max_positions
    if exposure > cfg.allocation_usd:
        return Check(
            "config", "fail",
            f"per-position {cfg.per_position_usd} x cap {cfg.max_positions} = "
            f"{exposure} exceeds the {cfg.allocation_usd} allocation",
        )
    # A peer list that includes this arm's own database sums its positions
    # into themselves: the reconciliation check would then compare the
    # book against double its real size, fail every run forever, and read
    # exactly like a broker disagreement rather than the typo it is.
    #
    # Compared by real path, not as strings: `~/robofolio/quant.db`,
    # `/home/ubuntu/robofolio/quant.db` and a relative path are one file,
    # and an exact compare lets every spelling but one through. The run
    # still fails safe -- `_preflight` halts on the doubled sum -- but the
    # point of this guard is to name the typo instead of showing a broker
    # disagreement that does not exist.
    own = os.path.realpath(cfg.db_path)
    if any(os.path.realpath(path) == own for path in cfg.peer_db_paths):
        return Check(
            "config", "fail",
            f"ROBOFOLIO_PEER_DB_PATHS lists {cfg.db_path!r}, its own "
            "database, as a peer",
        )
    # Order refs are derived from the book name; two arms sharing an empty
    # one emit byte-identical refs, and `broker.fills_by_ref` then
    # attributes each arm's fills to the other.
    if cfg.peer_db_paths and not cfg.book:
        return Check(
            "config", "fail",
            "ROBOFOLIO_PEER_DB_PATHS is set but ROBOFOLIO_BOOK is empty; "
            "arms without a name produce order refs peers cannot be told apart from",
        )
    if not cfg.healthcheck_url:
        return Check(
            "config", "warn",
            "ROBOFOLIO_HEALTHCHECK_URL is unset, so a run that never fires is invisible",
        )
    return Check("config", "ok", f"allocation {cfg.allocation_usd}, exposure {exposure}")


def check_halt(conn: sqlite3.Connection) -> Check:
    """Whether the kill switch is set. Reads only; clearing stays manual."""
    if killswitch.is_halted(conn):
        return Check("halt", "fail", "the halt flag is set; only a human clears it")
    return Check("halt", "ok", "not halted")


def check_auth(authenticated: Callable[[], bool]) -> Check:
    """Whether the gateway session is live. A dead one warns, never fails.

    IBKR runs nightly maintenance ~23:45-00:45 ET: the session goes
    unauthenticated, IBeam's soft re-auth fails throughout it, and it
    recovers on its own. An hourly checker that called that a failure
    would fail-ping every night, and an alert nobody reads is coverage
    in name only.

    The caller skips every broker-dependent check when this warns,
    because running them against a dead session produces noise rather
    than news.
    """
    try:
        if authenticated():
            return Check("auth", "ok", "gateway session authenticated")
    except Exception as exc:
        return Check("auth", "warn", f"auth check failed: {exc!r}")
    return Check(
        "auth", "warn",
        "gateway session is not authenticated; broker checks skipped "
        "(expected during IBKR nightly maintenance, ~23:45-00:45 ET)",
    )


def check_reconciliation(
    book: Mapping[str, int], live: Mapping[str, int], peers: Mapping[str, int]
) -> Check:
    """This arm's book plus every peer's, against the broker's account total.

    The broker reports one quantity per symbol for the whole account, so
    with more than one arm sharing it the believed side is this arm's book
    summed with every peer's -- comparing this book alone against the
    account would fail every run on a healthy two-arm account.

    The broker-only direction matters most: a position nothing believes
    in is one the strategy will never exit.
    """
    believed = dict(book)
    for symbol, quantity in peers.items():
        believed[symbol] = believed.get(symbol, 0) + quantity
    mismatches = []
    for symbol in sorted(set(believed) | set(live)):
        held, actual = believed.get(symbol), live.get(symbol)
        if held != actual:
            # Reported in parts -- this arm, its peers, the account --
            # never as the believed total. `book=12` for an arm holding 5
            # beside a peer holding 7 is a number matching no database on
            # the box, and this line lands in the daily digest, which is
            # read more often than a halt log. The peers term is omitted
            # on a single-arm box, where it is always zero.
            mismatch = f"{symbol} book={book.get(symbol)} broker={actual}"
            if peers:
                mismatch += f" peers={peers.get(symbol, 0)}"
            mismatches.append(mismatch)
    if mismatches:
        return Check(
            "reconciliation", "fail",
            f"{len(mismatches)} mismatch(es): {', '.join(mismatches)}",
        )
    return Check("reconciliation", "ok", f"{len(believed)} position(s) agree")


def check_drawdown(
    equity: Decimal, high_water_mark: Decimal, limit: Decimal
) -> Check:
    """Headroom against the kill switch.

    Warns at half the limit rather than only at the limit, because the
    signal book went 2.23% to 4.53% in a single day: by the time the
    switch trips there is nothing left to decide.
    """
    if high_water_mark <= 0:
        return Check("drawdown", "warn", "no high-water mark yet")
    drawdown = (high_water_mark - equity) / high_water_mark
    detail = f"drawdown {drawdown:.4f} of a {limit} limit (equity {equity})"
    if drawdown >= limit:
        return Check("drawdown", "fail", detail)
    if drawdown >= limit / 2:
        return Check("drawdown", "warn", detail)
    return Check("drawdown", "ok", detail)


def check_fill_sources(sources: Iterable[str]) -> Check:
    """How many recent fills recorded a limit instead of a real fill.

    `simulated` rows are excluded: a dry run says nothing about whether
    the executions endpoint is keeping up. A `limit_fallback` row holds a
    worst-case price and no commission, so a rising rate means the cost
    data is degrading silently -- which is exactly the drift that cost
    $31.75 on the first live day.
    """
    real = [s for s in sources if s != "simulated"]
    if not real:
        return Check("fill_sources", "ok", "no broker fills recorded yet")
    fallbacks = [s for s in real if s == "limit_fallback"]
    rate = len(fallbacks) / len(real)
    detail = f"{len(fallbacks)} of {len(real)} recent fills recorded at the limit"
    if rate > FALLBACK_WARN_RATE:
        return Check("fill_sources", "warn", detail)
    return Check("fill_sources", "ok", detail)


def conid_targets(
    held: Sequence[str],
    universe_symbols: Sequence[str] = (),
    *,
    slice_size: int = SLICE_SIZE,
    slice_index: int = 0,
    universe: Sequence[str] | None = None,
) -> list[str]:
    """Symbols to resolve this run: every held name, then a rotating slice.

    Held names first and always, because a held contract is what an exit
    would be placed against. The rest rotates so the whole universe is
    covered across a day without 870 gateway calls an hour.
    """
    pool = universe if universe is not None else universe_symbols
    if not pool or slice_size <= 0:
        return list(dict.fromkeys(held))
    slices = (len(pool) + slice_size - 1) // slice_size
    start = (slice_index % max(slices, 1)) * slice_size
    window = list(pool[start:start + slice_size])
    return list(dict.fromkeys(list(held) + window))


def check_conids(
    symbols: Sequence[str], resolve: Callable[[str], int | None]
) -> Check:
    """Every symbol must resolve to a US-listed stock, or to nothing.

    "Resolves to something" was never the test. Before 2026-12-01 the
    resolver returned the first search hit, which for 33-37 of the 435
    universe symbols was a futures or index contract -- MCD to EMicro
    CAD/USD, PEP to a Pepe perpetual, T to Wheat. `resolve` is expected
    to be `broker.resolve_conid`, which now returns None rather than a
    wrong contract, so None here means "skipped", and that is worth
    surfacing without being fatal to the session.
    """
    unresolved, errors = [], []
    for symbol in symbols:
        try:
            if resolve(symbol) is None:
                unresolved.append(symbol)
        except Exception as exc:
            errors.append(f"{symbol} ({type(exc).__name__})")
    if errors:
        return Check(
            "conids", "fail",
            f"{len(errors)} resolution error(s): {', '.join(errors[:8])}",
        )
    if unresolved:
        return Check(
            "conids", "fail",
            f"{len(unresolved)} of {len(symbols)} did not resolve to a US stock: "
            f"{', '.join(unresolved[:12])}",
        )
    return Check("conids", "ok", f"{len(symbols)} symbol(s) resolve to a US stock")


def _recent_fill_sources(conn: sqlite3.Connection, window: int) -> list[str]:
    try:
        rows = conn.execute(
            "SELECT fill_source FROM fills ORDER BY id DESC LIMIT ?", (window,)
        ).fetchall()
    except sqlite3.Error:
        return []
    return [row[0] for row in rows if row and row[0]]


def _latest_run(conn: sqlite3.Connection) -> tuple[Decimal, Decimal] | None:
    try:
        row = conn.execute(
            "SELECT equity, high_water_mark FROM runs "
            "WHERE equity IS NOT NULL ORDER BY run_date DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    if not row or row[0] is None or row[1] is None:
        return None
    return Decimal(row[0]), Decimal(row[1])


def run_checks(
    cfg: Config,
    conn: sqlite3.Connection,
    *,
    authenticated: Callable[[], bool],
    live_positions: Callable[[], dict[str, int]],
    resolve: Callable[[str], int | None],
    slice_index: int,
) -> list[Check]:
    """Every check, in increasing order of cost. Never raises.

    The broker-dependent checks are gated on the session being live, so
    IBKR's nightly maintenance window produces one warning rather than a
    page of spurious failures.
    """
    checks = [check_config(cfg), check_halt(conn)]
    auth = check_auth(authenticated)
    checks.append(auth)

    book = {row[0]: int(row[1]) for row in store.load_positions(conn)}
    if auth.status == "ok":
        try:
            # Drop the zero rows, exactly as `run._preflight` does. IBKR keeps
            # reporting a symbol at quantity 0 after it is sold rather than
            # omitting it, while `book.apply_sell` drops a position the moment
            # it reaches zero -- so without this the two disagree on every
            # symbol sold today and the check fails for hours, every hour,
            # until the gateway finally drops the row. Measured 2026-12-21:
            # AMAT and TSLA sold at 10:22 and four consecutive passes reported
            # "AMAT book=None broker=0, TSLA book=None broker=0" while the run
            # that made those sales reconciled fine, because it filters and
            # this did not. A check that cries wolf after every sale is worse
            # than no check: it puts CHECK(S) FAILED in the subject of every
            # digest, and the next real mismatch arrives looking identical.
            live = {s: q for s, q in live_positions().items() if q != 0}
        except Exception as exc:
            checks.append(Check("reconciliation", "fail", f"broker unreadable: {exc!r}"))
            live = None
        if live is not None:
            # Read one peer at a time, rather than handing the whole list to
            # `store.peer_positions` in one call, so an unreadable one can
            # be named -- `sqlite3.Error`'s own message does not carry the
            # path, and with several peers a human cannot otherwise tell
            # which is corrupt. Unlike `run.py`'s `_preflight`, this never
            # halts: an unreadable peer becomes a failing check, reported
            # alongside everything else this run found.
            peers: dict[str, int] = {}
            peer_check: Check | None = None
            for path in cfg.peer_db_paths:
                try:
                    peer_positions = store.peer_positions([path])
                except sqlite3.Error as exc:
                    peer_check = Check(
                        "reconciliation", "fail",
                        f"could not read peer book at {path!r}: {exc!r}",
                    )
                    break
                for symbol, quantity in peer_positions.items():
                    peers[symbol] = peers.get(symbol, 0) + quantity
            checks.append(peer_check or check_reconciliation(book, live, peers))

    marks = _latest_run(conn)
    if marks is None:
        checks.append(Check("drawdown", "warn", "no run has recorded an equity yet"))
    else:
        checks.append(check_drawdown(marks[0], marks[1], cfg.drawdown_limit))

    checks.append(check_fill_sources(_recent_fill_sources(conn, FILL_WINDOW)))
    if auth.status == "ok":
        checks.append(
            check_conids(
                conid_targets(
                    sorted(book), universe=tuple(universe.UNIVERSE),
                    slice_index=slice_index,
                ),
                resolve,
            )
        )
    return checks


def main(argv: Sequence[str] | None = None) -> int:
    """Log every check; exit non-zero if any failed.

    The exit code is the whole interface: cron appends to a log and the
    digest reads it, so a failure is visible the same day without this
    module needing to know how alerting works.
    """
    del argv
    stamp = calendar.now_et().isoformat(timespec="seconds")
    try:
        cfg = load_config(dict(os.environ))
        conn = store.connect(cfg.db_path)
    except Exception as exc:
        print(f"{stamp} supervise aborted: {exc!r}", flush=True)
        return 2
    try:
        checks = run_checks(
            cfg,
            conn,
            authenticated=lambda: broker.is_authenticated(cfg.gateway_base),
            live_positions=lambda: broker.live_positions(cfg.gateway_base, cfg.account_id),
            resolve=lambda symbol: broker.resolve_conid(cfg.gateway_base, symbol),
            slice_index=datetime.datetime.now(datetime.timezone.utc).hour,
        )
    finally:
        conn.close()
    for check in checks:
        print(f"{stamp} [{check.status.upper():4s}] {check.name}: {check.detail}", flush=True)
    outcome = worst(checks)
    print(f"{stamp} supervise finished: {outcome} ({len(checks)} checks)", flush=True)
    return 1 if outcome == "fail" else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
