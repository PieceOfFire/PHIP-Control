"""Existing MFC profiles only: all instruments and serial I/O are simulated."""

from dataclasses import replace
import queue
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from tkinter import ttk

from bronkhorst_gui import (SerialService, ServiceCommand, SERIAL_NUMBER, MODEL, FMEASURE, FSETPOINT,
                           CAPACITY, CAPACITY_UNIT, FLUIDSET_INDEX, FLUID_NAME, INLET_PRESSURE)
import test_manual_controls
from test_manual_controls import device


class ProfileServiceTests(unittest.TestCase):
    def setUp(self):
        self.service = SerialService({"timeout_s": 0.4}, {}, queue.Queue())
        self.service.devices = {"MFC-A": device()}
        self.slot = 0
        self.setpoint = 0.0
        self.bad_readback = False
        self.bad_ack = False
        self.client = Mock()
        self.client.readParameter.side_effect = self.read
        self.client.writeParameter.side_effect = self.write
        self.service._client = Mock(return_value=self.client)

    def read(self, parameter):
        return {SERIAL_NUMBER: "MFC-A", MODEL: "EL-FLOW Select", FMEASURE: 0.1,
                FSETPOINT: self.setpoint, FLUIDSET_INDEX: self.slot,
                FLUID_NAME: {0: "N2", 1: "He"}.get(self.slot, ""),
                CAPACITY: {0: 100.0, 1: 20.0}.get(self.slot, 0), CAPACITY_UNIT: "ml/min"}.get(parameter)

    def write(self, parameter, value):
        if parameter == FLUIDSET_INDEX and not self.bad_readback:
            self.slot = value
        return not self.bad_ack

    def test_only_slot_number_is_written_then_gas_and_range_are_read_back(self):
        self.service._activate_fluidset({"MFC-A": 1})
        self.client.writeParameter.assert_called_once_with(FLUIDSET_INDEX, 1)
        actual = self.service.devices["MFC-A"]
        self.assertEqual((actual.fluidset_index, actual.fluid_name, actual.capacity), (1, "He", 20))
        self.assertIsNone(actual.inlet_pressure_bar_a)
        self.assertEqual(self.service.events.get()[0], "devices")

    def test_optional_conditions_never_erase_real_gas_or_index(self):
        actual = self.service._probe(self.client, "COM_TEST_A")
        self.assertEqual(actual.fluid_name, "N2")
        self.assertEqual(actual.fluidset_index, 0)
        self.assertIsNone(actual.inlet_pressure_bar_a)
        self.client.writeParameter.assert_not_called()

    def test_nonzero_or_unreadable_setpoint_blocks_profile_without_any_write(self):
        for value in (1.0, None, float("nan")):
            self.setpoint = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.service._activate_fluidset({"MFC-A": 1})
        self.client.writeParameter.assert_not_called()

    def test_wrong_device_identity_blocks_any_write(self):
        self.client.readParameter.side_effect = lambda p: "OTHER" if p == SERIAL_NUMBER else self.read(p)
        with self.assertRaises(ConnectionError):
            self.service._activate_fluidset({"MFC-A": 1})
        self.client.writeParameter.assert_not_called()

    def test_invalid_profile_indices_are_rejected(self):
        for value in (-1, 8, True, "1", 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.service._activate_fluidset({"MFC-A": value})
        self.client.writeParameter.assert_not_called()

    def test_wrong_readback_or_missing_ack_invalidates_old_range(self):
        for attribute in ("bad_readback", "bad_ack"):
            self.setUp()
            setattr(self, attribute, True)
            with self.subTest(attribute=attribute), self.assertRaises(IOError):
                self.service._activate_fluidset({"MFC-A": 1})
            actual = self.service.devices["MFC-A"]
            self.assertIsNone(actual.capacity)
            self.assertIsNone(actual.fluidset_index)
            self.assertEqual(actual.fluid_name, "Unknown")
            self.client.writeParameter.assert_called_once_with(FLUIDSET_INDEX, 1)

    def test_empty_profile_is_not_treated_as_new_calibration(self):
        with self.assertRaises(IOError):
            self.service._activate_fluidset({"MFC-A": 7})
        self.client.writeParameter.assert_called_once_with(FLUIDSET_INDEX, 7)
        self.assertIsNone(self.service.devices["MFC-A"].capacity)

    def test_removed_condition_write_command_is_rejected_at_service_boundary(self):
        command = ServiceCommand("set_fluid_conditions", {"MFC-A": {"inlet": 99.0}})
        self.service._handle(command)
        self.assertIsInstance(command.error, ValueError)
        self.assertFalse(hasattr(self.service, "_apply_fluid_conditions"))
        self.client.writeParameter.assert_not_called()

    def test_unknown_profile_blocks_nonzero_flow_but_never_zero(self):
        self.service.devices["MFC-A"] = replace(device(), fluidset_index=None, fluid_name="Unknown")
        with self.assertRaises(ValueError):
            self.service._apply({"MFC-A": 5.0})
        self.service.devices["MFC-A"] = replace(device(), capacity=None, fluidset_index=None, fluid_name="Unknown")
        self.service._apply({"MFC-A": 0.0})
        self.client.writeParameter.assert_called_once_with(FSETPOINT, 0.0)


class ProfileGUITests(unittest.TestCase):
    setUp = test_manual_controls.ManualControlsTests.setUp
    tearDown = test_manual_controls.ManualControlsTests.tearDown

    def prepare(self):
        self.app._update_devices([replace(device(), fluid_name="N2", inlet_pressure_bar_a=2.5)])
        return self.app

    def test_no_editable_calibration_fields_or_write_enable_checkbox(self):
        app = self.prepare()
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        widgets = list(descendants(app.form_panels[1].content))
        cylinder_widgets = list(descendants(app.cylinder_frame))
        editable = [widget for widget in widgets if widget not in cylinder_widgets and isinstance(widget, (ttk.Entry, ttk.Combobox, ttk.Spinbox))]
        self.assertEqual(editable, [app.profile_choice])
        self.assertEqual(sum(isinstance(widget, ttk.Entry) for widget in cylinder_widgets), 4)
        self.assertEqual(str(app.profile_choice.cget("state")), "readonly")
        self.assertEqual(tuple(app.profile_choice.cget("values")), tuple(str(i) for i in range(8)))
        self.assertFalse(any(isinstance(widget, ttk.Checkbutton) for widget in widgets))
        self.assertFalse(hasattr(app, "_apply_fluid_conditions"))
        self.assertFalse(hasattr(app, "expected_gas_var"))

    def test_legacy_config_cannot_override_gas_or_profile_conditions(self):
        app = self.app
        app.store.fluid_profiles = {"MFC-A": {"0": {"expected_gas": "Made up gas", "inlet": 99}}}
        self.prepare()
        self.assertEqual(app.profile_gas_var.get(), "N2")
        self.assertEqual(app.inlet_pressure_var.get(), "2.5")
        app._validate_automatic_device(app.devices["MFC-A"])
        app.fluidset_var.set("1")
        self.assertEqual(app.profile_gas_var.get(), "N2")  # Still the ACTUAL active profile.

    def test_disconnect_clears_last_profile_and_gas(self):
        app = self.prepare()
        app._update_devices([])
        self.assertEqual(app.profile_gas_var.get(), "—")
        self.assertEqual(app.fluidset_var.get(), "")
        self.assertEqual(app.inlet_pressure_var.get(), "")
        self.assertEqual(str(app.profile_choice.cget("state")), "disabled")

    def test_unconfirmed_switch_invalidates_previously_checked_plan(self):
        app = self.prepare()
        app.plan_vars["stop"].set("10")
        app._validate_plan()
        self.assertTrue(app.active_plan)
        app.profile_change_pending = True
        app.events.put(("profile_change_finished", ("MFC-A", 1, "Lost acknowledgement")))
        app._consume_events()
        self.assertFalse(app.profile_change_pending)
        self.assertFalse(app.active_plan)
        self.assertIn("Не удалось подтвердить", app.profile_status_var.get())

    def test_switch_updates_from_device_event_only_and_invalidates_old_plan(self):
        app = self.prepare()
        app.plan_vars["stop"].set("10")
        app._validate_plan()
        self.assertTrue(app.active_plan)
        app.fluidset_var.set("1")
        fresh = replace(device(), fluidset_index=1, fluid_name="He", capacity=20)
        app.service.submit.side_effect = lambda *_args, **_kwargs: app.events.put(("devices", [fresh]))
        def inline(*, target, args, **kwargs):
            return SimpleNamespace(start=lambda: target(*args))
        with patch("bronkhorst_gui.messagebox.askyesno", return_value=True), patch("bronkhorst_gui.threading.Thread", side_effect=inline):
            app._activate_fluidset()
        self.assertTrue(app.profile_change_pending)
        self.assertEqual(app.profile_gas_var.get(), "N2")
        app._consume_events()
        self.assertFalse(app.profile_change_pending)
        self.assertEqual(app.profile_gas_var.get(), "He")
        self.assertEqual(app.fluidset_var.get(), "1")
        self.assertEqual(app.devices["MFC-A"].capacity, 20)
        self.assertFalse(app.active_plan)
        self.assertEqual(app.service.submit.call_args.args, ("activate_fluidset", {"MFC-A": 1}))

    def test_busy_and_nonzero_readback_block_profile_activation(self):
        app = self.prepare()
        app.fluidset_var.set("1")
        for scenario in ("running", "pending", "manual", "unreadable", "nonzero"):
            app.runner = Mock(is_alive=Mock(return_value=scenario == "running"))
            app.profile_change_pending = scenario == "pending"
            app.manual_setpoints = {"MFC-A": 1} if scenario == "manual" else {}
            app.devices["MFC-A"] = replace(device(), setpoint_flow=None if scenario == "unreadable" else 5 if scenario == "nonzero" else 0)
            with self.subTest(scenario=scenario), patch("bronkhorst_gui.messagebox.showwarning") as warning:
                app._activate_fluidset()
                warning.assert_called_once()
        app.service.submit.assert_not_called()

    def test_start_and_nonzero_manual_flow_are_locked_while_switching(self):
        app = self.prepare()
        app.profile_change_pending = True
        with patch("bronkhorst_gui.messagebox.showwarning") as warning:
            app._manual_flow_request("MFC-A", 10)
            app._start_experiment()
        self.assertEqual(warning.call_count, 2)
        app.service.submit.assert_not_called()

    def test_confirmation_cancel_sends_no_command(self):
        app = self.prepare()
        app.fluidset_var.set("1")
        with patch("bronkhorst_gui.messagebox.askyesno", return_value=False):
            app._activate_fluidset()
        self.assertFalse(app.profile_change_pending)
        app.service.submit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
