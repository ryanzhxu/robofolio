"""Tests for the candidate ranking features.

The important one here is lookahead. A scorer that reads `days[index + 1]`
or beyond would produce a large, clean, entirely fake edge -- and because
this project is about to screen 144 cells looking for exactly that shape
of result, it would be reported as a discovery. Every feature is therefore
checked against a series whose future is poisoned: the score must not
move when the future changes.

The rest is contract. A scorer must return `None` rather than raise or
guess when a name cannot be scored, because `run` treats `None` as "skip
this name" and anything else as a real ranking.
"""

import unittest

from research import features


def series(values: list[float], start: int = 0) -> dict[str, float]:
    return {f"D{i + start:03d}": v for i, v in enumerate(values)}


def days(n: int) -> list[str]:
    return [f"D{i:03d}" for i in range(n)]


class TestNoLookahead(unittest.TestCase):
    """No feature may see past the decision day.

    Built as a sweep over FEATURES so a newly added scorer is covered the
    moment it is registered, rather than when someone remembers to add a
    test for it.
    """

    N = 40
    INDEX = 25
    LOOKBACK = 21

    def inputs(self, tail: float):
        prices = [100.0 + (i % 7) * 1.5 for i in range(self.N)]
        lo = [p * 0.98 for p in prices]
        vols = [5_000_000.0 + (i % 5) * 1_000_000 for i in range(self.N)]
        # Everything strictly after the decision day is replaced. If a
        # scorer reads any of it, its output changes between the two runs.
        for i in range(self.INDEX + 1, self.N):
            prices[i] = tail
            lo[i] = tail * 0.5
            vols[i] = 9.9e12
        return (series(prices), {"SYM": series(vols)}, {"SYM": series(lo)})

    def test_no_feature_reads_beyond_the_decision_day(self):
        d = days(self.N)
        for name, fn in features.FEATURES.items():
            with self.subTest(feature=name):
                s_a, v_a, l_a = self.inputs(1.0)
                s_b, v_b, l_b = self.inputs(1_000_000.0)
                a = fn("SYM", s_a, d, self.INDEX, self.LOOKBACK, v_a, l_a)
                b = fn("SYM", s_b, d, self.INDEX, self.LOOKBACK, v_b, l_b)
                self.assertEqual(a, b, f"{name} changed when only the FUTURE changed")

    def test_the_detector_itself_catches_a_planted_leak(self):
        # A test that cannot fail proves nothing. This scorer deliberately
        # reads one day past the decision, and the comparison must notice.
        d = days(self.N)

        def leaky(symbol, s, dd, index, lookback, volumes, lows):
            return s.get(dd[index + 1])

        s_a, v_a, l_a = self.inputs(1.0)
        s_b, v_b, l_b = self.inputs(1_000_000.0)
        self.assertNotEqual(
            leaky("SYM", s_a, d, self.INDEX, self.LOOKBACK, v_a, l_a),
            leaky("SYM", s_b, d, self.INDEX, self.LOOKBACK, v_b, l_b),
        )


class TestScorerContract(unittest.TestCase):
    def test_every_feature_scores_a_healthy_name(self):
        d = days(40)
        prices = series([100.0 + i * 0.5 + (i % 3) for i in range(40)])
        vols = {"SYM": series([6_000_000.0 + (i % 4) * 500_000 for i in range(40)])}
        lo = {"SYM": series([(100.0 + i * 0.5) * 0.97 for i in range(40)])}
        for name, fn in features.FEATURES.items():
            with self.subTest(feature=name):
                got = fn("SYM", prices, d, 30, 21, vols, lo)
                self.assertIsNotNone(got, f"{name} could not score a clean series")
                self.assertIsInstance(got, float)

    def test_every_candidate_returns_none_on_too_little_history(self):
        # `run` skips a None rather than ranking it, which is the only safe
        # behaviour -- a guessed score would silently enter the ranking.
        #
        # `ret` is exempt, and the exemption is the point: it is the control
        # cell, so it must reproduce the EXISTING baseline byte for byte, and
        # the existing code scores a name from two closes. Giving it the
        # MIN_OBS bar would make the control stop being a control.
        #
        # The cost is that `ret`'s eligible set is a superset of the others'
        # by the names with fewer than MIN_OBS observations in the window.
        # After MIN_BARS and the liquidity filter that should be ~nothing,
        # and it is checked empirically rather than assumed: the screen's
        # `ret` cell has to reproduce the known -4.48% on v2.
        d = days(40)
        prices = series([100.0, 101.0])
        for name, fn in features.FEATURES.items():
            if name == "ret":
                continue
            with self.subTest(feature=name):
                self.assertIsNone(
                    fn("SYM", prices, d, 1, 21, {"SYM": {}}, {"SYM": {}}))

    def test_the_control_feature_scores_from_two_closes(self):
        # Pinning the exemption above, so it reads as deliberate.
        d = days(40)
        self.assertAlmostEqual(
            features.ret("SYM", series([100.0, 101.0]), d, 1, 21, None, None),
            0.01)

    def test_features_needing_volumes_or_lows_decline_without_them(self):
        d = days(40)
        prices = series([100.0 + i for i in range(40)])
        for name in ("dollarvol", "illiquidity"):
            with self.subTest(feature=name):
                self.assertIsNone(
                    features.FEATURES[name]("SYM", prices, d, 30, 21, None, None))
        for name in ("fromlow", "closetolow"):
            with self.subTest(feature=name):
                self.assertIsNone(
                    features.FEATURES[name]("SYM", prices, d, 30, 21, {}, None))

    def test_no_feature_raises_on_a_flat_series(self):
        # A name that did not move divides by a zero spread in several of
        # these. None is correct; a ZeroDivisionError would abort the run.
        d = days(40)
        flat = series([100.0] * 40)
        vols = {"SYM": series([6_000_000.0] * 40)}
        lo = {"SYM": series([100.0] * 40)}
        for name, fn in features.FEATURES.items():
            with self.subTest(feature=name):
                fn("SYM", flat, d, 30, 21, vols, lo)   # must not raise


class TestFeatureSemantics(unittest.TestCase):
    """A few scorers make a directional claim, so pin the sign."""

    def setUp(self):
        self.d = days(40)

    def test_fromhigh_is_zero_at_the_high_and_negative_below(self):
        rising = series([100.0 + i for i in range(40)])
        self.assertAlmostEqual(
            features.fromhigh("SYM", rising, self.d, 30, 21, None, None), 0.0)
        falling = series([140.0 - i for i in range(40)])
        self.assertLess(
            features.fromhigh("SYM", falling, self.d, 30, 21, None, None), 0.0)

    def test_streak_signs_with_the_direction_of_the_run(self):
        up = series([100.0 + i for i in range(40)])
        down = series([140.0 - i for i in range(40)])
        self.assertGreater(features.streak("SYM", up, self.d, 30, 21, None, None), 0)
        self.assertLess(features.streak("SYM", down, self.d, 30, 21, None, None), 0)

    def test_vol_is_larger_for_the_noisier_name(self):
        calm = series([100.0 + (i % 2) * 0.1 for i in range(40)])
        wild = series([100.0 + (i % 2) * 20.0 for i in range(40)])
        self.assertLess(features.vol("SYM", calm, self.d, 30, 21, None, None),
                        features.vol("SYM", wild, self.d, 30, 21, None, None))

    def test_ret_is_the_baseline_control_and_comes_first(self):
        # It is in the screen so there is one cell whose answer is known.
        self.assertEqual(list(features.FEATURES)[0], "ret")


if __name__ == "__main__":
    unittest.main()


class TestScreenBar(unittest.TestCase):
    """The multiple-testing bar, which is the whole discipline of the screen."""

    def test_the_bar_tightens_as_more_cells_are_tried(self):
        from research import screen
        self.assertGreater(screen.sidak(1), screen.sidak(144))

    def test_one_cell_needs_plain_significance(self):
        from research import screen
        self.assertAlmostEqual(screen.sidak(1), 0.05)

    def test_the_bar_at_the_screen_size_is_far_below_five_percent(self):
        # At 144 cells, p = 0.01 is roughly what the luckiest of 144
        # coin-flippers looks like, and must NOT read as a finding.
        from research import screen
        bar = screen.sidak(144)
        self.assertLess(bar, 0.0005)
        self.assertGreater(bar, 0.0001)

    def test_cell_ids_are_unique_across_the_whole_screen(self):
        from research import screen
        from research import features as f
        ids = [screen.cell_id(feat, lb, rev, sig)
               for feat in f.FEATURES for lb in screen.LOOKBACKS
               for rev in (False, True) for sig in screen.SIGNALS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 144)
