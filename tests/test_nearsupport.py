"""The client-side near-support correction, and what it refuses to do.

Most of this file is about refusals. The correction is the one place in
the project that turns a "no action" assessment into a buy, so the
interesting cases are not the ones where it fires -- they are the ones
where it must not.
"""

import unittest
from decimal import Decimal

from runner import nearsupport
from runner.signals import EntrySignal


def sig(
    assessment: str = "wait_for_pullback",
    price: str = "28.89",
    supports: tuple[str, ...] = ("24.10", "27.12", "28.54"),
    resistances: tuple[str, ...] = ("31.44", "31.44", "31.44"),
    reason: str = "RSI 45 - vs 20D -1% - MACD bearish",
) -> EntrySignal:
    """A real PFE response, trimmed. Qualifies unless a field is changed."""
    return EntrySignal(
        symbol="PFE",
        assessment=assessment,
        current_price=Decimal(price),
        invalidation_level=Decimal("20.00"),
        reason=reason,
        support_levels=tuple(Decimal(s) for s in supports),
        resistance_levels=tuple(Decimal(r) for r in resistances),
    )


class TestNearestSupport(unittest.TestCase):
    def test_the_nearest_support_is_the_highest_one_at_or_below_price(self):
        levels = (Decimal("24.10"), Decimal("27.12"), Decimal("28.54"))
        self.assertEqual(nearest := nearsupport.nearest_support(levels, Decimal("28.89")), Decimal("28.54"))
        # The service reads levels[0] -- the deepest -- which is the defect.
        self.assertNotEqual(nearest, levels[0])

    def test_price_below_every_support_has_no_nearest_support(self):
        # Not a fallback to the lowest level: if price has broken under
        # every known support there is nothing to be "near", and inventing
        # one would be the same class of error this module fixes.
        levels = (Decimal("24.10"), Decimal("27.12"))
        self.assertIsNone(nearsupport.nearest_support(levels, Decimal("20.00")))

    def test_nearest_resistance_is_the_lowest_one_at_or_above_price(self):
        levels = (Decimal("35.00"), Decimal("31.44"))
        self.assertEqual(nearsupport.nearest_resistance(levels, Decimal("28.89")), Decimal("31.44"))


class TestItFires(unittest.TestCase):
    def test_a_wait_within_three_percent_of_nearest_support_becomes_buy_now(self):
        self.assertEqual(nearsupport.corrected_assessment(sig()), "buy_now")

    def test_every_non_acting_assessment_is_upgradable(self):
        for assessment in (
            "wait_for_pullback",
            "wait_for_breakout_confirmation",
            "short_term_trade_only",
            "long_term_investment_candidate",
        ):
            self.assertEqual(
                nearsupport.corrected_assessment(sig(assessment=assessment)),
                "buy_now",
                assessment,
            )

    def test_exactly_three_percent_above_support_still_qualifies(self):
        # The boundary is the service's own 1.03, inclusive as it writes it.
        self.assertEqual(
            nearsupport.corrected_assessment(sig(price="29.3962", supports=("28.54",))),
            "buy_now",
        )


class TestItRefuses(unittest.TestCase):
    def test_avoid_is_never_upgraded(self):
        # avoid is an exit instruction. Upgrading it would suppress a sale
        # the strategy was told to make.
        self.assertIsNone(nearsupport.corrected_assessment(sig(assessment="avoid")))

    def test_an_unrecognised_assessment_is_never_upgraded(self):
        # The runner's refusal to act on an unknown value is a safety
        # property. Rewriting it to something actionable would convert
        # "the service said something we do not understand" into a trade.
        self.assertIsNone(nearsupport.corrected_assessment(sig(assessment="teleport_now")))
        self.assertIsNone(nearsupport.corrected_assessment(sig(assessment="")))

    def test_an_existing_buy_now_is_left_alone(self):
        self.assertIsNone(nearsupport.corrected_assessment(sig(assessment="buy_now")))

    def test_too_far_above_the_nearest_support_does_not_qualify(self):
        self.assertIsNone(nearsupport.corrected_assessment(sig(price="31.00", supports=("28.54",))))

    def test_an_overbought_rsi_does_not_qualify(self):
        self.assertIsNone(nearsupport.corrected_assessment(sig(reason="RSI 80 - hot")))

    def test_an_rsi_above_the_aggressive_maximum_does_not_qualify(self):
        # The service's own gate is <= 60, not merely "not overbought".
        self.assertIsNone(nearsupport.corrected_assessment(sig(reason="RSI 61 - firm")))

    def test_rsi_exactly_at_the_maximum_qualifies(self):
        self.assertEqual(nearsupport.corrected_assessment(sig(reason="RSI 60 - edge")), "buy_now")

    def test_an_absent_rsi_is_treated_as_the_service_treats_null(self):
        # The Worker's check is `rsi14 == null || rsi14 <= 60`, so a
        # missing RSI passes rather than blocking.
        self.assertEqual(nearsupport.corrected_assessment(sig(reason="no rsi here")), "buy_now")

    def test_near_resistance_vetoes_the_upgrade(self):
        # Preserves the service's ordering: the resistance veto is
        # evaluated before near-support, so a name at its highs stays a
        # breakout candidate rather than becoming a dip buy.
        self.assertIsNone(
            nearsupport.corrected_assessment(sig(price="31.00", supports=("30.90",), resistances=("31.10",)))
        )

    def test_price_below_every_support_does_not_qualify(self):
        self.assertIsNone(nearsupport.corrected_assessment(sig(price="20.00")))

    def test_a_missing_price_does_not_qualify(self):
        signal = sig()
        self.assertIsNone(
            nearsupport.corrected_assessment(
                EntrySignal(
                    symbol=signal.symbol,
                    assessment=signal.assessment,
                    current_price=None,
                    invalidation_level=None,
                    reason=signal.reason,
                    support_levels=signal.support_levels,
                    resistance_levels=signal.resistance_levels,
                )
            )
        )

    def test_absent_support_levels_do_not_qualify(self):
        # An older service response, or one whose shape changed, must not
        # become a buy by default.
        self.assertIsNone(nearsupport.corrected_assessment(sig(supports=())))

    def test_a_nonpositive_price_does_not_qualify(self):
        self.assertIsNone(nearsupport.corrected_assessment(sig(price="0")))


class TestExplain(unittest.TestCase):
    def test_it_names_both_the_nearest_and_the_level_the_service_read(self):
        text = nearsupport.explain(sig())
        self.assertIn("28.54", text)
        self.assertIn("24.10", text)
        self.assertIn("RSI 45", text)

    def test_it_degrades_rather_than_raising_without_levels(self):
        self.assertIn("no usable nearest support", nearsupport.explain(sig(supports=())))


if __name__ == "__main__":
    unittest.main()


class TestEntryBand(unittest.TestCase):
    """The buy/hold spread: stricter to enter than to maintain.

    The band can only ever make the rule stricter than the service's own
    3%, so it cannot manufacture a signal the service would not have
    produced -- it only declines marginal ones.
    """

    def test_a_tighter_band_rejects_a_marginal_candidate(self):
        # 2.8% over nearest support: a buy_now at the service's 3%, not at 2.5%.
        marginal = sig(price="29.34", supports=("28.54",))
        self.assertEqual(nearsupport.corrected_assessment(marginal), "buy_now")
        self.assertIsNone(nearsupport.corrected_assessment(marginal, Decimal("0.025")))

    def test_a_clear_candidate_survives_the_tighter_band(self):
        self.assertEqual(
            nearsupport.corrected_assessment(sig(), Decimal("0.025")), "buy_now"
        )

    def test_the_default_band_reproduces_the_services_own_rule(self):
        # Called with no band, this function alone must match the service.
        self.assertEqual(nearsupport.corrected_assessment(sig(price="29.34", supports=("28.54",))), "buy_now")

    def test_a_wider_band_is_still_bounded_by_the_other_gates(self):
        # A generous band must not override the RSI or resistance vetoes.
        self.assertIsNone(
            nearsupport.corrected_assessment(sig(reason="RSI 70 - hot"), Decimal("0.10"))
        )
