"""Local application smoke checks with all physical interfaces mocked."""

from pathlib import Path
import socket
import unittest
from unittest.mock import Mock, patch

import bronkhorst_gui
import test_manual_controls


class LocalStartupTests(unittest.TestCase):
    def test_main_uses_local_configuration_and_enters_gui_loop(self):
        with patch('sys.argv', ['bronkhorst_gui.py', '--config', 'local-settings.json']), \
                patch.object(bronkhorst_gui, 'prepare_portable_config', return_value=Path('local-settings.json')), \
                patch.object(bronkhorst_gui, 'ConfigStore') as config, \
                patch.object(bronkhorst_gui, 'GasLineApp') as application, \
                patch.object(socket, 'socket', side_effect=AssertionError('Unexpected network access')):
            bronkhorst_gui.main()
        config.assert_called_once_with(Path('local-settings.json'))
        application.assert_called_once_with(config.return_value)
        application.return_value.mainloop.assert_called_once_with()


class LocalInterfaceTests(unittest.TestCase):
    tearDown = test_manual_controls.ManualControlsTests.tearDown

    def setUp(self):
        self.network_patch = patch.object(socket, 'socket', side_effect=AssertionError('Unexpected network access'))
        self.network_patch.start()
        self.addCleanup(self.network_patch.stop)
        test_manual_controls.ManualControlsTests.setUp(self)

    def test_all_help_chapters_and_themes_work_without_network(self):
        app = self.app
        app.store.save_theme = Mock()
        for item in app.info_panel.chapter_list.get_children():
            app.info_panel.chapter_list.selection_set(item)
            app.info_panel.chapter_list.event_generate('<<TreeviewSelect>>')
            app.update_idletasks()
        self.assertEqual(len(app.info_panel.chapter_list.get_children()), 8)
        for name in ('light', 'dark'):
            app.theme_var.set(name)
            app._change_theme()
        app.service.submit.assert_not_called()


if __name__ == '__main__':
    unittest.main()
