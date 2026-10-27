# robofolio

Two isolated, no-human-in-the-loop IBKR trading experiments — a "quant"/
systematic strategy and a "signal-based" one reacting to finance-monorepo's
suggestions — each on its own small, fixed starting capital, fully isolated
from the user's real portfolio. Kill switch: pause/shut down at 10%
total-portfolio drawdown. Deployment constraint: free only, no paid runtime.

Pipeline: `portfolio -> stock -> analysis -> results -> trade`.

This repo is deliberately separate from `position-lens` (brokerage
read-only review — no trading capability by design) and from
`finance-monorepo` (market research) — this is the only repo of the three
allowed to place orders.

## Status (as of 2026-10-26)

### Done
- IBKR accounts: live account `U29789447` opened (Client Portal ->
  Settings -> Trading -> "Open an Additional Account"), paper companion
  username `ryanzhxu8paper` / account `DUR304183`.
- Oracle Cloud Toronto infra: two free-tier boxes (`autotrade-quant-ca`,
  `autotrade-signal-ca`), Docker + `ghcr.io/gnzsnz/ib-gateway:stable`,
  dedicated VCN, SSH (22) only inbound, API ports bound to `127.0.0.1` only.
- Read-only connection-test script (`connection_test.py`, using `ib_async`
  2.1.0) exists on `autotrade-signal-ca`, not yet run successfully end-to-end.

### Key open finding
IBKR links all accounts opened by one person under a single username/
session — there is no support for two simultaneous independent Gateway
logins. Only one Gateway session can be live at a time across both
accounts. This breaks the original "two fully independent boxes" plan;
revisit before opening the second (quant) account.

**Decision needed:** share a single Gateway session across both
strategies (route orders by account ID), or keep two boxes provisioned as
a cold-standby / dev-separation setup even though they can't both be live
at once? Not yet decided.

### Current blocker
`autotrade-signal-ca`'s IB Gateway container gets stuck on an unidentified
dialog titled "Gateway" on every fresh login attempt. IBC logs show it
auto-filling credentials and clicking "Paper Log In," then hanging after
"Authenticating..." — nothing in the log says what the dialog contains.
While stuck, the API port is open at the TCP level but not actually
serving (`Connection reset by peer` / timeout on real connection attempts).

The one time this was gotten past: VNC was temporarily enabled, the user
viewed the actual screen and manually re-entered login credentials, which
reached a real success state. VNC was then torn down for hygiene, and the
same stuck dialog reappeared on container recreate — so this needs a
permanent fix (likely an IBC config setting to auto-accept whatever this
dialog is), not a one-time workaround.

### Planned: migrate off TWS API / IB Gateway
IB Gateway + IBC (GUI automation of a Java desktop app) is IBKR's legacy
automation path, and the GUI-dialog-hang above is a known failure mode of
that approach. IBKR's newer **Client Portal (Web) API** is a real
REST/WebSocket API with no GUI to automate — worth switching to before
writing the actual strategies, since it changes the shape of the
connection layer. (Note: it still requires periodic re-auth, roughly every
24h, same brokerage-security constraint as TWS API — not eliminated, just
no longer GUI-blind.)

### Not started yet
- Both trading algorithms (quant + signal-based).
- Second IBKR account + `autotrade-quant-ca` configuration.
- Client Portal API migration (see above).

### To resume
1. Decide: migrate to Client Portal API now, or get TWS API/IBC working
   first and migrate later.
2. If sticking with IB Gateway short-term: re-enable VNC on
   `autotrade-signal-ca`, read the stuck dialog's exact text, fix via IBC
   config, rerun `connection_test.py` to confirm a real API response, then
   strip VNC back out.
3. Resolve the single-Gateway-session design question above.
4. Open the second IBKR account and configure `autotrade-quant-ca`.
5. Write the two trading algorithms.
