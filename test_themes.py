"""Live theme switching must never rebuild the app or send device commands."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from tkinter import ttk

from bronkhorst_gui import ConfigStore
import theme
import test_manual_controls as manual


class ThemeSettingsTests(unittest.TestCase):
    def test_setting_round_trips_and_preserves_experiment_and_inventory(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"experiment": {"t1": 100}, "gas_cylinders": {"A": {"remaining_l": 5}}}), encoding="utf8")
            store = ConfigStore(path)
            self.assertEqual(store.theme, "dark")
            store.save_theme("light")
            loaded = ConfigStore(path)
            self.assertEqual(loaded.theme, "light")
            self.assertEqual(loaded.experiment, {"t1": 100})
            self.assertEqual(loaded.gas_cylinders, {"A": {"remaining_l": 5}})
            self.assertFalse(path.with_suffix(".json.tmp").exists())

    def test_invalid_or_legacy_setting_defaults_to_dark(self):
        for value in (None, "", "blue", [], {}):
            self.assertEqual(theme.normalize(value), "dark")


class ThemeGUITests(unittest.TestCase):
    setUp = manual.ManualControlsTests.setUp
    tearDown = manual.ManualControlsTests.tearDown

    def change(self, name):
        self.app.theme_var.set(name)
        self.app._change_theme()
        self.app.update_idletasks()

    def test_both_themes_recolor_styles_text_tags_and_canvases(self):
        app = self.app
        app.store.save_theme = Mock()
        app._append_connection_log("12:00:00  ERROR example")
        content = app.connection_log.get("1.0", "end")
        for name in ("light", "dark", "light"):
            self.change(name)
            palette = theme.PALETTES[name]
            self.assertEqual(ttk.Style(app).lookup("TLabel", "foreground"), palette["INK"])
            self.assertEqual(app.connection_log.cget("background"), palette["LOG_BG"])
            self.assertEqual(app.connection_log.tag_cget("error", "foreground"), palette["LOG_ERROR"])
            self.assertEqual(app.info_panel.document.cget("background"), palette["SURFACE"])
            self.assertEqual(app.info_panel.document.tag_cget("section", "foreground"), palette["ACCENT"])
            self.assertEqual(app.info_panel.document.cget("selectforeground"), palette["INK"])
            self.assertEqual(app.cycle_diagram.cget("background"), palette["SURFACE"])
            self.assertEqual(app.cycle_progress_bar.cget("background"), palette["SURFACE"])
            self.assertEqual(app.form_panels[0].canvas.cget("background"), palette["BG"])
            self.assertEqual(app.connection_log.get("1.0", "end"), content)
        self.assertEqual(app.store.save_theme.call_count, 3)
        app.service.submit.assert_not_called()

    def test_switch_keeps_experiment_state_and_unsaved_fields(self):
        app = self.app
        app.store.save_theme = Mock()
        app._update_devices([manual.device()])
        card = app.manual_cards["MFC-A"]
        card.flow_var.set("12,5")
        app.custom_flows_var.set("100 110 110")
        app.cylinder_vars["volume_l"].set("37")
        app.runner = Mock(is_alive=Mock(return_value=True))
        app.current_plan_point = 7
        app.progress_var.set("Точка 7: t1")
        plan = app.active_plan
        runner = app.runner
        self.change("light")
        self.assertIs(app.runner, runner)
        self.assertIs(app.active_plan, plan)
        self.assertIs(app.manual_cards["MFC-A"], card)
        self.assertEqual(card.flow_var.get(), "12,5")
        self.assertEqual(app.custom_flows_var.get(), "100 110 110")
        self.assertEqual(app.cylinder_vars["volume_l"].get(), "37")
        self.assertEqual(app.current_plan_point, 7)
        self.assertEqual(app.progress_var.get(), "Точка 7: t1")
        runner.cancel.assert_not_called()
        app.service.submit.assert_not_called()

    def test_open_and_future_graph_use_current_palette(self):
        app = self.app
        app.store.save_theme = Mock()
        app._update_devices([manual.device()])
        app.plan_vars["stop"].set("50")
        self.assertIsNotNone(app._validate_plan())
        app._open_graph_window()
        graph = app.flow_plot
        for name in ("light", "dark"):
            self.change(name)
            self.assertIs(app.flow_plot, graph)
            self.assertEqual(graph.cget("background"), theme.PALETTES[name]["SURFACE"])
            graph.redraw()
            self.assertTrue(any(graph.itemcget(item, "fill") == theme.PALETTES[name]["ACCENT"]
                                for item in graph.find_all() if graph.type(item) == "line"))
        self.change("light")
        app._close_graph_window()
        app._open_graph_window()
        self.assertEqual(app.flow_plot.cget("background"), theme.PALETTES["light"]["SURFACE"])

    def test_existing_combobox_popup_is_recolored_and_choice_is_readonly(self):
        app = self.app
        app.store.save_theme = Mock()
        box = app.theme_choice
        app.tk.call("ttk::combobox::PopdownWindow", str(box))
        self.change("light")
        self.assertEqual(app.tk.call(f"{box}.popdown.f.l", "cget", "-background"), theme.PALETTES["light"]["FIELD"])
        self.assertEqual(str(box.cget("state")), "readonly")

    def test_write_error_does_not_revert_applied_theme(self):
        self.app.store.save_theme = Mock(side_effect=OSError("read-only config"))
        self.change("light")
        self.assertEqual(self.app.theme_name, "light")
        self.assertIn("не сохранена", self.app.status_var.get())


if __name__ == "__main__":
    unittest.main()
