"""Windowed executable entry point with visible startup errors."""

from pathlib import Path
import sys
import tempfile
import traceback


def main():
    try:
        from bronkhorst_gui import main as start
        start()
    except Exception:
        details = traceback.format_exc()
        directory = Path(sys.executable).resolve().parent
        log_path = directory / "startup-error.log"
        try:
            log_path.write_text(details, encoding="utf-8")
        except OSError:
            log_path = Path(tempfile.gettempdir()) / "PHIP-Control-startup-error.log"
            log_path.write_text(details, encoding="utf-8")
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("PHIP Control — ошибка запуска",
                             f"Программа не запустилась.\nПодробности: {log_path}\n\n{details.splitlines()[-1]}", parent=root)
        root.destroy()
        raise SystemExit(1)


if __name__ == "__main__":
    main()
