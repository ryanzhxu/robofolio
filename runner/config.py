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
        signals_base=env.get("ROBOFOLIO_SIGNALS_BASE", "https://finance-api.rxlab.workers.dev"),
        db_path=env.get("ROBOFOLIO_DB_PATH", ""),
        dry_run=env.get("ROBOFOLIO_DRY_RUN") != "false",
        healthcheck_url=env.get("ROBOFOLIO_HEALTHCHECK_URL") or None,
        finnhub_key=env.get("ROBOFOLIO_FINNHUB_KEY") or None,
    )
