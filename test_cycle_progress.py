"""No ports: proportional delay progress and read-only presentation."""
import unittest

from cycle_progress import CycleProgress
from experiment_cycle import CycleTiming
import test_manual_controls


class CycleProgressTests(unittest.TestCase):
    def setUp(self):
        self.model = CycleProgress()
        self.model.configure(CycleTiming(100, 50, 100, 50))

    def test_delay_fill_and_nmr_wait_use_only_designed_delays(self):
        for phase, elapsed, fraction in (("t1", 50, 1/6), ("nmr1", 99999, 1/3),
                                         ("t2", 25, 5/12), ("t3", 50, 2/3),
                                         ("nmr2", 99999, 5/6), ("t4", 50, 1)):
            self.model.enter(1, phase, elapsed)
            self.assertAlmostEqual(self.model.fraction, fraction)
        self.assertNotIn("завершён", self.model.text())
        self.model.complete(1)
        self.assertIn("завершён", self.model.text())

    def test_ttl_wait_does_not_advance_and_next_point_resets(self):
        self.model.enter(1, "nmr1")
        for _ in range(5):
            self.assertAlmostEqual(self.model.fraction, 1/3)
            self.assertIn("ожидание TTL", self.model.text())
        self.model.complete(1)
        self.model.new_point(2)
        self.assertEqual(self.model.fraction, 0)
        self.assertEqual(self.model.point, 2)

    def test_pause_error_and_interrupted_t4_never_falsely_complete(self):
        self.model.enter(2, "t4", 10)
        fraction = self.model.fraction
        self.model.pause(2)
        self.assertEqual(self.model.fraction, fraction)
        self.model.complete(2, interrupted=True)
        self.assertEqual(self.model.fraction, fraction)
        self.assertIn("прервана", self.model.text())
        self.model.abort()
        self.assertEqual(self.model.fraction, fraction)

    def test_one_spectrum_excludes_unused_delays(self):
        self.model.configure(CycleTiming(100, 50, 999, 999), 1)
        self.assertEqual(self.model.segments, (("t1", 100), ("t2", 50)))
        self.model.enter(1, "t2", 25)
        self.assertAlmostEqual(self.model.fraction, 5/6)

    def test_zero_or_invalid_times_are_safe(self):
        self.model.configure(CycleTiming(0, 0, 0, 0))
        self.model.enter(1, "nmr2")
        self.assertEqual(self.model.fraction, 0)
        self.assertIn("ожидание TTL", self.model.text())
        self.model.configure(None)
        self.assertEqual(self.model.segments, ())
        self.assertIn("Проверьте", self.model.text())


class CycleWorkbenchTests(unittest.TestCase):
    setUp = test_manual_controls.ManualControlsTests.setUp
    tearDown = test_manual_controls.ManualControlsTests.tearDown

    def prepare(self):
        app = self.app
        app.operation_mode.set("automatic-arduino")
        app._operation_mode_changed()
        for key, seconds in zip(("t1", "t2", "t3", "t4"), (100, 50, 100, 50)):
            app.cycle_vars[key].set(str(seconds))
        app._update_operation_mode_controls()
        return app

    def test_boundaries_match_one_third_one_half_five_sixths(self):
        app = self.prepare()
        app.cycle_progress_bar.refresh(force=True)
        for actual, expected in zip(app.cycle_progress_bar.boundary_fractions, (1/3, 1/2, 5/6)):
            self.assertAlmostEqual(actual, expected)
        self.assertEqual(len(app.cycle_progress_bar.boundary_fractions), 3)
        for key, seconds in zip(("t1", "t2", "t3", "t4"), (100, 50, 100, 50)):
            self.assertEqual(app.plan_overview.delay_values[key].cget("text"), f"{seconds} с")

    def test_events_update_cycle_progress_and_preserve_ttl_wait(self):
        app = self.prepare()
        point = test_manual_controls.build_plan(start=10, stop=10, step=1, ratio=4, dwell_s=100)[0]
        app.events.put(("cycle_stage", (1, "t1", 100)))
        app.events.put(("cycle_progress", (1, "t1", 50, 100)))
        app._consume_events()
        self.assertAlmostEqual(app.cycle_progress_state.fraction, 1/6)
        app.events.put(("nmr_trigger_wait", (point, 1)))
        app._consume_events()
        self.assertAlmostEqual(app.cycle_progress_state.fraction, 1/3)
        self.assertIn("ожидание TTL", app.cycle_progress_var.get())
        app.events.put(("runner_error", "USB lost"))
        app._consume_events()
        self.assertEqual(app.cycle_progress_state.state, "error")
        app.service.submit.assert_not_called()

    def test_progress_scrolls_after_grid_and_duration_is_in_plan(self):
        app = self.prepare()
        app.geometry("1180x820")
        app.deiconify()
        app.notebook.select(2)
        app.update()
        panel = app.form_panels[2]
        self.assertIs(app.run_status_frame.master, panel.content)
        self.assertGreater(panel.content.pack_slaves().index(app.run_status_frame),
                           panel.content.pack_slaves().index(app.experiment_columns))
        self.assertIs(app.plan_duration_label.master, app.design_summary_frame)
        self.assertEqual(str(app.plan_duration_label.cget("textvariable")), str(app.total_time_var))
        self.assertLessEqual(int(app.cycle_progress_bar.cget("height")), 20)
        self.assertFalse(any(app.cycle_progress_bar.type(item) == "text"
                             for item in app.cycle_progress_bar.find_all()))
        self.assertLess(app.recent_events_frame.winfo_width(), app.winfo_width() - 100)
        self.assertGreater(int(app.schedule_tree.cget("height")), 5)
        for size in ("780x540", "1180x820"):
            app.geometry(size)
            app.update()
            right = app.winfo_rootx() + app.winfo_width()
            bottom = app.winfo_rooty() + app.winfo_height()
            panel.canvas.yview_moveto(1)
            app.update()
            for widget in (app.run_progress, app.cycle_progress_bar, app.stop_experiment_button):
                self.assertTrue(widget.winfo_viewable())
                self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), right)
                self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(), bottom)
            before = app.run_status_frame.winfo_rooty()
            panel.canvas.yview_moveto(0)
            app.update()
            self.assertGreater(app.run_status_frame.winfo_rooty(), before)
