"""Minimal IB Gateway connection test. Confirms the API is live and can read account data.
No orders are placed. Read-only check."""
from ib_async import IB

ib = IB()
ib.connect("127.0.0.1", 4002, clientId=7, timeout=15)

print("Connected:", ib.isConnected())
print("Server version:", ib.client.serverVersion())

accounts = ib.managedAccounts()
print("Managed accounts:", accounts)

summary = ib.accountSummary()
for item in summary:
    if item.tag in ("NetLiquidation", "TotalCashValue", "BuyingPower"):
        print(f"{item.account} {item.tag}: {item.value} {item.currency}")

ib.disconnect()
print("Disconnected cleanly.")
