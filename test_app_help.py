"""Operator guide checks: serial workers are mocked; no hardware is accessed."""

import unittest
import xml.etree.ElementTree as ET

from app_help import HELP_SECTIONS, VALVE_DIAGRAM_NOTE, CycleIllustration
from app_identity import ASSETS_DIR
import test_manual_controls


class InfoTabTests(unittest.TestCase):
    setUp = test_manual_controls.ManualControlsTests.setUp
    tearDown = test_manual_controls.ManualControlsTests.tearDown

    def test_guide_is_appended_without_moving_work_tabs(self):
        titles = [self.app.notebook.tab(tab, "text") for tab in self.app.notebook.tabs()]
        self.assertEqual(titles, ["Подключение", "Параметры газа", "Эксперимент", "Консоль", "Инфо"])
        self.assertEqual(len(self.app.form_panels), 3)
        self.app.notebook.select(4)
        self.app.update_idletasks()
        self.app.service.submit.assert_not_called()

    def test_read_only_guide_uses_revised_word_text(self):
        document = self.app.info_panel.document
        chapters = []
        for number, (title, paragraphs) in enumerate(HELP_SECTIONS):
            self.select_chapter(number)
            text = document.get("1.0", "end-1c")
            self.assertTrue(text.startswith(title + "\n"))
            for heading, body in paragraphs:
                self.assertIn(heading, text)
                self.assertIn(body, text)
            chapters.append(text)
        text = "\n".join(chapters)
        self.assertEqual(str(document.cget("state")), "disabled")
        self.assertEqual(str(document.cget("wrap")), "word")
        for detail in ("D8", "5 мс", "D2", "1 кОм", "10 кОм", "D4 → IN1", "D5 → IN2",
                       "BSMS C6", "BSMS D2", "FlowTune", "38400", "115200",
                       "100 110 110 110 120", "10 10 10 20 20 20",
                       "TRIGGERED", "NMR_DONE", "после t2 и t4"):
            self.assertIn(detail, text)
        for removed in ("Разрешить подачу газа", "не разрешена подача газа", "GetOverlappedResult",
                        "Автоматическое восстановление Arduino", "Не запускается программа / нет propar",
                        "Подтверждённая схема питания релейного модуля", "после t2 и t3"):
            self.assertNotIn(removed, text)
        before = document.get("1.0", "end-1c")
        document.insert("1.0", "must not be editable")
        self.assertEqual(document.get("1.0", "end-1c"), before)

    def select_chapter(self, number):
        panel = self.app.info_panel
        panel.chapter_list.selection_set(f"chapter_{number}")
        panel.chapter_list.event_generate("<<TreeviewSelect>>")
        self.app.update_idletasks()

    def test_only_selected_chapter_is_in_document(self):
        panel = self.app.info_panel
        self.assertEqual(len(panel.chapter_list.get_children()), len(HELP_SECTIONS))
        for number, (title, paragraphs) in enumerate(HELP_SECTIONS):
            with self.subTest(section=title):
                self.select_chapter(number)
                expected = [title]
                for heading, body in paragraphs:
                    expected.extend([heading, *body.splitlines()])
                    if heading == "Выдержки и спектры":
                        expected.append(VALVE_DIAGRAM_NOTE)
                actual = [line for line in panel.document.get("1.0", "end-1c").splitlines() if line]
                self.assertEqual(actual, expected)
                self.assertEqual(panel.document.yview()[0], 0)
        self.app.service.submit.assert_not_called()

    def test_small_window_keeps_document_and_navigation_in_bounds(self):
        self.app.geometry("780x540")
        self.app.deiconify()
        self.app.notebook.select(4)
        self.app.update()
        panel = self.app.info_panel
        right = self.app.winfo_rootx() + self.app.winfo_width()
        bottom = self.app.winfo_rooty() + self.app.winfo_height()
        for widget in (panel.chapter_list, panel.document):
            self.assertTrue(widget.winfo_viewable())
            self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), right)
            self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(), bottom)
        self.assertLess(panel.chapter_list.winfo_rootx(), panel.document.winfo_rootx())
        self.select_chapter(len(HELP_SECTIONS) - 1)
        self.app.update_idletasks()
        self.assertLess(panel.document.yview()[1], 1)
        panel.document.yview_moveto(1)
        self.assertGreater(panel.document.yview()[0], 0)
        self.select_chapter(0)
        self.assertEqual(panel.document.yview()[0], 0)

    def test_valve_chapter_has_one_compact_normal_diagram_without_values(self):
        panel = self.app.info_panel
        self.select_chapter(3)
        self.assertEqual(len(panel.diagrams), 1)
        self.assertEqual(len(panel.document.window_names()), 1)
        diagram = panel.diagrams[0]
        self.assertIsInstance(diagram, CycleIllustration)
        self.assertEqual(diagram.winfo_class(), "TLabel")
        self.assertFalse(hasattr(diagram, "xview"))
        self.assertTrue(str(diagram.cget("image")))
        original_image = str(diagram.image)
        self.app.cycle_vars["t1"].set("12.5")
        self.app.relay_initial_on_var.set(True)
        self.app._update_operation_mode_controls()
        svg = ET.parse(ASSETS_DIR / "valve_cycle.svg")
        texts = [element.text for element in svg.iter("{http://www.w3.org/2000/svg}text")]
        for key in ("t1", "t2", "t3", "t4"):
            self.assertIn(key, texts)
        self.assertFalse(any("=" in text for text in texts))
        self.assertNotIn("ON к след. точке", texts)
        self.assertEqual(str(diagram.image), original_image)
        self.assertLess(diagram.image.height(), int(self.app.cycle_diagram.cget("height")))
        editor_texts = [self.app.cycle_diagram.itemcget(item, "text") for item in self.app.cycle_diagram.find_all()
                        if self.app.cycle_diagram.type(item) == "text"]
        self.assertIn("t1 = 12.5 с", editor_texts)
        self.app.relay_initial_on_var.set(False)
        self.assertFalse(self.app.relay_initial_on_var.get())
        self.app.service.submit.assert_not_called()

    def test_leaving_chapter_destroys_images_without_adding_variable_traces(self):
        panel = self.app.info_panel
        baseline = [len(variable.trace_info()) for variable in self.app.cycle_vars.values()]
        for _ in range(3):
            self.select_chapter(3)
            old_diagrams = list(panel.diagrams)
            self.assertEqual([len(variable.trace_info()) for variable in self.app.cycle_vars.values()],
                             baseline)
            self.select_chapter(0)
            self.assertFalse(panel.diagrams)
            self.assertTrue(all(not diagram.winfo_exists() for diagram in old_diagrams))
            self.assertEqual([len(variable.trace_info()) for variable in self.app.cycle_vars.values()], baseline)

    def test_picture_fits_reader_without_horizontal_navigation(self):
        self.app.geometry("780x540")
        self.app.deiconify()
        self.app.notebook.select(4)
        self.select_chapter(3)
        self.app.update()
        panel = self.app.info_panel
        for size in ("780x540", "1180x820", "980x650"):
            self.app.geometry(size)
            self.app.update()
            for frame, diagram in zip(panel.diagram_frames, panel.diagrams):
                panel.document.see(str(frame))
                self.app.update()
                self.assertLessEqual(frame.winfo_width(), panel.document.winfo_width())
                self.assertLessEqual(diagram.image.width(), frame.winfo_width())
                self.assertLessEqual(diagram.winfo_y() + diagram.winfo_height(), frame.winfo_height())
                self.assertFalse(any(child.winfo_class() in ("Canvas", "TScrollbar")
                                     for child in frame.winfo_children()))


if __name__ == "__main__":
    unittest.main()
