"""Tests for the CSCV (Probability of Backtest Overfitting) machinery.

Scoped to the arithmetic this file actually wrote: `block_bounds`'s
partition and `cscv`'s logit/PBO computation. The backtest re-run that
feeds it real data is exercised by running the script, not unit-tested
here -- same convention `tests/test_nullrun.py` sets for this area.
"""

import random
import unittest

from research.pbo import block_bounds, cscv


class TestBlockBounds(unittest.TestCase):
    def test_even_split_covers_every_index_once(self):
        bounds = block_bounds(20, 4)
        covered = [i for start, end in bounds for i in range(start, end)]
        self.assertEqual(covered, list(range(20)))
        self.assertEqual([end - start for start, end in bounds], [5, 5, 5, 5])

    def test_uneven_split_distributes_the_remainder_to_the_first_blocks(self):
        bounds = block_bounds(10, 3)
        sizes = [end - start for start, end in bounds]
        self.assertEqual(sizes, [4, 3, 3])
        covered = [i for start, end in bounds for i in range(start, end)]
        self.assertEqual(covered, list(range(10)))


class TestCSCV(unittest.TestCase):
    """A planted winner and a planted loser, so the expected PBO is known."""

    def test_a_consistent_winner_is_never_judged_overfit(self):
        # "good" beats "bad" in every single period -- the in-sample winner
        # must therefore be the out-of-sample winner too, every split.
        good = [1.0, 0.5, 1.0, 0.5] * 8
        bad = [0.1, -0.1, 0.1, -0.1] * 8
        matrix = {"good": good, "bad": bad}
        result = cscv(matrix, blocks=8)
        self.assertEqual(result["pbo"], 0.0)

    def test_uncorrelated_noise_is_not_pinned_to_either_extreme(self):
        # Series with no real relationship to each other -- an in-sample
        # "winner" is just as likely to disappoint as to repeat, so PBO
        # should land strictly between "never overfit" and "always
        # overfit", not at either extreme. Fixed seed: deterministic, not
        # a flaky test.
        rng = random.Random(42)
        matrix = {name: [rng.gauss(0, 1) for _ in range(64)]
                  for name in ("a", "b", "c", "d", "e", "f")}
        result = cscv(matrix, blocks=8)
        self.assertGreater(result["pbo"], 0.0)
        self.assertLess(result["pbo"], 1.0)

    def test_combos_match_the_binomial_coefficient(self):
        result = cscv({"a": [1.0] * 16, "b": [2.0] * 16}, blocks=8)
        self.assertEqual(result["combos"], 70)  # C(8, 4)


if __name__ == "__main__":
    unittest.main()
