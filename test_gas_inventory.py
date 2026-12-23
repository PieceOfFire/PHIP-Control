"""No serial ports or networking; deterministic gas balance tests."""

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from bronkhorst_gui import ConfigStore, ExperimentPoint
from experiment_cycle import CycleTiming, ExperimentTimeEstimate
from gas_inventory import ATM_BAR, GasInventory, cylinder_litres, litres_per_unit, default_flow_reference
import test_manual_controls as manual


def mfc(flow=600, serial="MFC-A", gas="H2", unit="mls/min"):
    return replace(manual.device(serial), measured_flow=flow, fluid_name=gas, unit=unit, capacity=1000)


class GasBalanceTests(unittest.TestCase):
    def test_cylinder_gauge_pressure_temperature_and_atmospheric_residual(self):
        self.assertAlmostEqual(cylinder_litres(10, ATM_BAR), 10)
        self.assertAlmostEqual(cylinder_litres(50, 200), 9869.232667, places=5)
        self.assertEqual(cylinder_litres(50, 0), 0)
        self.assertLess(cylinder_litres(50, 200, 30), cylinder_litres(50, 200, 20))

    def test_invalid_inputs_never_create_stock(self):
        for volume, pressure, temperature in ((0, 10, 20), (1, -1, 20), (1, 10, -273.15), (1, float("nan"), 20), (1e308, 1e308, 20)):
            with self.assertRaises(ValueError):
                cylinder_litres(volume, pressure, temperature)

    def test_volume_units_and_reference_conversion(self):
        self.assertEqual(default_flow_reference("mls/min"), 20)
        self.assertEqual(default_flow_reference("mln/min"), 0)
        self.assertAlmostEqual(litres_per_unit("mls/min"), .001)
        self.assertAlmostEqual(litres_per_unit("ln/min", 0), 293.15 / 273.15)
        self.assertAlmostEqual(litres_per_unit("l/min", 20, 2 * ATM_BAR), 2)
        for unit in ("kg/h", "g/min", "unknown", "ml/h"):
            with self.assertRaises(ValueError):
                litres_per_unit(unit)

    def test_measured_flow_not_setpoint_is_integrated_and_debited(self):
        inventory = GasInventory(clock=lambda: 0)
        inventory.set_cylinder("MFC-A", "H2", 10, ATM_BAR)
        device = replace(mfc(), setpoint_flow=0)
        inventory.begin(["MFC-A"], [device])
        for t in range(1, 61):
            inventory.sample([device], now=t)
        self.assertAlmostEqual(inventory.used["MFC-A"], .6)
        self.assertAlmostEqual(inventory.records["MFC-A"]["remaining_l"], 9.4)

    def test_trapezoid_and_negative_noise(self):
        inventory = GasInventory(clock=lambda: 0)
        inventory.begin(["MFC-A"], [mfc(0)])
        inventory.sample([mfc(1200)], now=2)
        self.assertAlmostEqual(inventory.used["MFC-A"], .02)
        inventory.sample([mfc(-.1)], now=4)
        self.assertAlmostEqual(inventory.used["MFC-A"], .04)

    def test_missing_reading_and_disconnect_are_not_zero_filled(self):
        inventory = GasInventory(clock=lambda: 0)
        inventory.set_cylinder("MFC-A", "H2", 10, ATM_BAR)
        inventory.begin(["MFC-A"], [mfc()])
        inventory.sample([mfc()], now=2)
        inventory.sample([mfc(None)], now=3)
        inventory.sample([mfc()], now=4)
        inventory.sample([], now=5)
        inventory.sample([mfc()], now=6)
        self.assertAlmostEqual(inventory.used["MFC-A"], .02)
        self.assertIn("MFC-A", inventory.incomplete)
        self.assertTrue(inventory.records["MFC-A"]["tracking_incomplete"])

    def test_long_telemetry_gap_is_not_extrapolated(self):
        inventory = GasInventory(clock=lambda: 0)
        inventory.begin(["MFC-A"], [mfc()])
        inventory.sample([mfc()], now=120)
        self.assertEqual(inventory.used, {})
        self.assertIn("MFC-A", inventory.incomplete)

    def test_other_gas_does_not_debit_saved_cylinder(self):
        inventory = GasInventory(clock=lambda: 0)
        inventory.set_cylinder("MFC-A", "H2", 10, ATM_BAR)
        inventory.sample([mfc(gas="He")], now=0)
        inventory.sample([mfc(gas="He")], now=2)
        self.assertEqual(inventory.records["MFC-A"]["remaining_l"], 10)

    def test_next_experiment_resets_counter_not_stock_and_manual_flow_counts(self):
        clock = [0]
        inventory = GasInventory(clock=lambda: clock[0])
        inventory.set_cylinder("MFC-A", "H2", 10, ATM_BAR)
        inventory.begin(["MFC-A"], [mfc()])
        inventory.sample([mfc()], now=2)
        inventory.finish()
        inventory.sample([mfc()], now=4)
        self.assertAlmostEqual(inventory.used["MFC-A"], .02)
        self.assertAlmostEqual(inventory.records["MFC-A"]["remaining_l"], 9.96)
        clock[0] = 4
        inventory.begin(["MFC-A"], [mfc()])
        self.assertEqual(inventory.used, {})
        inventory.sample([mfc()], now=6)
        self.assertAlmostEqual(inventory.used["MFC-A"], .02)
        self.assertAlmostEqual(inventory.records["MFC-A"]["remaining_l"], 9.94)

    def test_plan_repeats_split_and_one_two_spectrum_estimates(self):
        inventory = GasInventory()
        plan = [ExperimentPoint(i, 600, 480, 120, 100) for i in range(1, 4)]
        timing = CycleTiming(100, 50, 100, 50)
        for spectra, nmr, seconds in ((1, 0, 150), (1, 20, 170), (2, 0, 300), (2, 20, 340)):
            estimate = ExperimentTimeEstimate(3, timing, spectra, nmr)
            self.assertEqual(estimate.per_point_s, seconds)
            result = inventory.predict(plan, mfc(), mfc(serial="MFC-B"), seconds)
            self.assertAlmostEqual(result["MFC-A"], .480 * seconds / 60 * 3)
            self.assertAlmostEqual(result["MFC-B"], .120 * seconds / 60 * 3)
            single = inventory.predict(plan, mfc(), None, seconds)
            self.assertAlmostEqual(single["MFC-A"], .600 * seconds / 60 * 3)

    def test_stock_never_negative_and_reload_preserves_remaining(self):
        inventory = GasInventory(clock=lambda: 0)
        inventory.set_cylinder("MFC-A", "H2", .001, ATM_BAR)
        inventory.sample([mfc()], now=0)
        inventory.sample([mfc()], now=2)
        self.assertEqual(inventory.records["MFC-A"]["remaining_l"], 0)
        self.assertEqual(GasInventory(inventory.records).records, inventory.records)
        self.assertEqual(GasInventory({"bad": {"remaining_l": 1}}).records, {})

    def test_legacy_stock_is_removed_from_config_without_losing_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"roles": {"A": "H2"}, "other": 123,
                                       "gas_cylinders": {"A": {"remaining_l": 123}}}), encoding="utf8")
            store = ConfigStore(path)
            store.save_theme("light")
            saved = ConfigStore(path)
            self.assertEqual(saved.raw["other"], 123)
            self.assertEqual(saved.roles, {"A": "H2"})
            self.assertNotIn("gas_cylinders", saved.raw)
            self.assertNotIn("gas_cylinders", json.loads(path.read_text(encoding="utf8")))
            self.assertFalse(path.with_suffix(".json.tmp").exists())


class GasUITests(unittest.TestCase):
    setUp = manual.ManualControlsTests.setUp
    tearDown = manual.ManualControlsTests.tearDown
    def test_cylinder_uses_profile_gas_and_does_not_write_hardware(self):
        app = self.app
        app._update_devices([mfc()])
        app.cylinder_vars["volume_l"].set("10")
        app.cylinder_vars["pressure_bar_g"].set("100")
        app.store.save_gas_cylinders = Mock()
        app._save_cylinder()
        self.assertEqual(app.gas_inventory.records["MFC-A"]["gas"], "H2")
        app.store.save_gas_cylinders.assert_not_called()
        app.service.submit.assert_not_called()

    def test_stock_from_legacy_config_is_not_loaded_in_new_session(self):
        app = self.app
        app.store.gas_cylinders = {"MFC-A": {"gas": "H2", "remaining_l": 123}}
        app._init_gas_inventory()
        self.assertFalse(app.gas_inventory.records)

    def test_poll_keeps_unsaved_cylinder_input(self):
        app = self.app
        app._update_devices([mfc()])
        app.cylinder_vars["volume_l"].set("37")
        app._update_devices([mfc(500)])
        self.assertEqual(app.cylinder_vars["volume_l"].get(), "37")

    def test_shortage_and_nmr_estimate_shown_before_start(self):
        app = self.app
        app._update_devices([mfc()])
        app.gas_inventory.set_cylinder("MFC-A", "H2", .001, ATM_BAR)
        app.expected_spectrum_var.set("20")
        app._refresh_gas_panel()
        self.assertIn("НЕ ХВАТАЕТ", app.gas_status_var.get())
        summary = app._gas_start_summary()
        self.assertIn("НЕ ХВАТАЕТ", summary)
        self.assertIn("с оценкой ЯМР", summary)
        app.expected_spectrum_var.set("0")
        self.assertIn("без ЯМР", app._gas_start_summary())

    def test_profile_mismatch_does_not_show_stock_as_available(self):
        app = self.app
        app._update_devices([mfc()])
        app.gas_inventory.set_cylinder("MFC-A", "H2", 10, 100)
        app._update_devices([mfc(gas="He")])
        self.assertIn("не совпадает", app.gas_status_var.get())
        self.assertEqual(app.gas_tree.item("MFC-A", "values")[-1], "—")


if __name__ == "__main__":
    unittest.main()
