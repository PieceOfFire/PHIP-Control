"""Writable portable settings are separate from read-only bundled resources."""

from pathlib import Path
import json
import sys


RESOURCE_DIR = Path(__file__).resolve().parent


def application_directory():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return RESOURCE_DIR


def default_config_path():
    return application_directory() / "config.json"


def default_config_text():
    settings = json.loads((RESOURCE_DIR / "config.example.json").read_text(encoding="utf-8"))
    # The example serial is documentation, not a real device calibration.
    settings.get("fluid_profiles", {}).pop("DEVICE_SERIAL", None)
    return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def prepare_portable_config(path):
    """Create only a missing default EXE configuration; never replace user data."""
    path = Path(path)
    if getattr(sys, "frozen", False) and path == default_config_path() and not path.exists():
        try:
            with path.open("x", encoding="utf-8") as stream:
                stream.write(default_config_text())
        except FileExistsError:
            pass  # Another instance may have created the settings first.
    return path
