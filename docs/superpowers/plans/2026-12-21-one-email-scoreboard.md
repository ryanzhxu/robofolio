# One-Email Scoreboard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One daily email showing every arm side by side, working with the two
arms that exist today, so a third and fourth arm become rows rather than
inboxes.

**Architecture:** Each box gains a tiny self-report that prints one arm's
summary as JSON from its own `runs` table. The quant box's digest collects
its box-mate's reports over SSH through a forced command, renders them as a
scoreboard above its existing per-arm detail, and mails once. The signal box
stops mailing a digest and instead runs an independent dead-man ping, so a
dead collector is still noticed.

**Tech Stack:** Python 3.12, standard library only, `sqlite3`, `unittest`,
`subprocess` + `ssh` for transport.

**Spec:** `docs/superpowers/specs/2026-12-19-four-arm-comparison-design.md`
— sections "The one email" and "Order of work". **This plan deliberately
reorders that spec**: the scoreboard was step 9, after both new arms. See
below.

## Why this comes first now

The spec put the scoreboard last. That ordering creates a window with no good
option: `deploy/daily_digest.py` renders exactly one book (`gather` reads a
single `cfg.db_path`, and its cron line sources one `~/.env.<arm>`), so an
arm that lands before the scoreboard either gets its own digest cron line —
**four emails, which the user explicitly rejected** — or no email at all,
trading unobserved.

Building it against today's two arms also *proves* it before any new arm
depends on it, and makes `trend` and `value` pure additions.

## Global Constraints

- `runner/` and `deploy/` are **stdlib-only**, Python 3.12. No new
  dependencies. `deploy/` may use `subprocess`; it already shells out
  nowhere, so this is new but permitted.
- **Verify on Python 3.12**: `python3.12 -m unittest discover -s tests`. The
  dev machine runs 3.15, where PEP 649 hides import-time errors.
- **Nothing the digest renders may exceed `daily_digest.WIDTH` columns.**
  The constant is **31** (`deploy/daily_digest.py:232`). Note that
  `tests/test_digest.py`'s own comments say "36-column budget" while the
  assertion uses `WIDTH` — the comments are stale, the constant governs, and
  31 is the stricter of the two. Reference `daily_digest.WIDTH`, never a
  literal. The assertion runs against the *assembled* message; per-block
  tests have passed while the header overflowed.
- **A digest that raises sends nothing, and nothing is worse than a gap.**
  Every lookup in `gather` is individually guarded. Peer collection must
  degrade, never raise.
- **An email that looks complete when an arm is missing is an anti-goal.**
  A stale or unreachable arm must be visibly stale, and must put a marker in
  the subject line — the subject is the only part read every day.
- The collector **reads** peer arms; it never writes to a peer database and
  never opens one outside `mode=ro`.
- The codebase explains *why* in comments, not *what*.

## Review Focus

1. **An unreachable box-mate.** SSH down, key rejected, forced command
   missing. The email must still send, with that arm marked stale and the
   subject saying so. Pinned in Task 2.
2. **An arm that ran but wrote no equity.** `runs` rows are written in two
   halves that upsert; a skipped day leaves a row with no mark. The
   scoreboard must distinguish "did not run" from "ran and recorded
   nothing". Pinned in Task 1.
3. **Column overflow with four arms and six-figure equities.** `103,589.15`
   is 10 characters before any label. Four rows plus a header must fit
   `WIDTH`. Pinned in Task 2.
4. **The quant arm's allocation is temporarily 110,000**, not 100,000, so a
   `since` figure computed against allocation understates it until that is
   restored (~2026-12-24). The scoreboard must state what `since` is
   measured against rather than leaving it inferred. Pinned in Task 2.
5. **The collector becomes the single point of failure for the only email.**
   Task 3 exists entirely for this, and must be verified by a real send, not
   a configured one. Pinned in Task 3.

---

## File Structure

| File | Responsibility |
|---|---|
| `deploy/arm_summary.py` (create) | print one arm's summary as JSON, from its own `runs` + `state` |
| `deploy/daily_digest.py` (modify) | collect peers, render the scoreboard, mark stale arms |
| `deploy/deadman.py` (create) | the signal box's independent "the digest did not arrive" ping |
| `deploy/robofolio.cron`, `deploy/robofolio-quant.cron` (modify) | drop the signal digest, add the dead-man and the reporter's key |
| `tests/test_digest.py`, `tests/test_arm_summary.py`, `tests/test_deadman.py` | tests |
| `HANDOFF.md`, the spec's "Order of work" | record the reordering and the new mail topology |

---

### Task 1: An arm reports itself

**Files:**
- Create: `deploy/arm_summary.py`
- Test: `tests/test_arm_summary.py`

**Interfaces:**
- Consumes: `runner.config.load_config`, the `runs` table
  (`run_date, status, equity, high_water_mark, uninvested, positions`) and
  the `state` table (`uninvested`, `high_water_mark`, `halt_flag`).
- Produces: `summary(conn, cfg) -> dict` and a `main()` printing it as one
  JSON object on stdout. Keys: `book`, `allocation`, `equity`, `uninvested`,
  `positions`, `run_date`, `status`, `halted`, `closed_dates`.

`allocation` comes from the arm's own environment, which is why this runs
*on* the box with `~/.env.<arm>` sourced rather than being computed centrally.

`closed_dates` is the count of distinct dates on which this arm closed at
least one position (`fills` where `side='SELL'` and `realized_pnl` is not
null). It is the scoreboard's honesty mechanism and **must be labelled by
what it counts, not as "periods"** — for an arm whose positions open and
close as a cohort it approximates a holding period; for a staggered arm it
does not.

- [ ] **Step 1: Write the failing tests**

```python
def test_summary_reports_the_arms_own_allocation(self):
    cfg = load_config({"ROBOFOLIO_BOOK": "quant", "ROBOFOLIO_ALLOCATION_USD": "110000"})
    self.assertEqual(arm_summary.summary(self.conn, cfg)["allocation"], "110000")

def test_a_book_that_never_ran_reports_no_run_date(self):
    self.assertIsNone(arm_summary.summary(self.conn, cfg_quant)["run_date"])

def test_a_run_that_recorded_no_equity_is_distinguishable_from_no_run(self):
    """`runs` upserts in two halves; a skipped day leaves a row with no mark."""
    store.log_run_mark(self.conn, "2026-12-20", equity=None, ...)
    s = arm_summary.summary(self.conn, cfg_quant)
    self.assertEqual(s["run_date"], "2026-12-20")
    self.assertIsNone(s["equity"])

def test_a_halted_book_says_so(self):
    killswitch.trip(self.conn, "drawdown")
    self.assertTrue(arm_summary.summary(self.conn, cfg_quant)["halted"])

def test_closed_dates_counts_dates_not_positions(self):
    """Two closes on one date is one date."""

def test_main_prints_one_json_object_and_nothing_else(self):
    """The collector parses stdout; a stray print breaks it."""
```

- [ ] **Step 2: Run them to verify they fail**

Run: `python3.12 -m unittest tests.test_arm_summary -v`
Expected: FAIL — no module `deploy.arm_summary`.

- [ ] **Step 3: Implement `summary` and `main`**

Print **only** the JSON object. Anything else on stdout corrupts the
collector's parse, and this script's entire contract is that its stdout is
machine-read.

- [ ] **Step 4: Run the full suite on 3.12**

- [ ] **Step 5: Commit**

```bash
git add deploy/arm_summary.py tests/test_arm_summary.py
git commit -m "feat: an arm can report its own standing as JSON"
```

---

### Task 2: The collector and the scoreboard

**Files:**
- Modify: `deploy/daily_digest.py`
- Test: `tests/test_digest.py`

**Interfaces:**
- Consumes: Task 1's JSON shape; a new `ROBOFOLIO_PEER_ARMS` naming each
  peer as `host:arm` (e.g. `40.233.110.191:signal`).
- Produces:
  - `collect_arms(local: dict, peers: Sequence[str], runner=subprocess.run) -> list[dict]`
    — every arm's summary, with unreachable ones carrying
    `{"book": ..., "unreachable": True}`. **Never raises.**
  - `scoreboard_section(arms: Sequence[dict], today: str) -> list[str]`

- [ ] **Step 1: Write the failing tests**

```python
def test_an_unreachable_peer_still_renders_a_row(self):
    arms = daily_digest.collect_arms(local, ["1.2.3.4:signal"], runner=refuses)
    self.assertTrue(arms[1]["unreachable"])

def test_an_unreachable_peer_does_not_raise(self):
    """A digest that raises sends nothing, which is worse than a gap."""

def test_a_stale_arm_shows_its_run_date_instead_of_equity(self):
    rows = daily_digest.scoreboard_section([stale_arm], today="2026-12-21")
    self.assertTrue(any("2026-12-19" in r for r in rows))

def test_a_stale_or_unreachable_arm_marks_the_subject(self):
    """The subject is the only part read every day."""

def test_the_scoreboard_states_what_since_is_measured_against(self):
    rows = daily_digest.scoreboard_section(arms, today="2026-12-21")
    self.assertTrue(any("allocation" in r for r in rows))

def test_four_arms_with_six_figure_equities_fit_the_column_budget(self):
    rows = daily_digest.scoreboard_section(four_big_arms, today="2026-12-21")
    self.assertEqual([r for r in rows if len(r) > daily_digest.WIDTH], [])
```

- [ ] **Step 2: Run them to verify they fail**

- [ ] **Step 3: Implement `collect_arms` and `scoreboard_section`, and place the scoreboard above the existing detail**

Transport is `ssh <host> arm-summary` against a key pinned in the peer's
`authorized_keys` with `command="..."`, so the credential can do nothing but
print that JSON. Give `subprocess.run` a timeout — an SSH that hangs must
become an unreachable arm, not a digest that never sends.

The local arm comes from the existing `gather`, not over SSH.

- [ ] **Step 4: Run the full suite on 3.12**, including the assembled-message
      column assertion.

- [ ] **Step 5: Commit**

```bash
git add deploy/daily_digest.py tests/test_digest.py
git commit -m "feat: one email, every arm as a row"
```

---

### Task 3: The signal box's dead-man ping

**Files:**
- Create: `deploy/deadman.py`
- Test: `tests/test_deadman.py`

**Interfaces:**
- Consumes: `runner.notify.send`.
- Produces: `main()` — mails if the collector's digest has not been seen
  today.

This task exists because Task 2 makes the quant box the single point of
failure for the only email, and healthchecks.io **has never delivered an
alert on either box**. The signal box keeps a working mail path precisely so
something independent can say "the email you expect did not arrive."

**How it knows — decided, not left open.** The signal box gets its own
read-only forced command *on the quant box*, mirroring Task 1's channel in
the opposite direction, which prints the date the collector's digest last
completed. The dead-man SSHes, reads that date, and mails if it is not
today.

Two alternatives were rejected: having the collector *write* a marker onto
the signal box needs a credential that can write, and the whole point of the
forced command is that the key can only print; and having the signal box
infer from its own filesystem cannot work, because it has no way to know
whether an email it did not send arrived.

So both boxes end up with one pinned, read-only, single-purpose key on the
other. Nothing in either direction can do anything but print one line.

- [ ] **Step 1: Write the failing tests**

```python
def test_it_mails_when_todays_digest_was_never_seen(self):
def test_it_stays_silent_when_the_digest_arrived(self):
def test_it_mails_rather_than_raising_when_the_marker_is_unreadable(self):
    """An unreadable marker is indistinguishable from a dead collector, and
    the safe reading is 'dead'."""
```

- [ ] **Step 2–4: fail, implement, pass.**

- [ ] **Step 5: Commit**

---

### Task 4: Cutover

**Files:**
- Modify: `deploy/robofolio.cron`, `deploy/robofolio-quant.cron`,
  `HANDOFF.md`, `docs/superpowers/specs/2026-12-19-four-arm-comparison-design.md`

- [ ] **Step 1: Cron changes**

Signal box: **remove its digest line**, add the dead-man at 16:45 ET — after
the collector's 16:25, with enough margin for a slow SSH. Quant box: keep
its digest as the collector.

Do not unify the cron files and do not touch the marker-reading logic.

- [ ] **Step 2: Amend the spec's "Order of work"**

Record that the scoreboard and the dead-man moved ahead of both new arms,
with the reason: the digest renders one book, so an arm landing first forces
either four emails or an unobserved arm.

- [ ] **Step 3: HANDOFF — the mail topology changed**

Two emails became one, which box sends it, what the dead-man covers, and
that **a dead quant box now costs the only email**.

- [ ] **Step 4: Commit**

---

## After the plan

Deploy rides the merge. Then, before trusting it: confirm a real email
arrives with both arms as rows, and **verify the dead-man by actually
suppressing a digest** — a configured channel is not proof, and this project
has one alerting channel that has never once delivered.
