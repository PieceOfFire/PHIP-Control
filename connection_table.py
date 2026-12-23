"""Persistent role dropdowns placed directly in visible device table cells."""

import tkinter as tk
from tkinter import ttk


class RoleCells:
    def __init__(self, tree, labels, on_select):
        self.tree, self.labels, self.on_select = tree, labels, on_select
        self.owner = tree.winfo_toplevel()
        self.cells = {}
        self.pending = None
        self.enabled = True
        for sequence in ('<Configure>', '<ButtonRelease-1>', '<KeyRelease>'):
            tree.bind(sequence, self.schedule, add='+')
        for option in ('xscrollcommand', 'yscrollcommand'):
            previous = tree.cget(option)
            def scrolled(*args, previous=previous):
                if previous:
                    tree.tk.call(*tree.tk.splitlist(previous), *args)
                self.schedule()
            tree.configure(**{option: scrolled})
        tree.bind('<Destroy>', self._destroy, add='+')

    def sync(self, roles, overrides):
        for serial in set(self.cells) - set(roles):
            self.cells.pop(serial)[0].destroy()
        for serial, role in roles.items():
            if serial not in self.cells:
                variable = tk.StringVar(self.tree)
                box = ttk.Combobox(self.tree, textvariable=variable, state='readonly', width=18)
                box.bind('<<ComboboxSelected>>', lambda _event, serial=serial: self._selected(serial))
                self.cells[serial] = (box, variable)
            box, variable = self.cells[serial]
            automatic = 'Авто: ' + self.labels.get(role, role)
            choices = (automatic if serial not in overrides else 'Авто', *self.labels.values())
            if tuple(box.cget('values')) != choices:
                box.configure(values=choices)
            text = self.labels.get(role, role) if serial in overrides else automatic
            if variable.get() != text:
                variable.set(text)
            box.configure(state='readonly' if self.enabled else 'disabled')
        self.schedule()

    def set_enabled(self, enabled):
        self.enabled = enabled
        for box, _variable in self.cells.values():
            box.configure(state='readonly' if enabled else 'disabled')

    def _selected(self, serial):
        self.tree.selection_set(serial)
        value = self.cells[serial][1].get()
        role = None if value.startswith('Авто') else next(key for key, label in self.labels.items() if label == value)
        self.on_select(serial, role)

    def schedule(self, _event=None):
        if self.pending is None:
            self.pending = self.owner.after_idle(self.layout)

    def layout(self):
        self.pending = None
        for serial, (box, _variable) in self.cells.items():
            bounds = self.tree.bbox(serial, 'role') if self.tree.exists(serial) else ()
            if bounds and bounds[0] >= 0:
                x, y, width, height = bounds
                box.place(x=x + 1, y=y + 1, width=max(1, width - 2), height=max(1, height - 2))
            else:
                box.place_forget()

    def _destroy(self, event):
        if event.widget is self.tree and self.pending is not None:
            self.owner.after_cancel(self.pending)
            self.pending = None
