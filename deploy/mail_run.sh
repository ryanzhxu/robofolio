#!/usr/bin/env bash
#
# Run a command, append its output to a log, and email that same output.
#
# Wrapping rather than editing each probe keeps the mail concern in one
# place and keeps the probes pure: they print, and something else decides
# who reads it. A probe can still be run by hand with no mail side effect.
#
# Mail is observation, never control: this returns the command's own exit
# status regardless of whether the send worked. A broken mailbox must
# never make a healthy run look failed.
#
# Usage:
#   deploy/mail_run.sh "<subject>" <logfile> <command...>
#
# Expects ~/.env already sourced (ROBOFOLIO_RESEND_* and the rest).

set -uo pipefail

SUBJECT="${1:?usage: mail_run.sh <subject> <logfile> <command...>}"
LOGFILE="${2:?usage: mail_run.sh <subject> <logfile> <command...>}"
shift 2

OUTPUT="$("$@" 2>&1)"
STATUS=$?

printf '%s\n' "$OUTPUT" >> "$LOGFILE"

# Fold the exit status into the subject so a failure is visible without
# opening the mail.
if [ "$STATUS" -ne 0 ]; then
  SUBJECT="$SUBJECT [exit $STATUS]"
fi

printf '%s' "$OUTPUT" | python3 -c '
import sys
from runner import notify
notify.send(sys.argv[1], sys.stdin.read())
' "$SUBJECT" >/dev/null 2>&1 || true

exit "$STATUS"
