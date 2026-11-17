# Research machine setup

For the Mac mini (Late 2014, 2.6 GHz i5, 8 GB). Written 2026-11-16, before
the hardware arrived, so tomorrow is execution rather than design.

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

## Install Linux, not an old macOS

A Late 2014 mini officially tops out at **macOS Monterey (12)**, and
Homebrew no longer ships prebuilt bottles that far back — Python, numpy
and pandas would build from source.

Ubuntu Server LTS (x86_64) sidesteps that entirely and makes this machine
match the Oracle boxes, so the same steps work in both places and nothing
is Mac-specific. Desktop is unnecessary; this will be driven over ssh.

## Steps

### 1. Base system

```bash
sudo apt update && sudo apt install -y python3 python3-venv python3-pip git curl
python3 --version        # 3.12 preferred, to match the trading boxes
```

Pin the Python version to whatever the Oracle boxes run (3.12.3 as of
writing). Not because research needs it, but because a reconciliation
between the pandas path and the stdlib path is meaningless if the two run
different interpreters.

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
python3 tools/restore_corpus.py --list-datasets
# expect: full-us-common-v1   4632 objects   <- default
```

### 3. Repository

```bash
git clone git@github.com:ryanzhxu/robofolio.git && cd robofolio
make test            # expect 374 passing, no network, ~0.03s
```

If `make test` needs the network or takes more than a second, something is
wrong — the unit suite is hermetic by design.

### 4. Restore the corpus from R2

```bash
python3 tools/restore_corpus.py --dest "$ROBOFOLIO_CORPUS_DIR" --verify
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
python3 -m venv ~/research && source ~/research/bin/activate
pip install pandas yfinance
```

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
