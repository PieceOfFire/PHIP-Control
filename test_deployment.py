"""Portable-path and packaging checks; never run installers or open a COM port."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import app_runtime
from tools.build_windows import copy_driver


class PortableSettingsTests(unittest.TestCase):
    def test_source_config_is_beside_code_not_current_directory(self):
        with patch.object(app_runtime.sys, "frozen", False, create=True):
            self.assertEqual(app_runtime.default_config_path(), app_runtime.RESOURCE_DIR / "config.json")

    def test_frozen_config_is_beside_executable_not_internal_resources(self):
        with tempfile.TemporaryDirectory() as temporary:
            exe = Path(temporary) / "PHIPControl.exe"
            with patch.object(app_runtime.sys, "frozen", True, create=True), \
                    patch.object(app_runtime.sys, "executable", str(exe)):
                self.assertEqual(app_runtime.default_config_path(), exe.resolve().with_name("config.json"))
                path = app_runtime.prepare_portable_config(app_runtime.default_config_path())
                settings = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(settings["arduino"]["port"], "")
                self.assertEqual(settings["roles"], {})
                self.assertNotIn("DEVICE_SERIAL", settings["fluid_profiles"])
                self.assertFalse(settings.get("experiment", {}).get("recover_after_off", False))
                path.write_text('{"my_settings": true}', encoding="utf-8")
                app_runtime.prepare_portable_config(path)
                self.assertEqual(path.read_text(encoding="utf-8"), '{"my_settings": true}')

    def test_explicit_missing_config_is_not_silently_created(self):
        with tempfile.TemporaryDirectory() as temporary:
            explicit = Path(temporary) / "custom-settings.json"
            with patch.object(app_runtime.sys, "frozen", True, create=True):
                app_runtime.prepare_portable_config(explicit)
            self.assertFalse(explicit.exists())

    def test_source_missing_config_is_not_silently_created(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.json"
            with patch.object(app_runtime.sys, "frozen", False, create=True):
                app_runtime.prepare_portable_config(path)
            self.assertFalse(path.exists())

    def test_self_test_does_not_load_real_config_or_start_main_gui(self):
        import bronkhorst_gui
        with patch("sys.argv", ["bronkhorst_gui.py", "--self-test", "report.json"]), \
                patch("deployment_check.run_checks", return_value=True) as check, \
                patch.object(bronkhorst_gui, "ConfigStore") as config, \
                patch.object(bronkhorst_gui, "GasLineApp") as app:
            with self.assertRaises(SystemExit) as stopped:
                bronkhorst_gui.main()
        self.assertEqual(stopped.exception.code, 0)
        check.assert_called_once_with(Path("report.json"))
        config.assert_not_called()
        app.assert_not_called()


class DriverCopyTests(unittest.TestCase):
    def test_only_known_installer_is_copied_not_executed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "driver.zip"
            with zipfile.ZipFile(archive, "w") as source:
                source.writestr("../CH340SER.EXE", b"not executable - a test fixture")
                source.writestr("../../unwanted.txt", "must not extract")
            with patch("subprocess.run") as run:
                manifest = copy_driver(archive, root / "driver")
            self.assertEqual((root / "driver" / "CH340SER.EXE").read_bytes(), b"not executable - a test fixture")
            self.assertFalse((root / "unwanted.txt").exists())
            self.assertEqual(len(manifest["installer_sha256"]), 64)
            self.assertTrue((root / "driver" / "README.txt").is_file())
            run.assert_not_called()

    def test_ambiguous_archive_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "driver.zip"
            with zipfile.ZipFile(archive, "w") as source:
                source.writestr("CH340SER.EXE", b"one")
                source.writestr("CH341SER.EXE", b"two")
            with self.assertRaises(ValueError):
                copy_driver(archive, root / "driver")


if __name__ == "__main__":
    unittest.main()
