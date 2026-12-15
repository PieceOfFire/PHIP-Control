"""Icon resources, Windows identity and offline Tk loading; no serial access."""

from pathlib import Path
import struct
import sys
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

import app_identity as identity
import test_manual_controls as manual


class IconResourceTests(unittest.TestCase):
    def test_ico_contains_all_windows_sizes_and_tk_compatible_argb_dib_frames(self):
        data = identity.ICON_ICO.read_bytes()
        reserved, kind, count = struct.unpack_from("<HHH", data)
        self.assertEqual((reserved, kind, count), (0, 1, 9))
        sizes = []
        next_offset = 6 + 16 * count
        for i in range(count):
            width, height, colors, unused, planes, bits, length, offset = struct.unpack_from("<BBBBHHII", data, 6 + 16 * i)
            width, height = width or 256, height or 256
            self.assertEqual((height, colors, unused, planes, bits), (width, 0, 0, 1, 32))
            self.assertEqual(offset, next_offset)
            frame = data[offset:offset + length]
            self.assertEqual(struct.unpack_from("<IiiHHI", frame), (40, width, height * 2, 1, 32, 0))
            mask_stride = ((width + 31) // 32) * 4
            self.assertEqual(length, 40 + width * height * 4 + mask_stride * height)
            if width == 16:
                # Pixel-hinted stems have three solid colors, no soft shades.
                colors = {tuple(frame[40 + ((height - 1 - y) * width + x) * 4:
                                      44 + ((height - 1 - y) * width + x) * 4])
                          for y in range(3, 14) for x in range(3, 13)}
                self.assertEqual(colors, {(70, 23, 3, 255), (252, 250, 249, 255), (167, 175, 64, 255)})
            sizes.append(width)
            next_offset = offset + length
        self.assertEqual(sizes, [16, 20, 24, 32, 40, 48, 64, 128, 256])
        self.assertEqual(next_offset, len(data))

    def test_png_and_original_are_bundled_relative_to_module_not_working_directory(self):
        self.assertEqual(identity.ASSETS_DIR.parent, Path(identity.__file__).resolve().parent)
        png = identity.ICON_PNG.read_bytes()
        self.assertEqual(struct.unpack_from(">II", png, 16), (256, 256))
        self.assertTrue((identity.ASSETS_DIR / "phip_control_source.png").is_file())
        self.assertTrue((identity.ASSETS_DIR / "phip_control.svg").is_file())

    def test_windows_taskbar_id_has_explicit_wide_string_signature(self):
        shell = Mock()
        shell.SetCurrentProcessExplicitAppUserModelID.return_value = 0
        with patch.object(identity.sys, "platform", "win32"), \
             patch.object(identity.ctypes, "windll", Mock(shell32=shell), create=True):
            self.assertTrue(identity.configure_taskbar_identity())
        shell.SetCurrentProcessExplicitAppUserModelID.assert_called_once_with("PHIP.Control")
        self.assertEqual(shell.SetCurrentProcessExplicitAppUserModelID.argtypes, (identity.ctypes.c_wchar_p,))

    def test_non_windows_identity_and_missing_assets_do_not_block_startup(self):
        with patch.object(identity.sys, "platform", "linux"):
            self.assertFalse(identity.configure_taskbar_identity())
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(identity, "ICON_ICO", Path(directory) / "missing.ico"), \
             patch.object(identity, "ICON_PNG", Path(directory) / "missing.png"):
            self.assertFalse(identity.apply_window_icon(Mock()))

    def test_invalid_ico_uses_png_fallback_and_keeps_photo_alive(self):
        window, photo = Mock(), Mock()
        window.iconbitmap.side_effect = tk.TclError("ICO unsupported")
        with patch.object(identity.sys, "platform", "win32"), \
             patch.object(identity.tk, "PhotoImage", return_value=photo):
            self.assertTrue(identity.apply_window_icon(window))
        window.iconphoto.assert_called_once_with(True, photo)
        self.assertEqual(window._application_icon_images, (photo,))


class AppIconGuiTests(unittest.TestCase):
    setUp = manual.ManualControlsTests.setUp
    tearDown = manual.ManualControlsTests.tearDown

    def test_real_tk_loads_selected_icon(self):
        self.assertEqual(self.app.title(), "PHIP Control")
        self.assertTrue(self.app._application_icon_loaded)
        if sys.platform == "win32":
            # Tk's Windows iconbitmap getter does not return an ICO filename.
            # Check the real ICO loader succeeds without using PNG fallback.
            with patch.object(self.app, "iconphoto", wraps=self.app.iconphoto) as fallback:
                self.assertTrue(identity.apply_window_icon(self.app))
                fallback.assert_not_called()
            self.assertTrue(self.native_icon(self.app))

    def native_icon(self, window, kind=1):
        user32 = identity.ctypes.windll.user32
        user32.GetParent.argtypes = (identity.ctypes.c_void_p,)
        user32.GetParent.restype = identity.ctypes.c_void_p
        user32.SendMessageW.argtypes = (identity.ctypes.c_void_p, identity.ctypes.c_uint,
                                       identity.ctypes.c_size_t, identity.ctypes.c_ssize_t)
        user32.SendMessageW.restype = identity.ctypes.c_void_p
        window.update_idletasks()
        client = window.winfo_id()
        frame = user32.GetParent(client) or client
        icon = user32.SendMessageW(frame, 0x007F, kind, 0)  # WM_GETICON.
        if icon:
            return icon
        # An inherited/default icon can be stored on the native window class.
        # https://learn.microsoft.com/en-us/windows/win32/winmsg/wm-geticon
        getter = user32.GetClassLongPtrW if identity.ctypes.sizeof(identity.ctypes.c_void_p) == 8 else user32.GetClassLongW
        getter.argtypes = (identity.ctypes.c_void_p, identity.ctypes.c_int)
        getter.restype = identity.ctypes.c_void_p
        return getter(frame, -14 if kind == 1 else -34)  # GCLP_HICON / HICONSM.

    @unittest.skipUnless(sys.platform == "win32", "Windows native icon sizes")
    def test_native_small_and_large_icons_are_not_the_same_scaled_32px_frame(self):
        c = identity.ctypes
        class IconInfo(c.Structure):
            _fields_ = [("icon", c.c_int), ("x", c.c_uint), ("y", c.c_uint),
                        ("mask", c.c_void_p), ("color", c.c_void_p)]
        class Bitmap(c.Structure):
            _fields_ = [("kind", c.c_long), ("width", c.c_long), ("height", c.c_long),
                        ("stride", c.c_long), ("planes", c.c_ushort), ("bits", c.c_ushort), ("data", c.c_void_p)]
        user32, gdi32 = c.windll.user32, c.windll.gdi32
        user32.GetIconInfo.argtypes = (c.c_void_p, c.POINTER(IconInfo))
        gdi32.GetObjectW.argtypes = (c.c_void_p, c.c_int, c.c_void_p)
        gdi32.DeleteObject.argtypes = (c.c_void_p,)
        for kind, size in ((0, 16), (1, 32)):
            info, bitmap = IconInfo(), Bitmap()
            self.assertTrue(user32.GetIconInfo(self.native_icon(self.app, kind), c.byref(info)))
            try:
                self.assertTrue(gdi32.GetObjectW(info.color, c.sizeof(bitmap), c.byref(bitmap)))
                self.assertEqual((bitmap.width, bitmap.height), (size, size))
            finally:
                for handle in (info.color, info.mask):
                    if handle:
                        gdi32.DeleteObject(handle)

    @unittest.skipUnless(sys.platform == "win32", "Windows window icons")
    def test_child_window_inherits_default_icon(self):
        with patch.object(self.app, "iconbitmap", wraps=self.app.iconbitmap) as bitmap:
            self.assertTrue(identity.apply_window_icon(self.app))
            bitmap.assert_any_call(default=str(identity.ICON_ICO))
        popup = tk.Toplevel(self.app)
        try:
            # Windows applies the inherited icon when a new toplevel is mapped.
            popup.deiconify()
            popup.update()
            self.assertTrue(self.native_icon(popup))
        finally:
            popup.destroy()


if __name__ == "__main__":
    unittest.main()
