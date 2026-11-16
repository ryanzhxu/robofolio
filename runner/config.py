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
    healthcheck_url: str | None
    finnhub_key: str | None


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
        healthcheck_url=env.get("ROBOFOLIO_HEALTHCHECK_URL") or None,
        finnhub_key=env.get("ROBOFOLIO_FINNHUB_KEY") or None,
    )
