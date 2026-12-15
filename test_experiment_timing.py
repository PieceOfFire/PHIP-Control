"""Offline timing and one-spectrum checks; no device ports are opened."""

import queue
import unittest
from unittest.mock import Mock, patch

from bronkhorst_gui import ExperimentPoint, ExperimentRunner
from experiment_cycle import ArduinoValveController, CycleTiming, ExperimentTimeEstimate, format_duration
from test_arduino_protocol import ConfirmingArduino, FakeMFCService
from test_experiment_cycle import drain
import test_manual_controls as manual
from test_manual_controls import device


class DurationTests(unittest.TestCase):
    def test_duration_format_and_optional_nmr_estimate(self):
        self.assertEqual(format_duration(3661.1), "01:01:02")
        one = ExperimentTimeEstimate(3, CycleTiming(10, 20, 30, 40), 1)
        self.assertEqual(one.total_s, 90)
        self.assertIn("ЯМР не учтено", one.total_text())
        two = ExperimentTimeEstimate(3, CycleTiming(10, 20, 30, 40), 2, 5)
        self.assertEqual(two.total_s, 330)
        self.assertIn("≈ 00:05:30", two.total_text())

    def test_unknown_nmr_wait_does_not_consume_future_delays(self):
        estimate = ExperimentTimeEstimate(2, CycleTiming(10, 20), 1)
        estimate.enter(1, "t1", now=0)
        self.assertEqual(estimate.remaining_s(now=5), 55)
        estimate.enter(1, "nmr1", now=10)
        self.assertEqual(estimate.remaining_s(now=200), 50)
        self.assertIn("ожидание TTL", estimate.remaining_text(now=200))
        estimate.enter(1, "t2", now=200)
        self.assertEqual(estimate.remaining_s(now=205), 45)
        estimate.complete_point(1)
        self.assertEqual(estimate.remaining_s(now=1000), 30)
        estimate.complete_point(2)
        self.assertEqual(estimate.remaining_s(now=1000), 0)

    def test_nmr_overrun_recovery_and_restarted_t1(self):
        estimate = ExperimentTimeEstimate(1, CycleTiming(10, 20, 30, 40), 2, 5)
        estimate.enter(1, "nmr2", now=100)
        self.assertEqual(estimate.remaining_s(now=102), 43)
        self.assertEqual(estimate.remaining_s(now=200), 40)
        estimate.recovering = True
        self.assertIn("приостановлена", estimate.remaining_text(now=200))
        estimate.enter(1, "t1", now=300)
        self.assertFalse(estimate.recovering)
        self.assertEqual(estimate.remaining_s(now=300), 110)

    def test_invalid_estimates_rejected(self):
        for value in (-1, float("nan"), float("inf"), 86401):
            with self.subTest(value=value), self.assertRaises(ValueError):
                ExperimentTimeEstimate(1, CycleTiming(), 1, value)
        for count in (0, 3, True):
            with self.subTest(count=count), self.assertRaises(ValueError):
                ExperimentTimeEstimate(1, CycleTiming(), count)


class SingleSpectrumRunnerTests(unittest.TestCase):
    def test_one_spectrum_runs_t1_t2_only_with_unique_point_ids_and_final_zero(self):
        mfc, arduino, events = FakeMFCService(), ConfirmingArduino(), queue.Queue()
        points = [ExperimentPoint(i, 10, 10, 0, 1) for i in range(1, 4)]
        runner = ExperimentRunner(mfc, points, "A", None, events, arduino=arduino,
                                  cycle=CycleTiming(1, 2, 300, 400), spectra_per_point=1)
        runner._wait_delay = Mock()
        runner.run()
        self.assertEqual([(call.args[1], call.args[2]) for call in runner._wait_delay.call_args_list],
                         [("t1", 1), ("t2", 2)] * 3)
        observed = drain(events)
        self.assertEqual([payload[1] for name, payload in observed if name == "spectrum_confirmed"], [1, 1, 1])
        self.assertEqual(sum(name == "point_completed" for name, _ in observed), 3)
        triggers = [call[1] for call in arduino.calls if call[0] == "trigger"]
        self.assertEqual(len(triggers), 3)
        self.assertEqual(len({(p["run_id"], p["point"]) for p in triggers}), 3)
        self.assertFalse(any(call[0] == "valves" for call in arduino.calls))
        self.assertEqual([name for name, _ in mfc.commands], ["set", "set", "set", "zero"])

    def test_valve_cycle_cannot_be_started_with_one_spectrum(self):
        events, arduino = queue.Queue(), ConfirmingArduino()
        with self.assertRaises(ValueError):
            ExperimentRunner(FakeMFCService(), [], "A", None, events, arduino=arduino,
                             valves=ArduinoValveController(arduino, events), spectra_per_point=1)

    def test_failed_single_spectrum_aborts_and_zeroes_without_next_point(self):
        mfc, arduino, events = FakeMFCService(), ConfirmingArduino(), queue.Queue()
        arduino.submit = Mock(side_effect=TimeoutError("no NMR TTL"))
        points = [ExperimentPoint(i, 10, 10, 0, 0) for i in (1, 2)]
        runner = ExperimentRunner(mfc, points, "A", None, events, arduino=arduino,
                                  cycle=CycleTiming(0, 0), spectra_per_point=1)
        runner.run()
        self.assertEqual([name for name, _ in mfc.commands], ["set", "zero"])
        self.assertIn("runner_error", [name for name, _ in drain(events)])
        arduino.submit.assert_called_once()

    def test_stop_in_single_spectrum_t2_does_not_advance(self):
        mfc, arduino, events = FakeMFCService(), ConfirmingArduino(), queue.Queue()
        runner = ExperimentRunner(mfc, [ExperimentPoint(i, 10, 10, 0, 0) for i in (1, 2)],
                                  "A", None, events, arduino=arduino,
                                  cycle=CycleTiming(0, 60), spectra_per_point=1)
        original_wait = runner._wait_delay
        def stop_after_acquisition(point, stage, seconds):
            if stage == "t2":
                runner.cancel()
            original_wait(point, stage, seconds)
        runner._wait_delay = stop_after_acquisition
        runner.run()
        self.assertEqual(sum(call[0] == "trigger" for call in arduino.calls), 1)
        self.assertEqual([name for name, _ in mfc.commands], ["set", "zero"])
        self.assertNotIn("point_completed", [name for name, _ in drain(events)])


class TimingGuiTests(unittest.TestCase):
    setUp = manual.ManualControlsTests.setUp
    tearDown = manual.ManualControlsTests.tearDown

    def test_one_spectrum_hides_unused_delays_and_valve_mode_remains_two(self):
        app = self.app
        app.operation_mode.set("automatic-arduino")
        app._operation_mode_changed()
        app.spectra_per_point_var.set("1")
        app.cycle_vars["t1"].set("10")
        app.cycle_vars["t2"].set("20")
        app.cycle_vars["t3"].set("not used")
        app.cycle_vars["t4"].set("40")
        self.assertEqual(app._current_cycle(), CycleTiming(10, 20, 0, 0))
        self.assertEqual(app.cycle_field_frames["t3"].winfo_manager(), "")
        self.assertEqual(app.cycle_field_frames["t4"].winfo_manager(), "")
        self.assertEqual(app.cycle_field_frames["t2"].winfo_manager(), "grid")
        self.assertEqual(app.cycle_diagram.spectra_per_point, 1)
        self.assertIn("Спектров на каждую точку: 1", app.design_overview_var.get())
        app.cycle_vars["t3"].set("30")
        app.operation_mode.set("automatic-arduino-valves")
        app._operation_mode_changed()
        self.assertEqual(app._spectra_per_point(), 2)
        self.assertEqual(app._current_cycle(), CycleTiming(10, 20, 30, 40))
        self.assertEqual(app.cycle_field_frames["t3"].winfo_manager(), "grid")
        self.assertEqual(app.spectra_choice_frame.winfo_manager(), "")
        app.operation_mode.set("automatic-arduino")
        app._operation_mode_changed()
        self.assertEqual(app._spectra_per_point(), 1)

    def test_plan_duration_counts_repeats_and_optional_acquisition_time(self):
        app = self.app
        app.plan_mode_var.set("custom")
        app.custom_flows_var.set("10 10 20")
        app.point_repeats_var.set("2")
        app.spectra_per_point_var.set("1")
        app.cycle_vars["t1"].set("1")
        app.cycle_vars["t2"].set("2")
        self.assertIn("00:00:18", app.total_time_var.get())
        app.expected_spectrum_var.set("5")
        self.assertIn("00:00:48", app.total_time_var.get())
        app.expected_spectrum_var.set("nan")
        self.assertIn("проверьте", app.total_time_var.get())

    def test_save_preserves_single_spectrum_choice_and_hidden_times(self):
        app = self.app
        app.operation_mode.set("automatic-arduino")
        app.spectra_per_point_var.set("1")
        app.cycle_vars["t3"].set("3.5")
        app.cycle_vars["t4"].set("4.5")
        app.expected_spectrum_var.set("12,5")
        app.store.save_experiment = Mock()
        app._save_experiment_design()
        saved = app.store.save_experiment.call_args.args[0]
        self.assertEqual(saved["spectra_per_point"], 1)
        self.assertEqual(saved["expected_spectrum_s"], 12.5)
        self.assertEqual(float(saved["t3"]), 3.5)
        self.assertEqual(float(saved["t4"]), 4.5)
        app.runner = Mock(is_alive=Mock(return_value=True), valves=None)
        app._update_operation_mode_controls()
        self.assertEqual(str(app.spectra_choice.cget("state")), "disabled")

    def test_start_passes_count_and_progress_uses_one_not_two(self):
        app = self.app
        app._update_devices([device()])
        app.operation_mode.set("automatic-arduino")
        app._operation_mode_changed()
        app.spectra_per_point_var.set("1")
        app.plan_vars["stop"].set("20")
        app.arduino_port_var.set("COM_NMR_TEST")
        app.arduino.settings.update(port="COM_NMR_TEST", baudrate=115200)
        app.arduino.ready = True
        with patch("bronkhorst_gui.messagebox.askyesno", return_value=True) as confirm, \
             patch("bronkhorst_gui.ExperimentRunner") as constructor:
            constructor.return_value.is_alive.return_value = True
            app._start_experiment()
            self.assertEqual(constructor.call_args.kwargs["spectra_per_point"], 1)
            self.assertFalse(hasattr(app, "control_enabled"))
            self.assertIn("Длительность плана", confirm.call_args.args[1])
            point = app.active_plan[0]
            app.events.put(("nmr_trigger_wait", (point, 1)))
            app._consume_events()
            self.assertIn("спектр 1/1", app.progress_var.get())
            self.assertIn("Осталось", app.remaining_time_var.get())
            self.assertIn("ЯМР не учтено", app.remaining_time_var.get())


if __name__ == "__main__":
    unittest.main()
