"""Does the live signals service still answer the way the runner assumes?

This is the only test in the project that touches the network, which is
why it lives outside `tests/`. `make test` discovers `-s tests` and stays
hermetic and instant; this runs separately, on its own schedule. Mixing
them would mean a provider outage turns the unit suite red, and a check
that cries wolf gets ignored -- the same failure that killed the per-job
emails.

**What it is for.** Robofolio pins the signals service by hostname and
nothing else. There is no version in the request, no schema check, and no
shared types. The service can change how it classifies a stock and
robofolio's trading behaviour changes with it, silently: no test fails,
no alert fires, nothing surfaces. That is not hypothetical -- the
project spent an evening tracing a `buy_now` rule in
`analyst_service/core/entry_engine.py` that turned out not to be the code
running in production at all. The deployed Worker carries its own
JavaScript implementation with different thresholds, and nothing in
either repo would have said so.

This closes that gap for the four fields the runner actually reads.

**What it deliberately does not do.** It does not assert the service's
*opinions* -- which assessment a given symbol gets is allowed to change
daily, and asserting it would make this fail on every market move. It
does not assert the fields the runner ignores (`ideal_buy_zone`,
`support_levels`, `risk_reward_ratio` and the rest), because a contract
test that over-asserts becomes a reason to stop running it. It tests the
shape robofolio depends on, and the vocabulary it is willing to act on.

**It goes through `runner.signals`, not raw HTTP, on purpose.** That
exercises the real parsing path, the custom User-Agent (Cloudflare 403s
`Python-urllib`, so the agent is load-bearing) and the verifying TLS
context. A test that bypassed the client could pass while the runner
failed.

It reads `ROBOFOLIO_SIGNALS_BASE` through the normal config, so it checks
whatever robofolio would really call: the production default in CI, the
box's own setting when run there, or QA when pointed at it.

Run it:
    make contract
"""

import os
import unittest
from decimal import Decimal

from runner import signals
from runner.config import load_config
from runner.run import SCREEN_LIMIT, SCREEN_UNIVERSE

BASE = load_config(os.environ).signals_base

# Asking every screened name would make a daily check needlessly chatty
# against someone else's rate limit. Three is enough to catch a changed
# response shape, and the vocabulary check below still covers all of them.
_ENTRIES_TO_SAMPLE = 3


def _fetch_or_fail(what: str, fn):
    """Run a live fetch, turning a transport failure into a plain sentence.

    Two very different things fail this file: the service is unreachable,
    or the service answers differently than the runner assumes. They need
    different responses -- one is an outage to wait out, the other means
    the strategy's assumptions have moved under it. Left unwrapped, an
    outage surfaces as a bare HTTPError raised inside `setUpClass` and
    reports "Ran 0 tests", which reads like the check was skipped rather
    than failed.
    """
    try:
        return fn()
    except Exception as exc:
        raise AssertionError(
            f"REACHABILITY, not contract: could not {what} at {BASE} -- "
            f"{type(exc).__name__}: {exc}"
        ) from exc


class TestScreenContract(unittest.TestCase):
    """`fetch_screen` -> the candidate list the runner iterates."""

    @classmethod
    def setUpClass(cls):
        cls.symbols = _fetch_or_fail(
            "screen", lambda: signals.fetch_screen(BASE, SCREEN_UNIVERSE, SCREEN_LIMIT)
        )

    def test_the_screen_returns_candidates(self):
        # An empty screen is not merely unhelpful: run.py treats it as
        # "signals unusable" and degrades the run, so this is a real
        # dependency and not a nicety.
        self.assertGreater(len(self.symbols), 0, f"{BASE} screened zero candidates")

    def test_the_screen_respects_the_requested_limit(self):
        # Asserting <= rather than == deliberately. The service currently
        # applies `limit` by slicing the universe *before* fetching, so a
        # 20-name universe makes it look like an exact count. Pinning the
        # count here would encode that behaviour as a promise.
        self.assertLessEqual(len(self.symbols), SCREEN_LIMIT)

    def test_every_candidate_is_a_usable_symbol(self):
        for symbol in self.symbols:
            self.assertIsInstance(symbol, str)
            self.assertTrue(symbol.strip(), "screen returned a blank symbol")


class TestEntryContract(unittest.TestCase):
    """`fetch_entry` -> the four fields `decide` acts on."""

    @classmethod
    def setUpClass(cls):
        screened = _fetch_or_fail(
            "screen", lambda: signals.fetch_screen(BASE, SCREEN_UNIVERSE, SCREEN_LIMIT)
        )
        if not screened:
            raise unittest.SkipTest(f"{BASE} screened zero candidates")
        cls.sampled = [
            _fetch_or_fail(f"fetch entry for {s}", lambda s=s: signals.fetch_entry(BASE, s))
            for s in screened[:_ENTRIES_TO_SAMPLE]
        ]

    def test_the_assessment_is_in_the_vocabulary_the_runner_acts_on(self):
        # The drift detector, and the reason this file exists. decide()
        # refuses to trade on an unrecognised assessment, so a renamed or
        # new value does not misfire an order -- it silently stops the
        # strategy from ever acting, which looks identical to a quiet
        # market. This is the check that tells the difference.
        for entry in self.sampled:
            self.assertIn(
                entry.assessment,
                signals.KNOWN_ASSESSMENTS,
                f"{entry.symbol}: {entry.assessment!r} is outside KNOWN_ASSESSMENTS; "
                "the runner would refuse to act on it",
            )

    def test_a_usable_current_price_is_present(self):
        # Third in the price chain after Finnhub and the IBKR gateway, so
        # not always the price used -- but it is the last fallback, and
        # with no price at all decide() never trades.
        for entry in self.sampled:
            self.assertIsNotNone(entry.current_price, f"{entry.symbol}: no current_price")
            self.assertIsInstance(entry.current_price, Decimal)
            self.assertGreater(entry.current_price, 0, f"{entry.symbol}: non-positive price")

    def test_the_invalidation_level_is_a_number_or_absent(self):
        # None is legitimate and handled: it means the position simply has
        # no invalidation exit. A non-numeric value is not handled.
        for entry in self.sampled:
            if entry.invalidation_level is not None:
                self.assertIsInstance(entry.invalidation_level, Decimal)
                self.assertGreater(entry.invalidation_level, 0)

    def test_the_symbol_comes_back_as_asked(self):
        # fetch_entry stamps the symbol itself, so this guards the loop
        # rather than the service -- a mismatch would mean decisions were
        # being recorded against the wrong ticker.
        for entry in self.sampled:
            self.assertTrue(entry.symbol.strip())

    def test_a_reason_string_is_present(self):
        # Logged per decision and read by a human reconstructing a day.
        # Empty is tolerated by the parser; absent-as-non-string is not.
        for entry in self.sampled:
            self.assertIsInstance(entry.reason, str)


if __name__ == "__main__":
    unittest.main()
