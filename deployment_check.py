"""Offline distribution smoke check. No discovery, COM opening or device writes."""

from pathlib import Path
import json
import platform
import struct
import sys
import tempfile
import socket
import traceback
from unittest.mock import Mock, patch


def run_checks(report_path):
    report = {"ok": False, "python": sys.version, "platform": platform.platform(),
              "bits": struct.calcsize("P") * 8, "frozen": bool(getattr(sys, "frozen", False)),
              "serial_ports_opened": 0, "checks": []}
    app = None
    try:
        from app_runtime import default_config_path, default_config_text
        from app_identity import ASSETS_DIR
        from bronkhorst_gui import ArduinoNMRService, ConfigStore, GasLineApp, SerialService
        import propar
        report["default_config"] = str(default_config_path())
        assert struct.calcsize("P") == 8, "Expected a 64-bit runtime"
        for name in ("phip_control.ico", "phip_control.png", "valve_cycle.png"):
            assert (ASSETS_DIR / name).is_file(), f"Missing asset: {name}"
        report["checks"].append("bundled assets")
        assert propar.database().get_parameter(205), "Missing ProPar measurement parameter"
        report["checks"].append("ProPar database")
        with tempfile.TemporaryDirectory(prefix="phip-check-") as temporary:
            config = Path(temporary) / "config.json"
            config.write_text(default_config_text(), encoding="utf-8")
            store = ConfigStore(config)
            store.save_experiment({**store.experiment, "point_repeats": 2})
            assert ConfigStore(config).experiment["point_repeats"] == 2
            report["checks"].append("settings read/write")
            with patch.object(socket, "socket", side_effect=AssertionError("Network access forbidden in self-test")), \
                    patch("serial.Serial", side_effect=AssertionError("COM access forbidden in self-test")), \
                    patch("serial.tools.list_ports.comports", side_effect=AssertionError("Port discovery forbidden in self-test")), \
                    patch.object(SerialService, "start"), patch.object(ArduinoNMRService, "start"), \
                    patch.object(GasLineApp, "_refresh_available_ports"):
                app = GasLineApp(store)
                app.withdraw()
                app.service.submit = Mock(side_effect=AssertionError("MFC command forbidden in self-test"))
                app.arduino.submit = Mock(side_effect=AssertionError("Arduino command forbidden in self-test"))
                app.update_idletasks()
                assert len(app.notebook.tabs()) == 5
                assert app._application_icon_loaded
                for theme in ("light", "dark"):
                    app.theme_var.set(theme)
                    app._change_theme()
                    app.update_idletasks()
                    assert app.theme_name == theme
                    assert ConfigStore(config).theme == theme
                report["checks"].append("live light/dark themes and saved selection")
                for mode in ("manual", "automatic-arduino", "automatic-arduino-valves"):
                    app.operation_mode.set(mode)
                    app._operation_mode_changed()
                    app.update_idletasks()
                for tab in app.notebook.tabs():
                    app.notebook.select(tab)
                    app.update_idletasks()
                for chapter in app.info_panel.chapter_list.get_children():
                    app.info_panel.chapter_list.selection_set(chapter)
                    app.info_panel.chapter_list.event_generate("<<TreeviewSelect>>")
                    app.update_idletasks()
                assert app.tk.call("image", "names")
                report["tk"] = str(app.tk.call("info", "patchlevel"))
                report["checks"].extend(["five GUI tabs", "three operation modes", "help chapters and diagram", "window icon", "network access disabled during checks"])
        report["ok"] = True
    except Exception:
        report["error"] = traceback.format_exc()
    finally:
        if app is not None:
            for timer in app.tk.call("after", "info"):
                app.after_cancel(timer)
            app.destroy()
        Path(report_path).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report["ok"]
