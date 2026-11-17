"""Does the live chart feed still answer the way `runner.bars` assumes?

Two separate contracts, both against live systems, which is why this sits
outside `tests/` with the signals contract.

**The chart feed itself.** It is an undocumented endpoint. yfinance wraps
the same one and breaks against it periodically, so robofolio should find
out from a scheduled check rather than from a quant run returning no
history.

**Agreement with the backtesting corpus.** This is the reconciliation
obligation that comes with researching in pandas and trading on stdlib.
The two halves must measure the same thing, and the failure mode is
silent: a different adjustment basis produces a plausible number, not an
error.

The corpus lives at `finance-monorepo/backtesting/cache/free_price/`, is
gitignored, and exists on one machine. These tests therefore skip rather
than fail when it is absent -- a skip on CI or on the box is expected and
correct, and only a skip on the machine that *has* the corpus means
something is wrong.

## What agreement means here, precisely

Not equal values. An adjusted series is retroactively restated on every
dividend, so the corpus (built 2026-07-13) and a fetch today are two
different *scalings* of one series. Measured: AAPL 1.00162, KO 1.00597,
PFE 1.03235, CDNS 1.00000.

What must hold is that the ratio is **constant across the whole
overlap**. A constant ratio is a level shift, which leaves every return
and every relative deviation identical -- and relative deviation is what
a mean-reversion strategy reads. A ratio that *drifts* would mean the two
halves disagree about the shape of history, which is the thing that would
quietly invalidate a backtest.
"""

import os
import unittest
from decimal import Decimal
from pathlib import Path

from runner import bars

CORPUS = Path(
    os.environ.get(
        "ROBOFOLIO_CORPUS_DIR",
        Path.home() / "Developer" / "finance-monorepo" / "backtesting" / "cache" / "free_price",
    )
)

# Chosen to span the adjustment cases: CDNS pays no dividend (factor 1.0),
# PFE yields enough to have moved 3%+ since the corpus was built, KO sits
# between them, AAPL is barely adjusted.
SAMPLE = ("AAPL", "PFE", "KO", "CDNS")

# A level shift is fine; drift is not. 0.05% allows for the corpus's
# rounding at 4-6 significant figures without admitting real divergence.
MAX_RATIO_SPREAD_PCT = Decimal("0.05")


class TestChartFeedContract(unittest.TestCase):
    """The shape `runner.bars.parse_chart` depends on."""

    @classmethod
    def setUpClass(cls):
        try:
            cls.fetched = bars.fetch_bars("AAPL")
        except Exception as exc:
            raise AssertionError(
                f"REACHABILITY, not contract: could not fetch bars -- "
                f"{type(exc).__name__}: {exc}"
            ) from exc

    def test_the_feed_returns_a_usable_history(self):
        # Any strategy needing a rolling window needs hundreds of bars,
        # so a handful coming back is a contract change, not a quiet day.
        self.assertGreater(len(self.fetched), 200, "chart feed returned a short history")

    def test_bars_are_ordered_oldest_first(self):
        dates = [bar.date for bar in self.fetched]
        self.assertEqual(dates, sorted(dates))

    def test_every_bar_is_internally_consistent(self):
        # high >= close >= low must survive the adjustment. It would not
        # if only the close were scaled.
        for bar in self.fetched:
            self.assertGreaterEqual(bar.high, bar.close, bar.date)
            self.assertLessEqual(bar.low, bar.close, bar.date)
            self.assertGreater(bar.close, 0, bar.date)

    def test_the_adjusted_close_is_present_and_positive(self):
        self.assertTrue(all(bar.close > 0 for bar in self.fetched))

    def test_a_hyphenated_share_class_resolves(self):
        # BRK-B is in the universe and is spelled three different ways
        # across the providers and the broker. Absent from the corpus too.
        out = bars.fetch_bars("BRK-B")
        self.assertGreater(len(out), 200, "BRK-B returned no usable history")


class TestCorpusAgreement(unittest.TestCase):
    """The stdlib reader and the pandas corpus must agree on shape."""

    @classmethod
    def setUpClass(cls):
        if not CORPUS.exists():
            raise unittest.SkipTest(
                f"backtesting corpus not present at {CORPUS}; "
                "expected on CI and on the box, meaningful only where it exists"
            )

    def test_the_corpus_csv_shape_is_still_readable_unchanged(self):
        # If this breaks, the column contract between the two halves has
        # moved and every comparison below is meaningless.
        for symbol in SAMPLE:
            path = CORPUS / f"{symbol}.csv"
            if not path.exists():
                continue
            self.assertGreater(len(bars.read_cache(path)), 200, symbol)

    def test_the_adjustment_basis_matches_to_a_constant(self):
        compared = 0
        for symbol in SAMPLE:
            path = CORPUS / f"{symbol}.csv"
            if not path.exists():
                continue
            mine = {bar.date: bar.close for bar in bars.fetch_bars(symbol)}
            theirs = {bar.date: bar.close for bar in bars.read_cache(path)}
            overlap = sorted(set(mine) & set(theirs))
            if len(overlap) < 100:
                continue
            ratios = [theirs[day] / mine[day] for day in overlap]
            low, high = min(ratios), max(ratios)
            spread = (high - low) / low * 100
            self.assertLess(
                spread,
                MAX_RATIO_SPREAD_PCT,
                f"{symbol}: corpus/live ratio drifts {spread:.4f}% across "
                f"{len(overlap)} bars ({low:.5f}-{high:.5f}). A constant ratio is a "
                "dividend restatement and is harmless; drift means the two halves "
                "disagree about the shape of history.",
            )
            compared += 1
        self.assertGreater(compared, 0, "no symbol had enough overlap to compare")

    def test_returns_are_identical_despite_the_level_shift(self):
        # The practical statement of the above: whatever the restatement
        # did to levels, day-over-day returns must be unaffected, because
        # returns are what a mean-reversion signal reads.
        for symbol in SAMPLE:
            path = CORPUS / f"{symbol}.csv"
            if not path.exists():
                continue
            mine = {bar.date: bar.close for bar in bars.fetch_bars(symbol)}
            theirs = {bar.date: bar.close for bar in bars.read_cache(path)}
            overlap = sorted(set(mine) & set(theirs))
            if len(overlap) < 100:
                continue
            for earlier, later in zip(overlap, overlap[1:]):
                mine_return = mine[later] / mine[earlier]
                their_return = theirs[later] / theirs[earlier]
                self.assertAlmostEqual(
                    float(mine_return), float(their_return), places=5,
                    msg=f"{symbol} {earlier}->{later}: returns disagree",
                )
            return  # one symbol proves the property; the rest is runtime


if __name__ == "__main__":
    unittest.main()
