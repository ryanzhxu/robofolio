"""Minimal Client Portal Gateway connection test. Confirms IBeam has an
authenticated session and the API can read account data. No orders are
placed. Read-only check.

The gateway serves a self-signed cert, so verify=False is expected here.
"""
import requests

BASE = "https://localhost:5000/v1/api"

status = requests.get(f"{BASE}/iserver/auth/status", verify=False).json()
print("Authenticated:", status.get("authenticated"))
print("Connected:", status.get("connected"))

if not status.get("authenticated"):
    raise SystemExit("Not authenticated yet - check IBeam logs.")

accounts = requests.get(f"{BASE}/iserver/accounts", verify=False).json()
print("Managed accounts:", accounts.get("accounts"))

for account_id in accounts.get("accounts", []):
    summary = requests.get(
        f"{BASE}/portfolio/{account_id}/summary", verify=False
    ).json()
    for key in ("netliquidation", "totalcashvalue", "buyingpower"):
        if key in summary:
            print(f"{account_id} {key}: {summary[key].get('amount')} {summary[key].get('currency')}")
