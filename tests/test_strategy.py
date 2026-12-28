import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import strategy


class MomentumTests(unittest.TestCase):
    def test_crypto_momentum_sign(self):
        rising = [100.0] * 72 + [110.0]
        falling = [100.0] * 72 + [90.0]
        self.assertGreater(strategy.crypto_momentum(rising), 0)
        self.assertLess(strategy.crypto_momentum(falling), 0)

    def test_direction_threshold(self):
        self.assertEqual(strategy.direction(0.01, 0.004), "call")
        self.assertEqual(strategy.direction(-0.01, 0.004), "put")
        self.assertIsNone(strategy.direction(0.001, 0.004))

    def test_short_history_is_zero(self):
        self.assertEqual(strategy.crypto_momentum([100.0]), 0.0)
        self.assertEqual(strategy.equity_momentum([]), 0.0)


class SizingTests(unittest.TestCase):
    def test_floor_to_increment(self):
        self.assertEqual(strategy.floor_to_increment(0.456, 0.01), 0.45)
        self.assertEqual(strategy.floor_to_increment(1.99, 1), 1.0)
        self.assertEqual(strategy.floor_to_increment(0.35, 0.1), 0.3)

    def test_qty_for_budget_respects_minimum(self):
        self.assertEqual(
            strategy.qty_for_premium_budget(6000, 13000, 0.01, 0.01), 0.46)
        self.assertEqual(
            strategy.qty_for_premium_budget(100, 13000, 0.01, 0.01), 0.0)

    def test_fmt_qty(self):
        self.assertEqual(strategy.fmt_qty(0.46), "0.46")
        self.assertEqual(strategy.fmt_qty(1.0), "1")
        self.assertEqual(strategy.fmt_qty(0.30000000004), "0.3")


class OptionMathsTests(unittest.TestCase):
    def test_black_scholes_deep_itm_call_near_intrinsic(self):
        price = strategy.black_scholes(740, 630, 18 / 365, 0.28, "call")
        self.assertGreater(price, 110)
        self.assertLess(price, 125)

    def test_black_scholes_put_call_parity_roughly(self):
        call = strategy.black_scholes(100, 100, 0.25, 0.3, "call")
        put = strategy.black_scholes(100, 100, 0.25, 0.3, "put")
        self.assertAlmostEqual(call - put, 100 - 100 * 2.718281828 ** (-0.01),
                               delta=0.5)

    def test_parse_symbols(self):
        occ = strategy.parse_symbol("SPY270115C00630000")
        self.assertEqual(occ["underlying"], "SPY")
        self.assertEqual(occ["strike"], 630.0)
        self.assertEqual(occ["expiry"], "2027-01-15")
        der = strategy.parse_symbol("BTC_USDC-29JAN27-36000-C")
        self.assertEqual(der["underlying"], "BTC")
        self.assertEqual(der["option_type"], "call")
        self.assertEqual(der["expiry"], "2027-01-29")
        self.assertIsNone(strategy.parse_symbol("BTC-USD"))

    def test_moneyness_band(self):
        self.assertTrue(strategy.moneyness_ok("call", 40000, 48500))
        self.assertFalse(strategy.moneyness_ok("call", 48000, 48500))
        self.assertTrue(strategy.moneyness_ok("put", 60000, 48500))
        self.assertFalse(strategy.moneyness_ok("put", 50000, 48500))

    def test_pick_by_delta_rejects_wide_spread(self):
        candidates = [
            {"symbol": "A", "bid": 90, "ask": 110, "delta": 0.88},
            {"symbol": "B", "bid": 99, "ask": 101, "delta": 0.85},
            {"symbol": "C", "bid": None, "ask": 101, "delta": 0.88},
        ]
        self.assertEqual(strategy.pick_by_delta(candidates, 0.88, 0.04)["symbol"], "B")
        self.assertIsNone(strategy.pick_by_delta(candidates[:1], 0.88, 0.04))


class SessionAndRailTests(unittest.TestCase):
    def test_nyse_session(self):
        # Monday 2026-12-28 15:00 UTC = 10:00 ET, open.
        self.assertTrue(strategy.nyse_session_open(
            datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)))
        # Sunday 2026-12-27 15:00 UTC, closed.
        self.assertFalse(strategy.nyse_session_open(
            datetime(2026, 12, 27, 15, 0, tzinfo=timezone.utc)))
        # New Year's Day 2027 (Friday), holiday.
        self.assertFalse(strategy.nyse_session_open(
            datetime(2027, 1, 1, 15, 0, tzinfo=timezone.utc)))
        # After the close.
        self.assertFalse(strategy.nyse_session_open(
            datetime(2026, 12, 28, 21, 30, tzinfo=timezone.utc)))

    def test_rails(self):
        self.assertEqual(strategy.rail_action(96000, 100000, 100000), "kill")
        self.assertEqual(strategy.rail_action(100900, 100000, 100000), "day_lock")
        self.assertEqual(strategy.rail_action(99200, 100000, 100000), "day_stop")
        self.assertIsNone(strategy.rail_action(100200, 100000, 100000))

    def test_position_exit(self):
        self.assertEqual(strategy.position_exit(100, 119), "take_profit")
        self.assertEqual(strategy.position_exit(100, 87), "stop_loss")
        self.assertIsNone(strategy.position_exit(100, 105))
        self.assertIsNone(strategy.position_exit(0, 105))

    def test_deadline_gates(self):
        just_before = datetime(2027, 1, 4, 20, 15, tzinfo=timezone.utc)
        self.assertTrue(strategy.flatten_due(just_before, "us"))
        self.assertFalse(strategy.flatten_due(just_before, "deribit"))
        early = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)
        self.assertFalse(strategy.entries_closed(early, "deribit"))
        self.assertTrue(strategy.entries_closed(
            datetime(2027, 1, 4, 0, 0, tzinfo=timezone.utc), "deribit"))


if __name__ == "__main__":
    unittest.main()
