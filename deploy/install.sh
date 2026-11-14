#!/usr/bin/env bash
#
# Installs the daily paper trading runner onto one box.
#
# This script is meant to be *read* before it is run. Deploying is a
# separate decision a human makes -- nothing in this repo's automation
# runs it for you, and it is not executed as part of implementing it.
#
# What it does, in order:
#   1. rsyncs runner/ to ~/robofolio/runner/ on the target box over ssh.
#      Only that package is copied; nothing outside runner/ is needed on
#      the box, since the project is stdlib-only (Python 3.12, no
#      third-party packages, no venv -- the target box does not have
#      python3-venv installed, and does not need it).
#   2. Copies deploy/robofolio.cron to ~/robofolio/deploy/robofolio.cron
#      on the box, then merges just that file's BEGIN/END-marked block
#      into the target user's own crontab, replacing a prior robofolio
#      block if one is there. Every other existing crontab entry, if
#      any, is left untouched.
#   3. Prints a reminder of what to configure on healthchecks.io and in
#      ~/.env on the box. It never reads, prints, copies, or logs any
#      secret value -- ROBOFOLIO_* configuration and the IBEAM_* gateway
#      secrets already live in ~/.env on the box (per the task brief),
#      and this script does not touch that file at all.
#
# Usage:
#   deploy/install.sh user@host
#
# Example (the box this was written for):
#   deploy/install.sh ubuntu@40.233.110.191
#
# Safe to re-run: rsync only copies changed files, and the crontab merge
# is idempotent -- running it twice leaves exactly one robofolio block,
# because the merge deletes any prior block bounded by the
# "# >>> robofolio managed block >>>" / "# <<< robofolio managed block <<<"
# marker lines before appending the current one.

set -euo pipefail

HOST="${1:?usage: deploy/install.sh user@host}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> Copying runner/ to ${HOST}:~/robofolio/runner/"
# rsync will not create a missing *parent* of its destination, so on a first
# install ~/robofolio does not exist yet and the transfer fails. Create the
# path first, as step 2 below already does for robofolio/deploy.
ssh "${HOST}" "mkdir -p robofolio/runner"
rsync -av --exclude='__pycache__' --exclude='*.pyc' \
  "${SCRIPT_DIR}/../runner/" "${HOST}:robofolio/runner/"

echo "==> Copying deploy/ to ${HOST}:~/robofolio/deploy/"
# The whole directory, not just the cron file: the cron entries invoke
# mail_run.sh and the probe scripts, so syncing only robofolio.cron would
# schedule jobs whose commands do not exist on the box.
ssh "${HOST}" "mkdir -p robofolio/deploy"
rsync -av --exclude='__pycache__' --exclude='*.pyc' \
  "${SCRIPT_DIR}/" "${HOST}:robofolio/deploy/"
ssh "${HOST}" "chmod +x robofolio/deploy/*.sh"

echo "==> Installing the robofolio cron entry on ${HOST}"
# Everything in this remote command runs on the box, not locally: it is
# single-quoted so this shell never expands $HOME, $tmp, etc. itself.
# The merge removes any prior block between the marker lines (a no-op on
# a first install, where crontab -l has nothing) before appending the
# current robofolio.cron content, so a re-run replaces rather than
# duplicates the entry.
ssh "${HOST}" '
  set -euo pipefail
  tmp="$(mktemp)"
  trap "rm -f \"$tmp\"" EXIT
  crontab -l 2>/dev/null | sed "/^# >>> robofolio managed block >>>\$/,/^# <<< robofolio managed block <<<\$/d" > "$tmp" || true
  cat "$HOME/robofolio/deploy/robofolio.cron" >> "$tmp"
  crontab "$tmp"
'

echo "==> Done."
echo
echo "Remaining manual steps (not done by this script, and no secret is printed above):"
echo "  1. On ${HOST}, confirm ~/.env sets ROBOFOLIO_DB_PATH and the other"
echo "     ROBOFOLIO_* variables alongside the existing IBEAM_* secrets."
echo "  2. Create a check at https://healthchecks.io (free tier), schedule"
echo "     'every 1 day', grace period long enough to cover a late run, and"
echo "     set ROBOFOLIO_HEALTHCHECK_URL in ~/.env to the check's ping URL."
echo "  3. Verify with: ssh ${HOST} crontab -l"
