"""Live light/dark palettes. No widgets are rebuilt when switching themes."""

import tkinter as tk
from tkinter import ttk

PALETTES = {
    "dark": dict(BG="#0b1428", SURFACE="#142239", FIELD="#0d192e", RAISED="#21334c",
                 BORDER="#40546e", INK="#f2f6fc", MUTED="#b5c6da", ACCENT="#52c9c2",
                 SELECTED="#254b60", WARNING="#ffd082", ERROR="#ffaca5",
                 DISABLED="#7f91a8", HOVER="#83e3db", STOP_BG="#3a2939", STOP_BORDER="#9d6671",
                 LOG_BG="#192530", LOG_FG="#dde6ed", LOG_ERROR="#ffb4ab", TTL="#8de0d0", GREEN="#91dfac"),
    "light": dict(BG="#f1f4f8", SURFACE="#ffffff", FIELD="#fbfcfe", RAISED="#e8eef4",
                  BORDER="#a7b6c6", INK="#172b40", MUTED="#52677e", ACCENT="#11766f",
                  SELECTED="#cee7e4", WARNING="#8c4d00", ERROR="#ae3434",
                  DISABLED="#6c7b8c", HOVER="#0b625d", STOP_BG="#ffe8e6", STOP_BORDER="#bc7b7b",
                  LOG_BG="#f8fafc", LOG_FG="#24374b", LOG_ERROR="#ab2929", TTL="#146f67", GREEN="#316b45"),
}
LABELS = {"dark": "Тёмная", "light": "Светлая"}


def normalize(name):
    return name if isinstance(name, str) and name in PALETTES else "dark"


def select(name):
    name = normalize(name)
    globals().update(PALETTES[name])
    return name


def recolor_widgets(root, old_name, new_name):
    """Recolor classic Tk widgets, explicit ttk colors, tags and open popdowns.

    ttk styles are updated separately. Preserve text, selection, scrolling,
    values, timers and all experiment/device state.
    """
    old, new = PALETTES[normalize(old_name)], PALETTES[normalize(new_name)]
    replacements = {value: new[key] for key, value in old.items()}
    options = ("background", "foreground", "insertbackground", "selectbackground",
               "selectforeground", "highlightbackground", "highlightcolor", "disabledforeground")

    def visit(widget):
        if isinstance(widget, tk.Toplevel):
            widget.configure(background=new["BG"])
        for option in options:
            try:
                current = str(widget.cget(option)).lower()
                if current in replacements:
                    widget.configure(**{option: replacements[current]})
            except tk.TclError:
                pass
        if isinstance(widget, tk.Text):
            for tag in widget.tag_names():
                for option in ("foreground", "background"):
                    current = str(widget.tag_cget(tag, option)).lower()
                    if current in replacements:
                        widget.tag_configure(tag, **{option: replacements[current]})
        if isinstance(widget, tk.Canvas):
            for item in widget.find_all():
                for option in ("fill", "outline"):
                    try:
                        current = widget.itemcget(item, option).lower()
                        if current in replacements:
                            widget.itemconfigure(item, **{option: replacements[current]})
                    except tk.TclError:
                        pass
        if isinstance(widget, ttk.Combobox):
            popup_list = f"{widget}.popdown.f.l"
            if root.tk.call("winfo", "exists", popup_list):
                root.tk.call(popup_list, "configure", "-background", new["FIELD"], "-foreground", new["INK"],
                             "-selectbackground", new["SELECTED"], "-selectforeground", new["INK"])
        for child in widget.winfo_children():
            visit(child)

    visit(root)


select("dark")
