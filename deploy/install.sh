#!/usr/bin/env bash
#
# Installs the daily paper trading runner onto one box.
#
# This script is meant to be *read* before it is changed. As of
# 2026-12-20 it is also run unattended: .github/workflows/deploy.yml
# invokes it against both boxes on every merge to main, after re-running
# the suite on the merged tree. Running it by hand still works and is
# still the way to deploy a branch, or to redeploy without a commit.
#
# What that means for edits here: a mistake in this file now reaches two
# live boxes without anyone reading its output first.
#
# What it does, in order:
#   1. rsyncs runner/ to ~/robofolio/runner/ on the target box over ssh,
#      plus research/data/ -- the sector labels, and tools/ -- the
#      broker-reconciliation recovery scripts, which can only run on the
#      box itself because they need its local IBKR gateway. The project
#      stays stdlib-only (Python 3.12, no third-party packages, no venv --
#      the target box does not have python3-venv installed and does not
#      need it); what is copied from research/ is a JSON file, never any
#      of its pandas-dependent code.
#
#      The labels are not optional for the quant book: runner/sectors.py
#      reads research/data/sic_sectors.json, and without it every quant
#      run degrades with "no sector labels" rather than trading. The
#      signal book does not read them and is unaffected either way.
#   2. Copies deploy/ to the box, then merges the selected cron file's
#      BEGIN/END-marked block into the target user's own crontab,
#      replacing a prior copy of *that* block if one is there. Every
#      other existing crontab entry, including the other book's block
#      and any standalone probe block, is left untouched.
#   3. Prints a reminder of what to configure on healthchecks.io and in
#      ~/.env and ~/.env.<arm> on the box. It never reads, prints, copies,
#      or logs any secret value -- ROBOFOLIO_* configuration and the
#      IBEAM_* gateway secrets live in those files on the box (per the
#      task brief and deploy/env.arm.example), and this script does not
#      touch either of them.
#
# Usage:
#   deploy/install.sh user@host [cron-file]
#
# The cron file selects which book the box runs, and defaults to the
# signal one:
#   deploy/install.sh ubuntu@<signal-box>
#   deploy/install.sh ubuntu@<quant-box> robofolio-quant.cron
#
# The two files use *different* marker lines, which is what lets each
# box be re-deployed without disturbing the other's block -- and what
# stops a mistaken argument from silently converting one box into the
# other. Installing the wrong file would point a box at the wrong
# strategy, so the marker is read back out of the chosen file rather
# than hardcoded.
#
# Safe to re-run: rsync only copies changed files, and the crontab merge
# is idempotent -- running it twice leaves exactly one robofolio block,
# because the merge deletes any prior block bounded by the
# "# >>> robofolio managed block >>>" / "# <<< robofolio managed block <<<"
# marker lines before appending the current one.

set -euo pipefail

HOST="${1:?usage: deploy/install.sh user@host [cron-file]}"
CRON_FILE="${2:-robofolio.cron}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ ! -f "${SCRIPT_DIR}/${CRON_FILE}" ]]; then
  echo "no such cron file: deploy/${CRON_FILE}" >&2
  exit 2
fi

# The marker lines come out of the file itself. Hardcoding them would
# mean a new cron file silently reusing the old one's markers, and the
# merge would then delete the other book's block.
BEGIN_MARKER="$(head -n 1 "${SCRIPT_DIR}/${CRON_FILE}")"
END_MARKER="$(grep -m1 '^# <<<' "${SCRIPT_DIR}/${CRON_FILE}")"
if [[ -z "${BEGIN_MARKER}" || -z "${END_MARKER}" ]]; then
  echo "deploy/${CRON_FILE} is missing its >>> / <<< marker lines" >&2
  exit 2
fi
echo "==> Target ${HOST}, cron file deploy/${CRON_FILE}"
echo "    block: ${BEGIN_MARKER}"

echo "==> Copying runner/ to ${HOST}:~/robofolio/runner/"
# rsync will not create a missing *parent* of its destination, so on a first
# install ~/robofolio does not exist yet and the transfer fails. Create the
# path first, as step 2 below already does for robofolio/deploy.
ssh "${HOST}" "mkdir -p robofolio/runner"
rsync -av --exclude='__pycache__' --exclude='*.pyc' \
  "${SCRIPT_DIR}/../runner/" "${HOST}:robofolio/runner/"

echo "==> Copying research/data/ to ${HOST}:~/robofolio/research/data/"
# Data, not code. runner/sectors.py reads the sector labels from here,
# and reads them by path precisely so that runner/ never imports from
# research/ -- which is free to depend on pandas and would break the
# stdlib-only invariant the boxes rely on.
ssh "${HOST}" "mkdir -p robofolio/research/data"
rsync -av "${SCRIPT_DIR}/../research/data/" "${HOST}:robofolio/research/data/"

echo "==> Copying deploy/ to ${HOST}:~/robofolio/deploy/"
# The whole directory, not just the cron file: the cron entries invoke
# mail_run.sh and the probe scripts, so syncing only robofolio.cron would
# schedule jobs whose commands do not exist on the box.
ssh "${HOST}" "mkdir -p robofolio/deploy"
rsync -av --exclude='__pycache__' --exclude='*.pyc' \
  "${SCRIPT_DIR}/" "${HOST}:robofolio/deploy/"
ssh "${HOST}" "chmod +x robofolio/deploy/*.sh"

echo "==> Copying tools/ to ${HOST}:~/robofolio/tools/"
# tools/rebuild_book.py reconciles the book against the broker (or, for a
# recovery too late for the broker's own trade window, against the local
# fills table) and needs the IBKR gateway on the box's own localhost -- so
# the box is the only place it can run, and it had never been copied here.
# It imports runner.broker, runner.signals, runner.store and runner.config,
# which already arrive via the runner/ sync above, so this is code like
# runner/ and deploy/, not data like research/data/: same excludes.
ssh "${HOST}" "mkdir -p robofolio/tools"
rsync -av --exclude='__pycache__' --exclude='*.pyc' \
  "${SCRIPT_DIR}/../tools/" "${HOST}:robofolio/tools/"

echo "==> Installing the cron block on ${HOST}"
# Everything in this remote command runs on the box, not locally: it is
# single-quoted so this shell never expands $HOME, $tmp, etc. itself.
# The merge removes any prior block between the marker lines (a no-op on
# a first install, where crontab -l has nothing) before appending the
# current robofolio.cron content, so a re-run replaces rather than
# duplicates the entry.
# Passed as positional arguments to `bash -s`, not as an env prefix.
# ssh concatenates its arguments into one command string, so an
# assignment written before the script would apply only to the script's
# first word instead of being exported to it.
ssh "${HOST}" "bash -s -- '${CRON_FILE}' '${BEGIN_MARKER}' '${END_MARKER}'" <<'REMOTE'
set -euo pipefail
cron_file="$1"; begin="$2"; end="$3"
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
# Deleted by literal marker rather than by pattern, and the markers come
# from the chosen file -- so this can only ever remove the block it is
# about to replace, leaving the other book's block and any standalone
# probe block alone.
crontab -l 2>/dev/null > "$tmp.old" || : > "$tmp.old"
awk -v b="$begin" -v e="$end" \
  '$0 == b {skip=1} skip==0 {print} $0 == e {skip=0}' "$tmp.old" > "$tmp"
rm -f "$tmp.old"
cat "$HOME/robofolio/deploy/$cron_file" >> "$tmp"
crontab "$tmp"
REMOTE

echo "==> Done."
echo
echo "Remaining manual steps (not done by this script, and no secret is printed above):"
echo "  1. On ${HOST}, confirm ~/.env has the shared IBEAM_*/ROBOFOLIO_*"
echo "     secrets, and that THIS arm has its own ~/.env.<arm> -- copy"
echo "     deploy/env.arm.example and fill it in. ROBOFOLIO_DB_PATH goes"
echo "     in ~/.env.<arm>, not ~/.env; leaving it in both lets whichever"
echo "     is sourced last silently win."
echo "  2. Create ONE CHECK PER ARM at https://healthchecks.io (free tier)"
echo "     and set ROBOFOLIO_HEALTHCHECK_URL in ~/.env.<arm> -- per arm,"
echo "     not in the shared ~/.env. One check for two arms means a"
echo "     silently dead arm is masked by its box-mate's OK ping, and one"
echo "     schedule cannot match two run times. Give each check the SAME"
echo "     schedule as THAT arm's cron line above, as a cron expression in"
echo "     UTC -- not a plain period. The quant runner is weekdays-only,"
echo "     so 'every 1 day' false-alarms every weekend, and a switch that"
echo "     cries wolf weekly is worse than none."
echo "  3. ATTACH A NOTIFICATION CHANNEL to the check, in the browser --"
echo "     the ping URL cannot do this and neither can the API. A check"
echo "     with no channel pings happily and tells nobody; both boxes sat"
echo "     that way until 2026-12-05. Confirm it by sending a /fail ping,"
echo "     waiting for the alert, then clearing it with a plain ping."
echo "  4. Verify with: ssh ${HOST} crontab -l"
