"""Runtime configuration for the daily paper trading runner.

Every setting is read from `ROBOFOLIO_*` environment variables, with
defaults for the project's fixed constants (allocation, per-position size,
position cap, drawdown limit) and for the two service base URLs named in
the design doc. `account_id`, `db_path`, and `healthcheck_url` have no
meaningful project-wide default and fall back to an empty value.

`dry_run` is the one safety-critical field: it defaults to True unless
`ROBOFOLIO_DRY_RUN` is exactly the string "false". Any other value --
missing, misspelled, "False", "0" -- must still mean dry-run, because the
failure mode of silently going live is far worse than the failure mode of
staying in dry-run when live was intended.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

# The signals service, on a hostname we own rather than Cloudflare's shared
# workers.dev one. The Worker still answers on
# https://finance-api.rxlab.workers.dev as well, so this is reversible by
# setting ROBOFOLIO_SIGNALS_BASE -- but the default is what the box actually
# runs on, because ~/.env has never set that variable.
#
# Two reasons the custom domain is the better default. workers.dev is a
# shared domain that appears on corporate and regional blocklists wholesale,
# and this hostname is a hard dependency of an unattended trading runner. And
# a name we own can be repointed at a different Worker or provider without
# touching this file at all.
SIGNALS_BASE_DEFAULT = "https://api.stock.ryanxu.dev"


@dataclass(frozen=True)
class Config:
    account_id: str
    allocation_usd: Decimal
    per_position_usd: Decimal
    max_positions: int
    drawdown_limit: Decimal
    gateway_base: str
    signals_base: str
    db_path: str
    dry_run: bool
    limit_slippage: Decimal
    entry_support_band: Decimal
    min_share_price: Decimal
    take_profit: Decimal
    max_hold_days: int
    healthcheck_url: str | None
    finnhub_key: str | None
    # The quant book's knobs, and the only fields here with dataclass
    # defaults. `load_config` always sets them explicitly, so production
    # never sees these values; they exist so that constructing a Config
    # for the signal book -- in a test, or anywhere else -- does not have
    # to name parameters belonging to a different strategy. The rationale
    # for each number is in `load_config` below.
    # Which book this box runs, for the digest's subject and header.
    # Empty by default so a box whose ~/.env predates this keeps its
    # current subject line exactly.
    book: str = ""
    quant_lookback: int = 5
    quant_hold_days: int = 10
    quant_stop: Decimal = Decimal("0.15")
    quant_min_dollar_volume: Decimal = Decimal("5000000")
    quant_liquidity_window: int = 20
    # Box-mate arms' db paths, so this arm can read their books read-only
    # and reconciliation can sum this arm's holdings against every arm
    # sharing the account. Empty by default: a single-arm box sees no
    # change.
    peer_db_paths: tuple[str, ...] = ()
    # Scoreboard peers for the one email: comma-separated `host:arm`
    # pairs the collector ssh's into for each peer's own arm-summary, so
    # the single digest can render every arm as a row rather than just
    # its own. Empty by default, and an empty value is NOT a quiet
    # single-arm fallback: since the signal box stopped mailing its own
    # digest there is no legitimately peerless collector, so
    # `daily_digest.collect_arms` reports the empty case as a setup error
    # in the body and the subject.
    peer_arms: tuple[str, ...] = ()
    # The box whose digest.log this box's dead-man (deploy/deadman.py)
    # checks for today's marker line. Empty by default: a box that does
    # not run the dead-man never needs it.
    deadman_host: str = ""


def load_config(env: Mapping[str, str]) -> Config:
    return Config(
        account_id=env.get("ROBOFOLIO_ACCOUNT_ID", ""),
        allocation_usd=Decimal(env.get("ROBOFOLIO_ALLOCATION_USD", "10000")),
        per_position_usd=Decimal(env.get("ROBOFOLIO_PER_POSITION_USD", "2000")),
        max_positions=int(env.get("ROBOFOLIO_MAX_POSITIONS", "5")),
        drawdown_limit=Decimal(env.get("ROBOFOLIO_DRAWDOWN_LIMIT", "0.10")),
        gateway_base=env.get("ROBOFOLIO_GATEWAY_BASE", "https://localhost:5000/v1/api"),
        # `or` rather than a get-default: an empty value means "not set".
        # A CI job or shell that exports the variable unconditionally ends
        # up passing "", and a get-default would hand back an empty base
        # URL -- every request then goes to "/entry" with no host and the
        # runner degrades on an unreachable screener, for a reason nothing
        # in the logs would explain. Same shape as healthcheck_url and
        # finnhub_key below.
        signals_base=env.get("ROBOFOLIO_SIGNALS_BASE") or SIGNALS_BASE_DEFAULT,
        db_path=env.get("ROBOFOLIO_DB_PATH", ""),
        dry_run=env.get("ROBOFOLIO_DRY_RUN") != "false",
        limit_slippage=Decimal(env.get("ROBOFOLIO_LIMIT_SLIPPAGE") or "0.002"),
        # The buy/hold spread. The signals service calls a name "near
        # support" within 3%; this enters only within 2% and still exits on
        # `avoid` or a breached invalidation level, which sits ~20% lower.
        # Stricter to enter than to maintain -- the cost mitigation
        # Novy-Marx & Velikov found most effective across anomalies,
        # because it cuts turnover without touching the signal.
        #
        # The value is measured, not chosen for roundness. Over 435 names
        # on 2026-11-16 the ten qualifying candidates sat 1.2%-2.8% above
        # their nearest support, and the count against the 5-position cap
        # goes: 2.0% -> 3 candidates (below the cap, so it would cost
        # fills), 2.2% -> 6, 2.5% -> 7, 3.0% -> 10. 2.5% is therefore the
        # tightest band that still fills the book on a day like that one,
        # which is the point -- a buy/hold spread is only free while the
        # cap, not the signal, is the binding constraint. Revisit it
        # against buy_zone_probe.log once a distribution exists; if
        # candidate counts routinely run below 5, this is the first number
        # to loosen.
        entry_support_band=Decimal(env.get("ROBOFOLIO_ENTRY_SUPPORT_BAND") or "0.025"),
        # Below this share price the penny tick costs more than the trade
        # can carry. At ~$2,000 a position the $1.00 commission floor is
        # already 5bp a side; a 1-cent half-spread is 0.5bp on a $100 stock
        # but 4.2bp on a $12 one, which doubles the round trip. $20 is the
        # price at which the half-spread stays under 2.5bp.
        min_share_price=Decimal(env.get("ROBOFOLIO_MIN_SHARE_PRICE") or "20"),
        # The strategy buys within 2.5% of nearest support expecting a
        # bounce, and until now nothing acted when the bounce arrived.
        # 5% is a starting value, not a measured one: it is ~12x the
        # round-trip cost on Tiered and ~5x on Fixed, so it clears costs
        # with real margin while staying inside the range a support bounce
        # plausibly reaches. Revise it from closed-trade evidence, which
        # does not exist yet because nothing has ever been closed.
        take_profit=Decimal(env.get("ROBOFOLIO_TAKE_PROFIT") or "0.05"),
        # A backstop against a permanent position, not a horizon. The
        # invalidation stops sit 13-27% below entry and `avoid` has never
        # once been returned, so a name that neither bounces nor collapses
        # would otherwise be held forever. Deliberately generous: signal is
        # the mid-to-long-term book and this must not quietly turn it into
        # a swing strategy.
        max_hold_days=int(env.get("ROBOFOLIO_MAX_HOLD_DAYS") or "90"),
        healthcheck_url=env.get("ROBOFOLIO_HEALTHCHECK_URL") or None,
        finnhub_key=env.get("ROBOFOLIO_FINNHUB_KEY") or None,
        # The quant book's knobs. Only `runner/quant.py` reads these, and
        # the signal book is unaffected by all of them.
        #
        # 5 and 10 are not tuned -- they are the one cell of twelve that
        # was approximately flat in *both* halves of a split-sample test
        # (+0.38% in 2018-2022, -0.97% in 2023-2026) rather than swinging
        # ten points between them. No cell was positive in both halves, so
        # consistency was the only honest selection criterion left. See
        # the module docstring in runner/quant.py before changing either.
        book=env.get("ROBOFOLIO_BOOK") or "",
        quant_lookback=int(env.get("ROBOFOLIO_QUANT_LOOKBACK") or "5"),
        quant_hold_days=int(env.get("ROBOFOLIO_QUANT_HOLD_DAYS") or "10"),
        # A disaster brake, not a strategy parameter. The backtest
        # modelled no stop at all, so any stop makes the live book differ
        # from the measured one; 15% is wide enough to be a brake on an
        # unattended account rather than a signal contributing to
        # returns. Narrowing it is a strategy change and should be
        # backtested as one.
        quant_stop=Decimal(env.get("ROBOFOLIO_QUANT_STOP") or "0.15"),
        # The filter that matters. Its absence invalidated four rounds of
        # backtest results, because a price floor applied to adjusted
        # closes admits former microcaps -- one corpus name passed a $100
        # floor while really trading at $6 on five shares a day. $5M/day
        # against a $2,000 position is 0.04% of a session, far inside
        # where market impact stays negligible, and it is the same
        # threshold the monorepo's screener already uses.
        quant_min_dollar_volume=Decimal(
            env.get("ROBOFOLIO_QUANT_MIN_DOLLAR_VOLUME") or "5000000"
        ),
        quant_liquidity_window=int(env.get("ROBOFOLIO_QUANT_LIQUIDITY_WINDOW") or "20"),
        # Same "or" idiom as signals_base above: an exported-but-empty
        # variable must still mean "no peers," not one empty path.
        peer_db_paths=tuple(
            p.strip()
            for p in (env.get("ROBOFOLIO_PEER_DB_PATHS") or "").split(",")
            if p.strip()
        ),
        # Same "or" idiom again: an exported-but-empty variable must mean
        # "no peers to collect," not one peer named "".
        peer_arms=tuple(
            p.strip()
            for p in (env.get("ROBOFOLIO_PEER_ARMS") or "").split(",")
            if p.strip()
        ),
        deadman_host=env.get("ROBOFOLIO_DEADMAN_HOST") or "",
    )
