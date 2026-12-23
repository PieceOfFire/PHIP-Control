"""Compact layout checks only: all device workers are mocked."""
import unittest
from tkinter import ttk

import test_manual_controls


class WorkbenchLayoutTests(unittest.TestCase):
    setUp = test_manual_controls.ManualControlsTests.setUp
    tearDown = test_manual_controls.ManualControlsTests.tearDown

    def test_concise_labels_keep_status_and_time_without_instruction_paragraphs(self):
        def labels(parent):
            for child in parent.winfo_children():
                if isinstance(child, ttk.Label):
                    yield child
                yield from labels(child)
        widgets = list(labels(self.app))
        text = "\n".join(str(widget.cget("text")) for widget in widgets)
        for removed in ("Расход удерживается на протяжении", "Ненулевое значение используется",
                        "Один MFC получает весь поток", "Снимите галочку для полного обмена",
                        "Никакой сортировки", "Пример: 100 110", "Каждый повтор — полный цикл"):
            self.assertNotIn(removed, text)
        self.assertNotIn("Программный стоп", text)
        self.assertEqual(self.app.title(), "PHIP Control")
        self.assertIn("ON/OFF — питание катушки, не положение клапана.", text)
        variables = {str(widget.cget("textvariable")) for widget in widgets}
        for variable in (self.app.total_time_var, self.app.remaining_time_var, self.app.progress_var):
            self.assertIn(str(variable), variables)
        self.assertNotIn(str(self.app.operation_mode_hint), variables)
        for label in self.app.plan_field_labels.values():
            self.assertNotEqual(str(label.cget("style")), "Muted.TLabel")

    def mode(self, value):
        self.app.operation_mode.set(value)
        self.app._operation_mode_changed()
        self.app.update_idletasks()

    def test_relay_choice_is_in_design_without_connection_or_pulse_test(self):
        self.assertIs(self.app.relay_setup_frame.master, self.app.relay_design_frame.master)
        self.assertIsNot(self.app.relay_setup_frame.master, self.app.experiment_columns)
        self.assertFalse(hasattr(self.app, "relay_test_button"))
        self.assertFalse(hasattr(self.app, "_request_relay_test"))
        self.mode("automatic-arduino")
        self.assertEqual(self.app.relay_setup_frame.winfo_manager(), "")
        self.mode("automatic-arduino-valves")
        self.assertEqual(self.app.relay_setup_frame.winfo_manager(), "pack")
        self.app.relay_selection_var.set("2")
        self.mode("automatic-arduino")
        self.mode("automatic-arduino-valves")
        self.assertEqual(self.app._selected_relay_mask(), 2)
        self.app.service.submit.assert_not_called()

    def test_shared_arduino_connection_is_below_mfc_settings_in_every_mode(self):
        panel = self.app.form_panels[0].content
        self.assertIs(self.app.arduino_frame.master, panel)
        sections = panel.pack_slaves()
        self.assertEqual(sections[-2].cget("text"), "Подключённые приборы")
        self.assertIs(sections[-1], self.app.arduino_frame)
        self.assertFalse(hasattr(self.app, "manual_arduino_port_box"))
        for mode in ("manual", "automatic-arduino", "automatic-arduino-valves"):
            self.mode(mode)
            self.app.notebook.select(0)
            self.app.deiconify()
            self.app.update()
            self.assertEqual(self.app.arduino_frame.winfo_manager(), "pack")
            self.assertTrue(self.app.arduino_connect_button.winfo_viewable())
        self.app.service.submit.assert_not_called()

    def test_shared_connection_is_locked_during_run_and_held_relay(self):
        from unittest.mock import Mock
        self.app.runner = Mock(is_alive=Mock(return_value=True), valves=None)
        self.app._update_operation_mode_controls()
        for widget in (self.app.arduino_connect_button, self.app.arduino_disconnect_button,
                       self.app.arduino_port_box, *self.app.arduino_setting_entries):
            self.assertEqual(str(widget.cget("state")), "disabled")
        self.app.runner = None
        self.app.manual_valve_requires_off = True
        self.app.arduino.ready = True
        self.app._update_operation_mode_controls()
        self.assertEqual(str(self.app.arduino_connect_button.cget("state")), "disabled")
        self.assertEqual(str(self.app.arduino_disconnect_button.cget("state")), "disabled")
        self.app.manual_valve_requires_off = False
        self.app._update_operation_mode_controls()
        self.assertEqual(str(self.app.arduino_connect_button.cget("state")), "normal")

    def test_shared_connection_refresh_only_lists_ports(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        self.app.store.discovery["include_non_usb"] = False
        self.app.arduino.submit = Mock()
        with patch("bronkhorst_gui.list_ports.comports", return_value=[SimpleNamespace(device="COM_TEST", vid=123)]):
            self.app._update_available_ports()
        self.assertEqual(tuple(self.app.arduino_port_box.cget("values")), ("Автоматически", "COM_TEST"))
        self.assertEqual(self.app.arduino_port_var.get(), "Автоматически")
        self.app.arduino.submit.assert_not_called()

    def test_manual_panel_has_link_to_the_shared_connection_tab(self):
        self.app.notebook.select(2)
        link = next(widget for widget in self.app.manual_valve_frame.winfo_children()
                    if isinstance(widget, ttk.Button) and widget.cget("text") == "Подключение Arduino ↗")
        link.invoke()
        self.assertEqual(self.app.notebook.index("current"), 0)

    def test_advanced_connection_fields_collapse_without_changing_values(self):
        self.mode("automatic-arduino")
        self.assertEqual(self.app.arduino_details_frame.winfo_manager(), "")
        self.app.arduino_baudrate_var.set("115200")
        self.app.arduino_timeout_var.set("240")
        self.app.arduino_details_checkbutton.invoke()
        self.assertEqual(self.app.arduino_details_frame.winfo_manager(), "pack")
        self.app.arduino_details_checkbutton.invoke()
        self.assertEqual(self.app.arduino_details_frame.winfo_manager(), "")
        self.assertEqual(self.app.arduino_timeout_var.get(), "240")
        self.assertEqual(self.app.arduino_baudrate_var.get(), "115200")

    def test_four_cards_form_two_equal_columns_and_two_rows(self):
        self.mode("automatic-arduino")
        self.app.notebook.select(2)
        self.app.deiconify()
        for size in ("780x540", "1180x820", "1700x900"):
            self.app.geometry(size)
            self.app.update()
            cards = self.app.experiment_cards
            self.assertEqual(cards, (self.app.design_summary_frame, self.app.readings_frame,
                                     self.app.plan_view_frame, self.app.recent_events_frame))
            for index, card in enumerate(cards):
                self.assertEqual(card.winfo_manager(), "grid")
                self.assertEqual((card.grid_info()["row"], card.grid_info()["column"]), divmod(index, 2))
                self.assertLessEqual(card.winfo_rootx() + card.winfo_width(),
                                     self.app.winfo_rootx() + self.app.winfo_width())
            self.assertLessEqual(abs(cards[0].winfo_width() - cards[1].winfo_width()), 2)
            self.assertEqual(cards[0].winfo_height(), cards[1].winfo_height())
            self.assertEqual(cards[2].winfo_height(), cards[3].winfo_height())

    def test_empty_table_hints_disappear_after_devices_and_validation(self):
        self.mode("automatic-arduino")
        self.assertEqual(self.app.live_empty_label.winfo_manager(), "place")
        self.assertEqual(self.app.schedule_empty_label.winfo_manager(), "place")
        self.assertEqual(tuple(self.app.schedule_tree.cget("displaycolumns")), ("point", "total", "dwell", "status"))
        self.app._update_devices([test_manual_controls.device()])
        self.app.plan_vars["stop"].set("50")
        plan = self.app._validate_plan()
        self.assertIsNotNone(plan)
        self.app._update_operation_mode_controls()
        self.assertEqual(self.app.live_empty_label.winfo_manager(), "")
        self.assertEqual(self.app.schedule_empty_label.winfo_manager(), "")
        self.assertIn(f"{len(plan)} точек", self.app.design_overview_var.get())
        self.app.plan_vars["step"].set("5")
        self.app._update_operation_mode_controls()
        self.assertEqual(self.app.schedule_empty_label.winfo_manager(), "place")

    def test_recent_events_use_the_larger_grid_card_and_manual_stays_compact(self):
        self.mode("automatic-arduino")
        for index in range(15):
            self.app._append_connection_log(f"Event {index}")
        self.assertEqual(self.app.recent_log.get("1.0", "end").strip().splitlines(),
                         [f"Event {index}" for index in range(6, 15)])
        self.mode("manual")
        self.assertEqual(self.app.recent_log.get("1.0", "end").strip().splitlines(),
                         ["Event 12", "Event 13", "Event 14"])
        self.app.service.submit.assert_not_called()

    def test_small_window_keeps_run_actions_in_view_and_sidebar_design_button(self):
        self.mode("automatic-arduino-valves")
        self.app.geometry("780x540")
        self.app.deiconify()
        self.app.notebook.select(2)
        self.app.update()
        right = self.app.winfo_rootx() + self.app.winfo_width()
        bottom = self.app.winfo_rooty() + self.app.winfo_height()
        for button in (self.app.start_experiment_button, self.app.stop_experiment_button):
            self.assertTrue(button.winfo_viewable())
            self.assertLessEqual(button.winfo_rootx() + button.winfo_width(), right)
            self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), bottom)
        self.assertIs(self.app.open_design_button.master, self.app.design_summary_frame)


if __name__ == "__main__":
    unittest.main()
