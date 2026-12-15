"""Application name and bundled window/taskbar icons (no device access)."""

import ctypes
import logging
from pathlib import Path
import sys
import tkinter as tk


APP_NAME = "PHIP Control"
APP_ID = "PHIP.Control"
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ICON_ICO = ASSETS_DIR / "phip_control.ico"
ICON_PNG = ASSETS_DIR / "phip_control.png"


def configure_taskbar_identity():
    """Use an application-specific Windows group instead of python.exe's group.

    Call before creating Tk windows. The same identity is used in a future exe.
    """
    if sys.platform != "win32":
        return False
    try:
        set_identity = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        set_identity.argtypes = (ctypes.c_wchar_p,)
        set_identity.restype = ctypes.c_long
        return set_identity(APP_ID) == 0
    except (AttributeError, OSError):
        logging.getLogger(__name__).debug("Cannot set Windows application identity", exc_info=True)
        return False


def apply_window_icon(window):
    """Set the main icon and the default for future Tk child windows.

    ICO contains native Windows sizes; PNG is the cross-platform fallback.
    Missing/unsupported icons must never prevent the control app from starting.
    """
    if sys.platform == "win32" and ICON_ICO.is_file():
        try:
            window.iconbitmap(str(ICON_ICO))
            window.iconbitmap(default=str(ICON_ICO))
            return True
        except (tk.TclError, OSError):
            logging.getLogger(__name__).debug("Cannot load ICO; trying PNG", exc_info=True)
    if ICON_PNG.is_file():
        try:
            image = tk.PhotoImage(master=window, file=str(ICON_PNG))
            window.iconphoto(True, image)
            window._application_icon_images = (image,)  # Keep Tk images alive.
            return True
        except (tk.TclError, OSError):
            logging.getLogger(__name__).debug("Cannot load application icon", exc_info=True)
    return False
