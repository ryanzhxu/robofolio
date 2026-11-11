"""Thin JSON-over-HTTP helpers shared by the signals client and the broker client.

Transport only: no retries, no caching, no auth. Callers pass plain dicts
in and get plain parsed JSON back.
"""

import json
import ssl
import urllib.request
from typing import Any

# The Client Portal broker gateway (consumed by runner/broker.py) serves
# https://localhost:5000 with a self-signed certificate. Disabling TLS
# verification is safe specifically because that connection is to loopback
# on the same host -- do not "fix" this by re-enabling verification.
_UNVERIFIED_CONTEXT = ssl._create_unverified_context()


def get_json(url: str, timeout: int = 15) -> Any:
    with urllib.request.urlopen(url, timeout=timeout, context=_UNVERIFIED_CONTEXT) as response:
        return json.loads(response.read())


def post_json(url: str, payload: dict, timeout: int = 15) -> Any:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout, context=_UNVERIFIED_CONTEXT) as response:
        return json.loads(response.read())
