"""The dead-man's switch: a check-in ping to healthchecks.io.

A notification sent *by the runner* cannot report the runner not running --
that is exactly the failure mode that matters most, since Oracle may
reclaim an idle free-tier instance. So healthchecks.io watches for a
*missing* ping instead: `run.py` calls `ping` on every exit path, including
a day it deliberately does nothing, which is what keeps the monitor free of
a market calendar.

This module is pure observation, never control. `ping` must never raise
and must return False on any failure -- no URL configured, a malformed
URL, a network error, a timeout, a non-2xx response -- because a failed
ping must never prevent a run from completing or change its exit code.
"""

import urllib.request
from typing import Any, Callable


def _default_getter(url: str, **kwargs: Any) -> Any:
    data = kwargs.get("data")
    with urllib.request.urlopen(url, data=data, timeout=10) as response:
        return response.read()


def ping(
    base_url: str | None,
    suffix: str = "",
    body: str = "",
    *,
    getter: Callable[..., Any] = _default_getter,
) -> bool:
    """Check in at `base_url + suffix`. True only on a call that didn't raise.

    No `base_url` configured is a deliberate no-op (False, not an error) --
    a box with no healthcheck URL set is not a monitoring failure to hide.
    """
    if not base_url:
        return False
    try:
        getter(f"{base_url}{suffix}", data=body.encode("utf-8") if body else None)
        return True
    except Exception:
        return False
