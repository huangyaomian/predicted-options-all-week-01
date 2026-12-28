"""Unit tests for Defined Risk Theta (strategy policy + bot dry-run)."""

import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
import strategy as st  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)  # Mon, 10:00 New York


class TestSymbols(unittest.TestCase):
    def test_occ_parse(self):
        c = st.parse_occ("AAPL270115C00200000")
        self.assertEqual((c.underlying, c.expiry, c.option_type, c.strike),
                         ("AAPL", date(2027, 1, 15), "C", 200.0))
        self.assertEqual(c.multiplier, 100)
        self.assertEqual(c.venue, "us")

    def test_occ_build_roundtrip(self):
        sym = st.build_occ("SPY", date(2027, 1, 15), "P", 755.5)
        self.assertEqual(sym, "SPY270115P00755500")
        self.assertEqual(st.parse_occ(sym).strike, 755.5)

    def test_occ_rejects_garbage(self):
        for bad in ("SPY", "SPY270115X00755000", "BTC-USD", "", "SPY271315C00755000"):
            self.assertIsNone(st.parse_occ(bad))

    def test_deribit_parse(self):
        c = st.parse_deribit("BTC_USDC-29JAN27-50000-C")
        self.assertEqual((c.underlying, c.expiry, c.strike, c.min_qty),
                         ("BTC", date(2027, 1, 29), 50000.0, 0.01))
        e = st.parse_deribit("ETH_USDC-29JAN27-1600-P")
        self.assertEqual((e.underlying, e.min_qty), ("ETH", 0.1))

    def test_deribit_fractional_strike(self):
        c = st.parse_deribit("ETH_USDC-29JAN27-1625d5-C")
        self.assertEqual(c.strike, 1625.5)


class TestFilters(unittest.TestCase):
    def test_spread_cap_stricter_than_venue(self):
        self.assertTrue(st.quote_acceptable(st.Quote(99.0, 101.0)))   # 2%
        self.assertFalse(st.quote_acceptable(st.Quote(97.0, 103.0)))  # 6%
        self.assertFalse(st.quote_acceptable(st.Quote(0.0, 1.0)))
        self.assertFalse(st.quote_acceptable(st.Quote(2.0, 1.0)))

    def test_near_expiry_refused(self):
        c = st.parse_deribit("BTC_USDC-1JAN27-50000-C")
        self.assertFalse(st.contract_acceptable(c, 50000.0, NOW))
        far = st.parse_deribit("BTC_USDC-29JAN27-50000-C")
        self.assertTrue(st.contract_acceptable(far, 50000.0, NOW))

    def test_far_otm_refused(self):
        c = st.parse_deribit("BTC_USDC-29JAN27-80000-C")
        self.assertFalse(st.contract_acceptable(c, 50000.0, NOW))


class TestSizing(unittest.TestCase):
    def test_per_position_budget(self):
        c = st.parse_deribit("BTC_USDC-29JAN27-50000-C")
        # 0.5% of 100k = 500; premium 2900/unit -> 0.17 BTC.
        self.assertEqual(st.size_position(100_000, 0, 2900, c), 0.17)

    def test_total_budget_binds(self):
        c = st.parse_deribit("BTC_USDC-29JAN27-50000-C")
        # 1400 already open of 1500 total -> only 100 left -> 0.03.
        self.assertEqual(st.size_position(100_000, 1400, 2900, c), 0.03)

    def test_min_lot_too_big_means_no_trade(self):
        c = st.parse_occ("SPY270115C00755000")
        # One contract at $8.00/share = $800 > $500 budget -> 0.
        self.assertEqual(st.size_position(100_000, 0, 800, c), 0.0)
        self.assertEqual(st.size_position(100_000, 0, 400, c), 1.0)

    def test_format_qty(self):
        self.assertEqual(st.format_qty(0.17, st.parse_deribit("BTC_USDC-29JAN27-50000-C")), "0.17")
        self.assertEqual(st.format_qty(0.30000000004, st.parse_deribit("ETH_USDC-29JAN27-1600-P")), "0.3")
        self.assertEqual(st.format_qty(1, st.parse_occ("SPY270115C00755000")), "1")


class TestCalendar(unittest.TestCase):
    def test_session_hours(self):
        self.assertTrue(st.us_market_open(NOW))  # Mon 10:00 NY
        self.assertFalse(st.us_market_open(
            datetime(2026, 12, 28, 14, 0, tzinfo=UTC)))   # 09:00 NY
        self.assertFalse(st.us_market_open(
            datetime(2026, 12, 28, 21, 30, tzinfo=UTC)))  # 16:30 NY

    def test_holiday_and_weekend_closed(self):
        self.assertFalse(st.us_market_open(
            datetime(2027, 1, 1, 15, 0, tzinfo=UTC)))   # New Year holiday
        self.assertFalse(st.us_market_open(
            datetime(2027, 1, 2, 15, 0, tzinfo=UTC)))   # Saturday
        self.assertTrue(st.us_market_open(
            datetime(2027, 1, 4, 15, 0, tzinfo=UTC)))   # final session

    def test_deribit_247_inside_window(self):
        self.assertTrue(st.deribit_market_open(
            datetime(2027, 1, 1, 3, 0, tzinfo=UTC)))
        self.assertFalse(st.deribit_market_open(st.RACE_DEADLINE))


class TestExitsAndBrakes(unittest.TestCase):
    def pos(self, sym="BTC_USDC-29JAN27-50000-C", opened=NOW):
        return st.OpenPosition(sym, 0.1, 3000.0, opened)

    def test_stop_and_take_profit(self):
        self.assertEqual(st.exit_reason(self.pos(), 1900, NOW), "premium_stop")
        self.assertEqual(st.exit_reason(self.pos(), 4900, NOW), "take_profit")
        self.assertIsNone(st.exit_reason(self.pos(), 3100, NOW))

    def test_max_hold(self):
        later = NOW + timedelta(hours=21)
        self.assertEqual(st.exit_reason(self.pos(), 3000, later), "max_hold")

    def test_deadline_flat_times(self):
        us = self.pos("SPY270115C00755000", opened=st.US_FLAT_BY - timedelta(hours=2))
        self.assertEqual(st.exit_reason(us, 3000, st.US_FLAT_BY), "deadline_flat")
        self.assertIsNone(st.exit_reason(us, 3000, st.US_FLAT_BY - timedelta(hours=1)))
        der = self.pos(opened=st.DERIBIT_FLAT_BY - timedelta(hours=2))
        self.assertEqual(st.exit_reason(der, 3000, st.DERIBIT_FLAT_BY), "deadline_flat")

    def test_brakes(self):
        self.assertEqual(st.brakes_engaged(99_600, 100_000, 100_000),
                         "day_loss_brake")
        self.assertEqual(st.brakes_engaged(99_100, 99_100, 100_000),
                         "drawdown_brake")
        self.assertIsNone(st.brakes_engaged(99_900, 100_000, 100_000))

    def test_no_new_opens_late(self):
        self.assertFalse(st.may_open(st.NO_NEW_OPENS_AFTER, "deribit"))
        self.assertTrue(st.may_open(NOW, "deribit"))
        self.assertFalse(st.may_open(
            datetime(2027, 1, 1, 15, 0, tzinfo=UTC), "us"))


class TestFillTopup(unittest.TestCase):
    def test_not_needed_early_or_when_target_met(self):
        self.assertFalse(st.topup_needed(0, NOW))
        near = st.RACE_DEADLINE - timedelta(hours=10)
        self.assertFalse(st.topup_needed(st.FILL_TARGET, near))

    def test_needed_near_deadline_but_buy_cutoff(self):
        near = st.RACE_DEADLINE - timedelta(hours=10)
        self.assertTrue(st.topup_needed(6, near))
        too_late = st.RACE_DEADLINE - timedelta(hours=1)
        self.assertFalse(st.topup_needed(6, too_late))

    def test_topup_venue_prefers_missing_us_fill_in_session(self):
        in_session = datetime(2027, 1, 4, 15, 0, tzinfo=UTC)
        self.assertEqual(st.topup_venue(in_session, us_fill_done=False), "us")
        self.assertEqual(st.topup_venue(in_session, us_fill_done=True), "deribit")
        night = datetime(2027, 1, 3, 3, 0, tzinfo=UTC)
        self.assertEqual(st.topup_venue(night, us_fill_done=False), "deribit")


class TestTagging(unittest.TestCase):
    def test_tag_format(self):
        self.assertEqual(st.make_tag("0123abcd", 7), "mf1.0123abcd.7")
        self.assertIsNotNone(st.TAG_RE.fullmatch("mf1.0123abcd.7"))
        with self.assertRaises(ValueError):
            st.make_tag("XYZ", 1)

    def test_seq_epoch_floor_monotonic(self):
        self.assertEqual(st.next_seq(5, 1_700_000_000), 1_700_000_000)
        self.assertEqual(st.next_seq(1_800_000_000, 1_700_000_000), 1_800_000_000)


class TestBotDryRun(unittest.TestCase):
    def test_dry_run_never_posts(self):
        import tempfile
        import bot as bot_mod
        calls = []
        orig = bot_mod.curl_json
        bot_mod.curl_json = lambda *a, **k: calls.append((a, k)) or {}
        try:
            with tempfile.TemporaryDirectory() as td:
                b = bot_mod.Bot("test-key", "0123abcd",
                                Path(td) / "state.json", dry_run=True)
                self.assertTrue(b.place("BTC_USDC-29JAN27-50000-C",
                                        "buy", "0.01", "test"))
                self.assertEqual(calls, [])  # no transport at all
                tag_seq = b.state["seq"]
                b.place("BTC_USDC-29JAN27-50000-C", "sell", "0.01", "test")
                self.assertGreater(b.state["seq"], tag_seq)
        finally:
            bot_mod.curl_json = orig


if __name__ == "__main__":
    unittest.main()
