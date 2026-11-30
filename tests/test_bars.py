"""Daily adjusted bars: parsing, the adjustment basis, and the cache.

The adjustment tests carry the most weight. An adjusted series is
retroactively restated on every dividend, so the difference between
"adjusted correctly" and "adjusted differently from the backtest" is the
difference between a signal and an artifact -- and both look like a
number.
"""

import csv
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from runner import bars


def chart(
    stamps=(1731888000, 1731974400),
    opens=(100.0, 102.0),
    highs=(101.0, 103.0),
    lows=(99.0, 101.0),
    closes=(100.0, 102.0),
    adj=(50.0, 51.0),
    volumes=(1000, 2000),
):
    """A chart response. Defaults put the adjustment factor at exactly 0.5."""
    return {
        "chart": {
            "result": [
                {
                    "timestamp": list(stamps),
                    "indicators": {
                        "quote": [
                            {
                                "open": list(opens),
                                "high": list(highs),
                                "low": list(lows),
                                "close": list(closes),
                                "volume": list(volumes),
                            }
                        ],
                        "adjclose": [{"adjclose": list(adj)}],
                    },
                }
            ]
        }
    }


class TestAdjustmentBasis(unittest.TestCase):
    def test_close_is_the_adjusted_close(self):
        [first, _] = bars.parse_chart(chart())
        self.assertEqual(first.close, Decimal("50.0"))

    def test_open_high_low_are_scaled_by_the_same_factor(self):
        # auto_adjust=True applies adjclose/close to every price, not
        # just the close. Scaling only the close would leave a bar whose
        # high is below its close.
        [first, _] = bars.parse_chart(chart())
        self.assertEqual(first.open, Decimal("50.0"))   # 100 * 0.5
        self.assertEqual(first.high, Decimal("50.5"))   # 101 * 0.5
        self.assertEqual(first.low, Decimal("49.5"))    # 99  * 0.5

    def test_an_unadjusted_bar_is_unchanged(self):
        # factor 1.0: the common case for recent bars.
        [first, _] = bars.parse_chart(chart(adj=(100.0, 102.0)))
        self.assertEqual((first.open, first.high, first.low, first.close),
                         (Decimal("100.0"), Decimal("101.0"), Decimal("99.0"), Decimal("100.0")))

    def test_volume_is_left_raw(self):
        # Stated in the module docstring as the one place the two halves
        # could silently diverge.
        [first, _] = bars.parse_chart(chart())
        self.assertEqual(first.volume, 1000)

    def test_the_high_never_ends_up_below_the_close(self):
        # The invariant that a partial adjustment would break.
        for bar in bars.parse_chart(chart()):
            self.assertGreaterEqual(bar.high, bar.close)
            self.assertLessEqual(bar.low, bar.close)


class TestParsing(unittest.TestCase):
    def test_bars_come_back_oldest_first(self):
        out = bars.parse_chart(chart())
        self.assertEqual([b.date for b in out], ["2024-11-18", "2024-11-19"])

    def test_a_null_in_progress_bar_is_dropped_not_zeroed(self):
        # Before the open the current session's bar is present but null.
        # Note the narrow claim: *null* bars are dropped. This test was
        # once named as though every in-progress bar were, which read as
        # an assurance that the ranking only ever sees settled closes.
        # It does not -- see the next test.
        body = chart(closes=(100.0, None), adj=(50.0, None), opens=(100.0, None),
                     highs=(101.0, None), lows=(99.0, None), volumes=(1000, None))
        out = bars.parse_chart(body)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].date, "2024-11-18")

    def test_a_populated_in_progress_bar_is_kept(self):
        # Mid-session the current bar is *not* null: the feed fills it
        # with the live open/high/low/last and a partial volume, and it
        # keeps moving while the session runs. Measured on 2026-11-30,
        # two calls 90s apart: AMD close 433.89 -> 435.39, volume
        # 13.61M -> 13.72M.
        #
        # It is kept, so the quant ranking's last bar is the price *now*,
        # not the last settled close. That is deliberate and it matches
        # what the backtest measured: with `skip=0`, `research/backtest.py`
        # ranks on `close(entry_day)` and fills at that same close, so the
        # signal endpoint and the entry price are one number. Live, both
        # are the 10:20 quote. Dropping this bar would rank on the
        # previous close and buy a session later -- a convention nobody
        # has measured.
        body = chart(volumes=(1000, 37))  # a partial session's volume
        out = bars.parse_chart(body)
        self.assertEqual([b.date for b in out], ["2024-11-18", "2024-11-19"])
        self.assertEqual(out[-1].close, Decimal("51.0"))

    def test_a_zero_close_is_skipped_rather_than_dividing_by_it(self):
        body = chart(closes=(0.0, 102.0), adj=(0.0, 51.0))
        self.assertEqual([b.date for b in bars.parse_chart(body)], ["2024-11-19"])

    def test_a_response_of_the_wrong_shape_yields_no_bars(self):
        for body in ({}, {"chart": {}}, {"chart": {"result": []}}, [], None):
            self.assertEqual(bars.parse_chart(body), [])

    def test_a_missing_adjclose_block_yields_no_bars(self):
        body = chart()
        del body["chart"]["result"][0]["indicators"]["adjclose"]
        self.assertEqual(bars.parse_chart(body), [])

    def test_fetch_requests_a_daily_interval_for_the_whole_window(self):
        seen = []

        def getter(url, *a, **k):
            seen.append(url)
            return chart()

        bars.fetch_bars("AAPL", "5y", getter=getter)
        self.assertIn("/AAPL?", seen[0])
        self.assertIn("range=5y", seen[0])
        self.assertIn("interval=1d", seen[0])


class TestCache(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_a_snapshot_round_trips(self):
        written = bars.parse_chart(chart())
        path = bars.cache_path(self.dir, "AAPL")
        bars.write_cache(path, written)
        self.assertEqual(bars.read_cache(path), written)

    def test_the_header_matches_the_backtesting_corpus(self):
        # A corpus file must be readable by read_cache unchanged -- that
        # column order is what makes backtest and live comparable.
        bars.write_cache(bars.cache_path(self.dir, "AAPL"), bars.parse_chart(chart()))
        with bars.cache_path(self.dir, "AAPL").open() as handle:
            self.assertEqual(
                next(csv.reader(handle)),
                ["date", "open", "high", "low", "close", "volume"],
            )

    def test_a_corpus_shaped_file_is_readable(self):
        path = self.dir / "KO.csv"
        path.write_text(
            "date,open,high,low,close,volume\n"
            "2026-07-13,84.0,84.5,83.5,84.25,5000000\n"
        )
        [bar] = bars.read_cache(path)
        self.assertEqual((bar.date, bar.close, bar.volume),
                         ("2026-07-13", Decimal("84.25"), 5000000))

    def test_writing_overwrites_rather_than_appends(self):
        # The whole point. Appending would splice two differently-scaled
        # series together; measured at up to 3.2% for PFE.
        path = bars.cache_path(self.dir, "AAPL")
        bars.write_cache(path, bars.parse_chart(chart()))
        bars.write_cache(path, bars.parse_chart(chart(stamps=(1732060800,),
                                                      opens=(1.0,), highs=(1.0,),
                                                      lows=(1.0,), closes=(1.0,),
                                                      adj=(1.0,), volumes=(1,))))
        out = bars.read_cache(path)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].date, "2024-11-20")

    def test_an_absent_cache_reads_as_empty(self):
        self.assertEqual(bars.read_cache(self.dir / "NOPE.csv"), [])

    def test_an_empty_fetch_does_not_destroy_a_good_snapshot(self):
        path = bars.cache_path(self.dir, "AAPL")
        bars.write_cache(path, bars.parse_chart(chart()))
        bars.write_cache(path, [])
        self.assertEqual(len(bars.read_cache(path)), 2)

    def test_a_slash_in_a_symbol_cannot_escape_the_cache_directory(self):
        path = bars.cache_path(self.dir, "BRK/B")
        self.assertEqual(path.parent, self.dir)


class TestLoadBars(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_a_successful_fetch_is_reported_as_fresh(self):
        out, source = bars.load_bars("AAPL", self.dir, getter=lambda *a, **k: chart())
        self.assertEqual(source, "chart")
        self.assertEqual(len(out), 2)

    def test_a_failed_fetch_falls_back_to_the_snapshot(self):
        # A day-old two-year history is almost the same history; returning
        # nothing would look like a symbol with no data.
        bars.write_cache(bars.cache_path(self.dir, "AAPL"), bars.parse_chart(chart()))

        def boom(*a, **k):
            raise OSError("connection reset")

        out, source = bars.load_bars("AAPL", self.dir, getter=boom)
        self.assertEqual(source, "cache")
        self.assertEqual(len(out), 2)

    def test_no_fetch_and_no_snapshot_is_reported_as_unavailable(self):
        def boom(*a, **k):
            raise OSError("connection reset")

        out, source = bars.load_bars("ZZZZ", self.dir, getter=boom)
        self.assertEqual((out, source), ([], "unavailable"))

    def test_an_empty_response_also_falls_back(self):
        bars.write_cache(bars.cache_path(self.dir, "AAPL"), bars.parse_chart(chart()))
        out, source = bars.load_bars("AAPL", self.dir, getter=lambda *a, **k: {})
        self.assertEqual(source, "cache")


class TestCloses(unittest.TestCase):
    def test_closes_are_adjusted_and_oldest_first(self):
        self.assertEqual(
            bars.closes(bars.parse_chart(chart())), [Decimal("50.0"), Decimal("51.0")]
        )


if __name__ == "__main__":
    unittest.main()
