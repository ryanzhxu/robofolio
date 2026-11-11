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

## Status (as of 2026-11-11)

### Done
- **Both boxes live and authenticated**, each running `voyz/ibeam` against
  the Client Portal Web API (migrated off IB Gateway/IBC, which hung on an
  unreadable GUI dialog — see history below).

  | Box | Paper username | Account | Capital |
  |---|---|---|---|
  | `autotrade-signal-ca` (40.233.110.191) | `ryanzhxu8paper` | `DUR304183` | 10,000 allocated |
  | `autotrade-quant-ca` (192.18.155.102) | `ryanzhxupaperquant` | `DUR349510` | 10,000 allocated |

  Both paper accounts hold ~1,000,000 of paper cash. The 10,000 allocation
  is enforced **only by our own sizing logic**, never by the broker.
- Parent live accounts: `U29789447` (signal), `U26461109` (quant). Both
  unfunded and unused — they exist because paper accounts mirror a live
  parent. Do not close them.
- Session stability verified over 11 days, including an unattended
  re-authentication with no 2FA prompt.
- Order path verified via `whatif` preview on both accounts (`error: null`),
  so Read-Only API is not blocking. No order has ever been placed.
- Oracle Cloud Toronto infra: two free-tier `VM.Standard.E2.1.Micro` boxes,
  dedicated VCN, SSH (22) only inbound, API ports bound to `127.0.0.1` only.

### Known constraints
- **No fractional shares on `DUR349510`** — confirmed by explicit permission
  error. `U26461109` needs fractional trading permission enabled. Sizing
  logic must not assume fractional support.
- **Market data is unsettled.** Sharing was enabled 2026-11-11 but the two
  accounts returned contradictory results afterwards. See the Status note in
  `docs/superpowers/specs/2026-11-11-daily-paper-trading-runner-design.md`.
- **~450MB free RAM per box** after IBeam. A background task was OOM-killed
  here once. Strategy processes must be short-lived, not daemons.

### Resolved: concurrent sessions work
An earlier finding held that IBKR allows only one Gateway session per
person, which would have forced both strategies to share one session. **That
was wrong.** The constraint is one session *per username*, not per person.

Verified empirically on 2026-11-11: both boxes authenticated
**simultaneously**, each reporting `competing: false`, on different IBKR
servers, each seeing only its own account. Separate paper usernames
(`ryanzhxu8paper`, `ryanzhxupaperquant`) get fully independent sessions.

So the original two-independent-boxes plan stands: each strategy gets its
own box, session, account, capital, and kill switch. No session sharing and
no cold-standby compromise needed.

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

## Running the strategy

The runner is a single short-lived process, `runner/run.py`, invoked once
per day. It is `python3`-standard-library-only by design, so it runs
against system Python with no virtualenv, locally or on a box.

### Dry-run, locally

```bash
ROBOFOLIO_DRY_RUN=true \
ROBOFOLIO_DB_PATH=/tmp/robofolio.db \
python3 -m runner.run --once
```

`ROBOFOLIO_DB_PATH` is required — the runner refuses to run without
durable state to write decisions to. Without a reachable IBKR gateway
(there is none on a dev machine), the run exits through the degraded
gate ("gateway session is not authenticated") with exit code 1 — that is
the expected, correct result off the box, not a bug. It still writes a
decision row and logs readably; it never reaches the order endpoint.

### Dry-run, on the box

After `deploy/install.sh` has put `runner/` on the box and installed the
cron entry (see `deploy/robofolio.cron`), the box runs the same command
automatically at 15:00 UTC, with its configuration sourced from `~/.env`.
To run it by hand for a one-off check:

```bash
ssh ubuntu@<box> 'cd ~/robofolio && set -a && . ~/.env && set +a && python3 -m runner.run --once'
```

### Promoting dry-run to live

`Config.dry_run` (`runner/config.py`) defaults to `True`. The **only** way
to go live is setting `ROBOFOLIO_DRY_RUN` to exactly the string `"false"`
in `~/.env` on the box. Any other value — unset, misspelled, `"False"`,
`"0"` — stays in dry-run. This is deliberate: the failure mode of silently
staying in dry-run is far safer than the failure mode of silently going
live, so the check is an exact match on the one string that means "live,"
not a loose truthy/falsy parse.

Do not flip this switch until:
- The dry-run's decision log has actually been read, over enough days to
  judge whether the strategy's choices look sane (a human judgement call,
  not a fixed timer).
- `broker.live_positions`' field names are confirmed (see caveat 3 below).

### Clearing a tripped halt

The kill switch (`runner/killswitch.py`) is **deliberately sticky**: once
drawdown reaches the configured limit, `trip()` writes `halt_flag` to the
`state` table and nothing in this codebase ever clears it. Clearing it is
a manual operator procedure on purpose, so a human has to look at *why* it
tripped before trading resumes.

To clear it, after you understand the cause:

```bash
sqlite3 "$ROBOFOLIO_DB_PATH" "DELETE FROM state WHERE key IN ('halt_flag', 'halt_reason');"
```

Clearing the halt without first understanding why it tripped defeats the
mechanism — the kill switch exists precisely to stop trading until a human
has done that, not to be cleared reflexively so the runner can resume.

### Caveats that must travel with any results discussion

1. **Dry-run fills are optimistic.** The shadow portfolio records a
   simulated fill at the limit price it would have used, as if the order
   always filled in full. Real fills can differ or not happen at all.
2. **Opens are funded only from settled cash.** A close decided today
   never funds a buy today, because a same-day DAY limit sell priced off
   yesterday's close often does not fill. So a fully-invested book takes
   **two runs** to rotate — sell today, buy next run — by design; the
   alternative considered and rejected was funding opens from the
   account's unallocated capital.
3. **`broker.live_positions`' field names are unverified.** The endpoint
   path (`/portfolio/{account_id}/positions/0`) is confirmed reachable,
   but no open position has ever existed on either paper account to
   confirm that its rows actually use `ticker` and `position` as field
   names. Confirm this against a real, non-empty position before
   promoting to live — see the live-mode fallback behavior described in
   `runner/run.py`'s module docstring for what happens if the field names
   are wrong (the submitted quantity stands and the discrepancy is logged
   loudly, rather than the book being silently wiped).
