"""Re-validation across corpus vintages.

The thing this exists to catch was measured on 2026-12-04. The
configuration running live read:

    v1, its own window (from 2018-03)   alpha  +0.06%
    v1, windowed to 2019-02             alpha  -5.98%
    v2, same window                     alpha -12.14%

-6.04 pp from the date window, -6.16 pp from the vintage. The +0.06% is
the "approximately flat in both halves" that justified choosing this
cell, and it survives neither perturbation.

The split-sample test did not catch it because both of its halves came
from the same vintage. So re-validation has to vary the *draw of the
data*, not just the date range -- and it must hold the window fixed
while doing so, or the two effects are inseparable.
"""

import json
import unittest

from research import revalidate


def row(corpus, alpha, periods=183, first="2019-02-21", last="2026-07-09"):
    return {
        "corpus": corpus, "alpha": alpha, "periods": periods,
        "net_per_year": alpha + 10.0, "passive_per_year": 10.0,
        "edge_pp": alpha * 9, "sharpe": 0.1, "first": first, "last": last,
        "symbols": 3200, "sessions": 1855, "signal": "sector",
        "schedule": "fixed", "lookback": 5, "hold": 10, "positions": 20,
    }


class TestVerdict(unittest.TestCase):
    def test_consistently_negative_across_vintages_is_reported_as_such(self):
        rows = [row("v1", -5.98), row("v2", -12.14)]
        self.assertEqual(revalidate.verdict(rows).status, "negative")

    def test_consistently_positive_across_vintages_is_promising(self):
        rows = [row("v1", 3.1), row("v2", 2.4)]
        self.assertEqual(revalidate.verdict(rows).status, "positive")

    def test_a_sign_flip_between_vintages_is_unstable(self):
        # The real case: +0.06% on one draw, -12.14% on another. A result
        # that changes sign when the data is re-drawn is not a result.
        rows = [row("v1", 0.06), row("v2", -12.14)]
        self.assertEqual(revalidate.verdict(rows).status, "unstable")

    def test_a_wide_positive_spread_is_unstable(self):
        # Asymmetric on purpose. A positive result has to be reproducible
        # to be worth acting on, and this project has produced three
        # false positives from reading a single number.
        rows = [row("v1", 1.0), row("v2", 14.0)]
        self.assertEqual(revalidate.verdict(rows).status, "unstable")

    def test_a_wide_negative_spread_is_still_negative(self):
        # You do not need a precise estimate of how bad something is to
        # decline it, so a wide spread does not rescue a losing cell.
        rows = [row("v1", -1.0), row("v2", -14.0)]
        self.assertEqual(revalidate.verdict(rows).status, "negative")

    def test_a_single_vintage_cannot_produce_a_verdict(self):
        # One draw is exactly the situation that hid the problem for
        # three weeks. Refusing to answer is the honest output.
        self.assertEqual(revalidate.verdict([row("v1", -5.0)]).status, "insufficient")

    def test_no_rows_is_insufficient_not_ok(self):
        self.assertEqual(revalidate.verdict([]).status, "insufficient")

    def test_the_verdict_carries_the_spread_for_the_report(self):
        rows = [row("v1", -5.98), row("v2", -12.14)]
        self.assertAlmostEqual(revalidate.verdict(rows).spread, 6.16, places=2)


class TestCommonWindow(unittest.TestCase):
    """Cross-vintage comparison is invalid without a fixed window.

    A fresh corpus is re-drawn from currently-listed names, so its
    common-session range moves: v1 starts 2018-03-14 and v2 starts
    2019-02-21 for the same `--end`. Comparing them unwindowed measures
    the window, not the vintage.
    """

    def test_results_from_different_windows_are_refused(self):
        rows = [row("v1", -5.98, first="2018-03-14"), row("v2", -12.14, first="2019-02-21")]
        outcome = revalidate.verdict(rows)
        self.assertEqual(outcome.status, "incomparable")
        self.assertIn("window", outcome.detail)

    def test_matching_windows_are_compared(self):
        rows = [row("v1", -5.98), row("v2", -12.14)]
        self.assertNotEqual(revalidate.verdict(rows).status, "incomparable")

    def test_differing_period_counts_are_refused(self):
        # Same dates but a different number of periods means the two
        # samples are not the same sample.
        rows = [row("v1", -5.98, periods=183), row("v2", -12.14, periods=207)]
        self.assertEqual(revalidate.verdict(rows).status, "incomparable")


class TestParsing(unittest.TestCase):
    def test_the_json_line_is_extracted_from_the_human_report(self):
        output = (
            "loading corpus ...\n"
            "  corpus /tmp/v2\n"
            "lookback 5d, hold 10d, 20 positions\n"
            "  sector  fixed  183  -2.51%\n"
            'JSON [{"alpha": -12.14, "corpus": "/tmp/v2"}]\n'
        )
        rows = revalidate.parse(output)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["alpha"], -12.14)

    def test_output_with_no_json_line_raises_rather_than_returning_empty(self):
        # Returning [] would read as "the backtest found nothing", which
        # is a different and much quieter failure than "it did not run".
        with self.assertRaises(ValueError):
            revalidate.parse("loading corpus ...\nsome failure\n")

    def test_only_the_fixed_schedule_is_compared(self):
        # The run emits both fixed and tiered commission schedules.
        # Comparing a mixture across vintages would vary two things.
        rows = [
            {"schedule": "fixed", "alpha": -12.1, "corpus": "v2"},
            {"schedule": "tiered", "alpha": -11.5, "corpus": "v2"},
        ]
        self.assertEqual([r["schedule"] for r in revalidate.fixed_only(rows)], ["fixed"])
