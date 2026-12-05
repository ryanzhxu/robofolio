# Research machine setup

For the Mac mini (Late 2014, 2.6 GHz i5, 8 GB). Written 2026-11-16 before
the hardware arrived; revised 2026-11-19 against the machine as actually
configured, which differs from the plan in one important way — see
"Linux was not installed, and does not need to be".

## As-built, measured 2026-11-19 over ssh

    host         mac-mini.local      ssh `mini-home`, key auth already works
    os           macOS 12.7.6 (Monterey), Darwin 21.6.0, x86_64
    cpu/mem      4 logical cores, 8 GB
    disk         439 GB free of 466 GB        (corpus is 1.6 GB)
    python       3.9.6 (Command Line Tools)   -- too old, see below
    homebrew     not installed
    uptime       1d 22h at time of check

Reachable, always on, and roomy. Two things stand between it and running
this repository, and neither is the operating system.

## Reaching the mini

Two routes, named after **where you are** when you use them — because
that is the thing you always know. You may not know whether Tailscale is
currently up; you do know whether you are home. Rewritten 2026-12-05.

    ssh mini-home      you are on the same Wi-Fi as the mini
    ssh mini-outside   you are away from home

There are only these two routes. `mac-mini.local` also has an entry, but
it is a safety net rather than a route: it is the machine's real
hostname, so someone will eventually type it, and without the entry ssh
would fall through to mDNS with the wrong username and fail with an
authentication error that looks like a permissions problem. Earlier
versions carried `mini`, `mini-lan`, `mini-wifi` and `mac-mini` as well,
which added names without adding ways in.

`mini-home` needs nothing but both machines on the same Wi-Fi: no
internet, no account, no third party. Measured 2026-12-05, the mini is on
**Wi-Fi** (en1, SSID `NOVUS-E783`, 192.168.1.168) with Ethernet
**inactive** — there is no cable. Prefer the name over the address; the
address is a DHCP lease and the name follows it. Use this route at home,
and for bulk transfers: a corpus restore moves 1.6 GB per vintage.

`mini-outside` needs the Tailscale app running on **both** ends. A
tunnel has two.

**Bare `mini` was deliberately removed.** It used to alias `mini`,
`mac-mini` *and* `mac-mini.local` to the Tailscale name, and that last
alias overrode mDNS — so even the correct local name was rewritten to the
tailnet name and failed whenever Tailscale was not running on the laptop,
which is most of the time. It surfaced as a DNS error that said nothing
about the cause. A name that cannot say how it connects silently means
"the broken route"; naming the mechanism makes a failure self-explaining.

Avoid the word "LAN" here. Wi-Fi *is* a local area network, but the term
is widely read as "the Ethernet cable", and that ambiguity is what made
the previous `mini-lan` name worse than useless.

**One asymmetry worth knowing, because it is a lockout risk.** If the
laptop is off the tailnet you fix it in seconds by opening Tailscale. If
the *mini* is off the tailnet and you are away from home you cannot fix
it, because fixing it means reaching it — the mini sits behind the router
on a private address with no port forwarding. So leave Tailscale running
on the mini. As of 2026-12-05 it is up (`mac-mini 100.75.110.67`, idle).

## What this machine is for, and what it must not do

**For:** backtesting and research — pandas, yfinance, the price corpus, and
anything that needs third-party libraries or more than a few hundred MB of
memory.

**Not for:** the live trading path. That stays on the Oracle boxes. They
need uptime and IBeam session continuity, and a home machine adds power,
network and ISP as failure modes for a process that must not miss a
10:00 ET slot. Research is batch and restartable; trading is not.

## Why 8 GB is enough

Measured on the real corpus 2026-11-16: 300 symbols' closes load in 1.3s
using ~11 MB, so all 4,635 is **~167 MB and ~21 seconds**. pandas float64
frames run 2–3× that; full OHLCV maybe 2–3 GB. Against 8 GB that is
15–50× headroom, and the work is file I/O rather than compute, so the
dual-core i5 is not the constraint.

For contrast, the Oracle boxes have **954 MB total and ~475 MB free** —
which is correct for a stdlib runner plus an IBeam container, and is why
`runner/bars.py` is stdlib-only. The live path fits that envelope; research
does not have to.

## Linux was not installed, and does not need to be

The original plan was Ubuntu Server, on the reasoning that a Late 2014
mini tops out at Monterey and Homebrew no longer bottles that far back,
so numpy and pandas would build from source. **The premise was right and
the conclusion was wrong: Homebrew is not in the path at all.**

Checked on the machine 2026-11-19 — PyPI still publishes
`macosx_10_9_x86_64` wheels, and they resolve on Monterey today:

```
pandas-2.3.3-cp39-cp39-macosx_10_9_x86_64.whl
numpy-2.0.2-cp39-cp39-macosx_10_9_x86_64.whl
```

So `pip install pandas` is a download, not a build, and the reason to
reinstall the OS evaporates. Monterey stays.

### The one real blocker: Python 3.9 cannot run this repository

Not a preference. `runner/` and `tools/` annotate with PEP 604 unions
(`set[str] | None`), which Python evaluates at function-definition time,
so a 3.9 interpreter raises `TypeError` on import rather than failing a
test. `tools/restore_corpus.py` — the first thing this machine needs to
run — is one of those files.

3.12 also happens to match the Oracle boxes, which matters for a
different reason: a reconciliation between the pandas path and the stdlib
path is meaningless if the two run different interpreters.

Install it from python.org rather than Homebrew, which works headless:

```bash
ssh mini-home
cd /tmp
curl -LO https://www.python.org/ftp/python/3.12.8/python-3.12.8-macos11.pkg
sudo installer -pkg python-3.12.8-macos11.pkg -target /
/usr/local/bin/python3.12 --version      # expect 3.12.8
```

The `macos11` installer is the universal2 build and supports macOS
10.13+, so Monterey is well inside its range. Use the full path or add
`/usr/local/bin` ahead of the CLT python in `PATH`; do not replace the
system `python3`.

**3.12.8 specifically, and it is not an arbitrary pin.** 3.12 entered
security-fix-only phase after it, so 3.12.9 and later are source
releases with no macOS installer — verified 2026-11-19, those URLs
return 404. 3.12.8 is the newest 3.12 obtainable as a pkg.

## Steps

### 1. Base system

Git comes with the Command Line Tools, already present. After the Python
install above there is nothing else to add.

### 2. Credentials

```bash
# ~/.env on this machine, never in git
export CLOUDFLARE_API_TOKEN=...       # R2 read on finance-research-data
export CLOUDFLARE_ACCOUNT_ID=d44dbde9f9651ba103e8df4204017aec
export ROBOFOLIO_CORPUS_DIR=$HOME/corpus/free_price
```

A token, not `wrangler`. `wrangler` authenticates through an interactive
browser OAuth flow that cannot complete over ssh — which is the whole
reason `tools/restore_corpus.py` uses the REST API.

The token needs **R2 read** on `finance-research-data`. Verify before
relying on it:

```bash
python3.12 tools/restore_corpus.py --list-datasets
# expect: full-us-common-v1   4632 objects   <- default
```

### 3. Repository

```bash
git clone git@github.com:ryanzhxu/robofolio.git && cd robofolio
make test            # expect 434 passing, no network, ~0.05s
```

If `make test` needs the network or takes more than a second, something is
wrong — the unit suite is hermetic by design.

The `Makefile` calls bare `python3`, which on this machine is the
Command Line Tools 3.9. Put the new interpreter first for the session,
or the suite fails on import rather than on a test:

```bash
export PATH=/usr/local/bin:$PATH
python3 --version        # must say 3.12.8, not 3.9.6
```

### 4. Restore the corpus from R2

```bash
python3.12 tools/restore_corpus.py --dest "$ROBOFOLIO_CORPUS_DIR" --verify
```

~1.6 GB over 4,632 objects. Resumable: re-run after an interruption and
anything already present at the right size is skipped. `--verify`
re-downloads a sample and compares **content**, not size — size is how the
restore decides what to skip, so verifying by size would only confirm its
own assumption.

Do **not** copy the corpus from the laptop. R2 is the canonical copy and is
verified byte-identical; copying from a laptop reintroduces the single
location this setup exists to remove.

### 5. The acceptance test

This is the step that proves the machine is actually set up, and it is more
than a smoke test:

```bash
make contract
```

On a machine **with** the corpus this runs **16 checks**, including the
corpus-agreement ones that assert the stdlib reader and the pandas corpus
agree on the shape of history — the ratio between them must not drift, and
day-over-day returns must match to five decimal places.

On a machine **without** the corpus those skip. So:

- 16 passed, 0 skipped → set up correctly
- 13 passed, 1 skipped → the corpus is not where `ROBOFOLIO_CORPUS_DIR`
  points
- any failure in `TestCorpusAgreement` → the two halves disagree about
  history, which would silently invalidate every backtest. Stop and
  investigate; do not work around it.

### 6. Research environment (third-party libraries allowed here)

```bash
python3.12 -m venv ~/research && source ~/research/bin/activate
pip install pandas yfinance
```

Wheels, not builds — see the Monterey note above.

**The venv is the boundary.** Research may use anything; `runner/` may not.
That split is what lets the live path stay stdlib-only on a 475 MB box
while research uses pandas on 8 GB. If a `pip install` ever becomes
necessary inside `runner/`, the invariant has broken and the Oracle boxes
will not run the code.

### 7. Optional: the monorepo, for the existing backtest code

```bash
git clone git@github.com:<...>/finance-monorepo.git
```

Caution, and this is why it is last: that repository's working tree on the
laptop sits on `archive/prod-cutover-wip-2026-10-11`, `main` is ~264 files
and 42k insertions behind the code actually running in production, and the
deploy workflows exist only on an unmerged feature branch. Establish which
branch you want **before** cloning for research, or you will be
backtesting against a different engine than production runs. See
`docs/superpowers/specs/2026-11-15-near-support-buy-zone-screen-design.md`.

## There is a bigger free box already in the Oracle account

Checked 2026-11-19 with the `oci` CLI against both tenancies (see
`~/Developer/ORACLE-CLOUD-ACCOUNTS.md`). The Ampere A1 pool, which that
inventory recorded as unused and often unavailable, **has host capacity
in Toronto right now**:

    tenancy    A1 service limit     A1 in use   E2.1.Micro
    Toronto    41 OCPU / 277 GB     0 / 0       1 of 2 used
    Tokyo       2 OCPU /  12 GB     0 / 0       1 of 2 used

`VM.Standard.A1.Flex` is provisionable in Toronto today, which is the
part that is usually blocked — this is why `personal-vpn` fell back to
E2.1.Micro in the first place.

**The limit is not the free allowance.** Oracle Always Free covers 4
OCPU / 24 GB of A1 per tenancy; the 41/277 figure is the tenancy's
service limit, and the CLI does not expose whether this tenancy is
Always Free or pay-as-you-go. Anything beyond 4 OCPU / 24 GB may bill.
Confirm in the console before provisioning, and size to 4/24.

### What that is worth, and what it is not

For *research*, not much: 4 OCPU / 24 GB is three times this mini's
memory, but the measured requirement is ~167 MB stdlib and 2–3 GB with
pandas, so 8 GB was never the constraint. The mini is sufficient and is
already standing.

For the **live** path the answer was "probably, the 954 MB envelope is
tight" — until it was measured. It is not tight. Both boxes, 2026-11-19:

    box                     total   used   available   oom kills   ibeam
    autotrade-signal-ca     954 MB  484    469 MB      0           up 8d, 0 restarts
    autotrade-quant-ca      954 MB  459    494 MB      0           up 8d, 0 restarts

Host uptime 3 weeks 4 days on both, zero OOM events in `dmesg`, zero
container restarts. A runner plus IBeam in Docker fits this box with
~50% headroom and has never once been squeezed.

So **migrating the live path to A1 solves a problem that does not
exist**, and the stdlib-only invariant it would relax is not a cost
being paid — it is the thing keeping a trading box free of dependency
drift and `pip` failures at 10:00 ET.

Two further points, because the obvious objection ("test it in parallel
first") does not survive contact either:

- **A parallel box is not parallel.** IBKR permits one session per
  *username* — already learned the hard way and recorded in
  `HANDOFF.md`. A second gateway authenticating as `ryanzhxu8paper`
  logs the live one out. The only safe version of this test is to move
  the **quant** box, which currently executes nothing, or to obtain a
  third paper username.
- **A1 is aarch64**, and whether IBeam publishes an arm64 manifest is
  unverified. The IBKR gateway underneath is Java and so portable in
  principle, which is an argument, not evidence.

The trigger that would change this: a single OOM kill, an IBeam restart
that is not explained by a deliberate deploy, or `available` dropping
below ~200 MB. Until then this stays a recorded option, not a plan.

## Once it is up

- Run `tools/archive_corpus.py` here, not on the laptop, so the
  pre-refresh snapshot lives on the always-on machine.
- The first real task is the quant backtest described in
  `docs/superpowers/specs/2026-11-16-quant-strategy-design.md`. Its
  critical-path question — where daily bars come from — is answered:
  `runner/bars.py` for live, this corpus for depth.
- Before refreshing the corpus, confirm the refresh writes
  `full-us-common-v2` rather than over `v1`. Adjusted prices are
  retroactively restated on every dividend (measured: PFE 3.2%), so
  overwriting `v1` silently destroys the reproducibility of anything
  measured against it.
