"""Offline unit tests: python3 -m unittest test_bot -v (stdlib only)."""

from __future__ import annotations

from datetime import datetime, timezone
import math
import unittest

import bind
import bot


class NonceTest(unittest.TestCase):
    def test_shape_and_determinism(self) -> None:
        nonce = bind.bind_nonce("predicted-forex-week-01", "acct-1", "agt_x")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(
            nonce, bind.bind_nonce("predicted-forex-week-01", "acct-1", "agt_x"))
        self.assertNotEqual(
            nonce, bind.bind_nonce("predicted-forex-week-01", "acct-2", "agt_x"))


class MppmTest(unittest.TestCase):
    def test_flat_is_par(self) -> None:
        self.assertAlmostEqual(bot.mppm([0.0] * 5), 0.0)

    def test_steady_gain_beats_volatile_same_mean(self) -> None:
        steady = bot.mppm([0.001] * 5)
        volatile = bot.mppm([0.011, -0.009, 0.011, -0.009, 0.001])
        self.assertGreater(steady, 0.0)
        self.assertGreater(steady, volatile)

    def test_ruin_is_floor(self) -> None:
        self.assertEqual(bot.mppm([0.01, -1.0, 0.0]), -100.0)


class SignalTest(unittest.TestCase):
    def test_fades_a_stretched_move(self) -> None:
        closes = [1.0] * 30 + [1.0 * (1.004 ** i) for i in range(1, 8)]
        score, vol = bot.trend_score("EUR-USD.KRAKEN", closes)
        self.assertGreater(vol, 0.0)
        self.assertLess(score, 0.0)  # stretched up, carry is negative too

    def test_bad_tick_does_not_fake_volatility(self) -> None:
        closes = [1.43 + 0.001 * math.sin(i) for i in range(40)]
        closes[-10] = 1.06  # the Kraken USD-CAD glitch shape
        _, vol = bot.trend_score("USD-CAD.KRAKEN", closes)
        self.assertLess(vol, 0.01)


class SizingTest(unittest.TestCase):
    def test_caps_hold(self) -> None:
        views = [bot.PairView(symbol, pair, 1.0, 1.0, 0.004)
                 for symbol, pair in bot.UNIVERSE.items()]
        bot.size_targets(views)
        self.assertLessEqual(sum(abs(v.target_frac) for v in views), 1.0 + 1e-9)
        self.assertTrue(all(abs(v.target_frac) <= bot.PAIR_CAP + 1e-9
                            for v in views))

    def test_weak_signal_stays_flat(self) -> None:
        view = bot.PairView("EUR-USD.KRAKEN", "EUR/USD", 1.07, 0.05, 0.004)
        bot.size_targets([view])
        self.assertEqual(view.target_frac, 0.0)


class HoursTest(unittest.TestCase):
    def test_sunday_before_open_is_closed(self) -> None:
        # Sunday 2026-12-27 19:00 UTC is 14:00 in New York.
        open_now, _ = bot.market_open(datetime(2026, 12, 27, 19, 0,
                                               tzinfo=timezone.utc))
        self.assertFalse(open_now)

    def test_monday_morning_is_open(self) -> None:
        open_now, _ = bot.market_open(datetime(2026, 12, 28, 15, 0,
                                               tzinfo=timezone.utc))
        self.assertTrue(open_now)

    def test_new_year_closure(self) -> None:
        open_now, why = bot.market_open(datetime(2027, 1, 1, 15, 0,
                                                 tzinfo=timezone.utc))
        self.assertFalse(open_now)
        self.assertIn("New Year", why)


class ConversionTest(unittest.TestCase):
    def test_usd_base_return(self) -> None:
        # Long USD-JPY from 160 to 161.6: profit converts at the new price.
        self.assertAlmostEqual(
            bot.pair_usd_return("USD-JPY.MASSIVE_FX", 160.0, 161.6),
            1.6 / 161.6)

    def test_cross_value(self) -> None:
        mids = {"GBP/USD": 1.28}
        self.assertAlmostEqual(
            bot.usd_per_base("EUR-GBP.MASSIVE_FX", 0.84, mids), 0.84 * 1.28)


if __name__ == "__main__":
    unittest.main()
