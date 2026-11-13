"""Thin JSON-over-HTTP helpers shared by the signals client and the broker client.

Transport only: no retries, no caching, no auth. Callers pass plain dicts
in and get plain parsed JSON back.

TLS verification is chosen per URL, and the split matters. The Client
Portal broker gateway (consumed by runner/broker.py) serves
https://localhost:5000 with a self-signed certificate, so verification
cannot succeed against it; that connection never leaves the host, so
there is nothing on the wire for an attacker to sit on. Every other call
-- notably runner/signals.py reaching the deployed Worker across the
public internet -- gets the default verifying context. Those responses
are the *only* inputs to a system that places orders with no human
watching, so an unverified public call would hand an active
man-in-the-middle the whole decision path. The allocation guard would
still bound the money, but not what the strategy does.

So: unverified for loopback, verified for everything else. Do not widen
the loopback case.
"""

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_VERIFIED_CONTEXT = ssl.create_default_context()
_UNVERIFIED_CONTEXT = ssl._create_unverified_context()

# Hostnames that cannot leave the box. `urlsplit().hostname` lowercases
# and strips the brackets from an IPv6 literal, so "::1" is the form seen
# here for https://[::1]:5000.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# urllib's default User-Agent is "Python-urllib/<version>", which the
# signals Worker's edge sits behind Cloudflare and rejects with 403. Found
# by running on the box: curl succeeded, urllib did not, and spoofing
# curl's call with this default reproduced the 403 exactly. An honest
# identifying agent is accepted, so there is no need to impersonate a
# browser. Without this every production run degrades on an unreachable
# screener and the strategy never trades.
USER_AGENT = "robofolio/1.0 (+https://github.com/ryanzhxu/robofolio)"


def _context(url: str) -> ssl.SSLContext:
    """The TLS context for `url`: unverified only for a loopback host."""
    host = urllib.parse.urlsplit(url).hostname
    if host in _LOOPBACK_HOSTS:
        return _UNVERIFIED_CONTEXT
    return _VERIFIED_CONTEXT


def get_json(url: str, timeout: int = 15) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout, context=_context(url)) as response:
        return json.loads(response.read())


def _reraise_with_body(exc: urllib.error.HTTPError) -> None:
    """Re-raise `exc` with the response body folded into its reason.

    urllib raises HTTPError without reading the body, and the gateway puts
    the *reason* for a rejection there. Losing it meant a rejected order
    surfaced as a bare "HTTP Error 400: Bad Request" -- enough to fail
    closed, useless for knowing why. An unattended system has only its log.
    """
    try:
        body = exc.read().decode("utf-8", "replace")[:500]
    except Exception:
        body = "<body unreadable>"
    raise urllib.error.HTTPError(
        exc.url, exc.code, f"{exc.reason}: {body}", exc.headers, None
    ) from exc


def post_json(url: str, payload: dict, timeout: int = 15) -> Any:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=_context(url)) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        _reraise_with_body(exc)
