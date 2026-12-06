"""Tests for the random-selection null harness.

Scoped deliberately. `tests/test_backtest_corpus.py` sets the convention
for this area: the strategy arithmetic is exercised by running it against
real data, not by unit tests over a research script -- and the picker seam
was verified that way, by reproducing v2's `-4.48%` to the digit after the
change.

What is tested here is what that method cannot catch: the percentile
arithmetic written for this file, the picker's own contract, and the
wiring guarantee that every existing positional call into `run` still
means what it meant.
"""

import inspect
import unittest

from research import backtest as bt
from research import nullrun


class TestPickerSeamIsBackwardCompatible(unittest.TestCase):
    """`run` is called positionally from `main`, so argument order matters."""

    def test_picker_defaults_to_none(self):
        # None must mean "the strategy", so no existing call site changes
        # behaviour by omitting it.
        self.assertIsNone(inspect.signature(bt.run).parameters["picker"].default)

    def test_the_positional_prefix_main_relies_on_is_unchanged(self):
        # `main` calls run(...) positionally all the way through stop_fill.
        # Any new parameter must be APPENDED after that prefix -- inserting
        # one would silently shift allocation, costs, the stop and the fill
        # model into each other's places. Asserting the prefix rather than
        # "x is last" means this keeps working as more seams are added.
        prefix = [
            "data", "days", "spec", "allocation", "per_share", "minimum",
            "sector_of", "returns", "universe", "volumes", "lows",
            "stop", "stop_fill",
        ]
        self.assertEqual(list(inspect.signature(bt.run).parameters)[:len(prefix)], prefix)

    def test_every_extra_seam_defaults_to_none(self):
        # A seam that defaults to anything else changes the strategy for
        # every existing caller the moment it is added.
        params = inspect.signature(bt.run).parameters
        for extra in ("picker", "scorer"):
            self.assertIsNone(params[extra].default, extra)


class TestRandomPicker(unittest.TestCase):
    def rows(self, n=50):
        # Shaped like `ranked`: (score, symbol, entry, exit).
        return [(i / 10, f"SYM{i}", 100.0 + i, 101.0 + i) for i in range(n)]

    def test_it_draws_the_requested_count(self):
        picked = nullrun._random_picker(1)(self.rows(), 20)
        self.assertEqual(len(picked), 20)

    def test_it_draws_without_replacement(self):
        picked = nullrun._random_picker(2)(self.rows(), 20)
        self.assertEqual(len({p[1] for p in picked}), 20)

    def test_every_pick_comes_from_the_eligible_set(self):
        # The null must draw from exactly what the strategy chose from --
        # a null over a different universe compares nothing.
        rows = self.rows()
        picked = nullrun._random_picker(3)(rows, 20)
        self.assertTrue(set(picked) <= set(rows))

    def test_it_ignores_the_ranking(self):
        # If it were accidentally taking the head of the list it would be
        # measuring the strategy, not a null.
        rows = self.rows()
        picked = nullrun._random_picker(4)(rows, 20)
        self.assertNotEqual(picked, rows[:20])

    def test_the_same_seed_reproduces_the_same_draw(self):
        # A surprising replica has to be reproducible to be investigated.
        self.assertEqual(nullrun._random_picker(99)(self.rows(), 20),
                         nullrun._random_picker(99)(self.rows(), 20))

    def test_different_seeds_differ(self):
        self.assertNotEqual(nullrun._random_picker(1)(self.rows(), 20),
                            nullrun._random_picker(2)(self.rows(), 20))


class TestSummarise(unittest.TestCase):
    def test_percentiles_on_a_known_ladder(self):
        out = nullrun.summarise([float(i) for i in range(101)])
        self.assertEqual(out["n"], 101)
        self.assertAlmostEqual(out["median"], 50.0)
        self.assertAlmostEqual(out["p5"], 5.0)
        self.assertAlmostEqual(out["p95"], 95.0)
        self.assertAlmostEqual(out["min"], 0.0)
        self.assertAlmostEqual(out["max"], 100.0)

    def test_it_does_not_care_about_input_order(self):
        a = nullrun.summarise([3.0, 1.0, 2.0])
        b = nullrun.summarise([1.0, 2.0, 3.0])
        self.assertEqual(a, b)

    def test_a_single_replica_does_not_divide_by_zero(self):
        out = nullrun.summarise([2.5])
        self.assertEqual(out["n"], 1)
        self.assertEqual(out["stdev"], 0.0)
        self.assertEqual(out["median"], 2.5)
        self.assertEqual(out["p95"], 2.5)

    def test_it_interpolates_rather_than_rounding_to_a_member(self):
        # Two points: the 50th percentile is between them, not one of them.
        self.assertAlmostEqual(nullrun.summarise([0.0, 10.0])["median"], 5.0)


if __name__ == "__main__":
    unittest.main()
