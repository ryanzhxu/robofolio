"""Email a run's output via Resend. Observation, never control.

Mirrors the Resend usage already in position-lens (POST to
https://api.resend.com/emails with from/to/subject/text) rather than
introducing a second mail vendor.

Like `monitor.ping`, this never raises and never changes what a run does.
A failed send must not fail a run, block an exit path, or -- most
importantly -- prevent an order from being recorded. Mail is how the run
tells you what it did; it is not part of doing it.

Unconfigured is a normal state, not an error: with no API key, no from
address or no to address, `send` returns False and the caller carries on.
That is the same fail-soft shape position-lens uses, where a missing
config simply disables the feature.
"""

import json
import os
import urllib.request
from typing import Any, Callable

from runner import http

RESEND_ENDPOINT = "https://api.resend.com/emails"


def config(env: os._Environ | dict) -> tuple[str, str, str] | None:
    """(api_key, from_address, to_address), or None if any part is missing."""
    api_key = env.get("ROBOFOLIO_RESEND_API_KEY", "")
    sender = env.get("ROBOFOLIO_RESEND_FROM", "")
    recipient = env.get("ROBOFOLIO_RESEND_TO", "")
    if not api_key or not sender or not recipient:
        return None
    return api_key, sender, recipient


def send(
    subject: str,
    body: str,
    *,
    html: str | None = None,
    env: Any = None,
    poster: Callable[..., Any] | None = None,
) -> bool:
    """Send one mail, plain text plus an optional HTML alternative.

    `body` is always sent and is the authoritative content. `html`, when
    given, is an alternative rendering of the *same* text -- the client
    picks. A reader who prefers plain text, or whose client refuses HTML,
    loses nothing.

    Never raises. The caller's behaviour must not depend on the result.
    """
    settings = config(os.environ if env is None else env)
    if settings is None:
        return False
    api_key, sender, recipient = settings

    payload = {
        "from": sender,
        "to": [recipient],
        "subject": subject,
        # The plain part is always present and always complete. The
        # original note here said HTML would mangle the column alignment
        # the probe output depends on -- true when this mail was log
        # excerpts, and the reason the HTML part keeps everything inside a
        # monospace block rather than reflowing it into markup.
        "text": body,
    }
    if html:
        payload["html"] = html

    try:
        if poster is not None:
            poster(RESEND_ENDPOINT, payload, api_key)
            return True
        request = urllib.request.Request(
            RESEND_ENDPOINT,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                # Resend sits behind Cloudflare, which rejects urllib's
                # default "Python-urllib/<version>" agent with 403 error
                # 1010 -- measured on the box. The same block already bit
                # the signals Worker; this module builds its own request
                # because it needs an Authorization header, so it has to
                # carry the agent itself. Shared with http.py so there is
                # one definition rather than two that can drift.
                "User-Agent": http.USER_AGENT,
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=15):
            return True
    except Exception:
        return False
