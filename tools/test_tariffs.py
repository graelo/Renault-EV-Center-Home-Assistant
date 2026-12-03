"""Run with ``python3 tools/test_tariffs.py`` (no Home Assistant required)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "renault_ev_center"))
from tariffs import CounterTariffWindow, TariffClock, grid_cost, is_off_peak, parse_home_rate, tariff_period


class HomeTariffsTest(unittest.TestCase):
    def test_zlinky_states(self):
        for state in ("HEURE CREUSE", "HEURES CREUSES", "  heures   creuses ", "HC", "HC.."):
            with self.subTest(state=state):
                self.assertTrue(is_off_peak(state))
        for state in ("HEURE PLEINE", "HEURES PLEINES", "HP..", "unknown", "unavailable", "", None):
            with self.subTest(state=state):
                self.assertFalse(is_off_peak(state))

    def test_tariff_period_for_display(self):
        for state, period in (
            ("HEURE CREUSE", "off_peak"), ("HEURES CREUSES", "off_peak"),
            ("HEURE PLEINE", "peak"), ("  heures pleines ", "peak"), ("HP..", "peak"),
            ("unknown", "fallback"), ("unavailable", "fallback"), ("unexpected", "fallback"),
        ):
            with self.subTest(state=state):
                self.assertEqual(tariff_period(state), period)

    def test_home_rate_validation(self):
        for rate in ("0", 0.145, 10.0):
            self.assertEqual(parse_home_rate(rate), float(rate))
        for rate in (None, "invalid", "nan", float("inf"), -0.01, 10.01):
            self.assertIsNone(parse_home_rate(rate))

    def test_counter_delta_crossing_tariff_boundary(self):
        clock = TariffClock(0, "HEURE PLEINE")
        meter = CounterTariffWindow()
        # The same meter reading spans two polls; do not throw away the first interval.
        self.assertEqual(meter.sample(*clock.sample(12), delta=0), 0)
        clock.observe(15, "HEURE CREUSE")
        share = meter.sample(*clock.sample(60), delta=4)
        self.assertEqual(4 * share, 3)
        self.assertAlmostEqual(grid_cost(4, 4 * share, 0.30, 0.20), 0.90)
        self.assertEqual(meter.sample(*clock.sample(80), delta=1), 1)

    def test_outage_and_return_within_one_sample(self):
        clock = TariffClock(0, "HEURES CREUSES")
        clock.observe(10, "unavailable")
        clock.observe(20, None)
        clock.observe(35, "HEURES CREUSES")
        clock.observe(50, "HEURES PLEINES")
        self.assertEqual(clock.sample(40), (40, 15))
        self.assertEqual(clock.sample(40), (0, 0))
        self.assertEqual(clock.sample(55), (15, 10))
        self.assertEqual(clock.sample(60), (5, 0))

    def test_power_and_grid_fraction(self):
        clock = TariffClock(0, "HEURES PLEINES")
        clock.observe(1800, "HEURES CREUSES")
        seconds, off_peak_seconds = clock.sample(3600)
        # 6 kW charger, 2 kW grid import; the other 4 kW keep the solar rate.
        total_kwh = 6 * seconds / 3600
        grid_kwh = 2 * seconds / 3600
        off_peak_grid_kwh = 2 * off_peak_seconds / 3600
        self.assertAlmostEqual(grid_cost(grid_kwh, off_peak_grid_kwh, 0.30, 0.20), 0.50)
        self.assertAlmostEqual(grid_cost(grid_kwh, off_peak_grid_kwh, 0.30, 0.20)
                               + (total_kwh - grid_kwh) * 0.05, 0.70)

    def test_counter_resets_missing_samples_and_new_sessions(self):
        meter = CounterTariffWindow()
        meter.sample(60, 60, delta=0)
        self.assertEqual(meter.sample(10, 0, delta=-1), 0)
        self.assertEqual(meter.sample(10, 0, delta=2), 0)
        meter.sample(60, 60, delta=0)
        self.assertEqual(meter.sample(10, 0, delta=None), 0)
        self.assertEqual(meter.sample(10, 0, delta=2), 0)
        meter.sample(60, 60, delta=0)
        meter.reset()
        self.assertEqual(meter.sample(10, 0, delta=2), 0)

    def test_flat_rate_fallback_and_clamp(self):
        # A session may include kWh measured only at the end or while HA was offline.
        self.assertAlmostEqual(grid_cost(10, 4, 0.30, 0.20), 2.60)
        self.assertAlmostEqual(grid_cost(10, 0, 0.30, 0.20), 3.00)
        self.assertAlmostEqual(grid_cost(2, 4, 0.30, 0.20), 0.40)
        self.assertAlmostEqual(grid_cost(2, 2, 0.30, 0.00), 0.00)


if __name__ == "__main__":
    unittest.main()
