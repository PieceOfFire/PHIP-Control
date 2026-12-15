"""Read-only widgets for the experiment workbench."""

import tkinter as tk
from tkinter import ttk
import theme as colors


class CycleProgressBar(tk.Canvas):
    def __init__(self, master, model):
        super().__init__(master, height=20, width=1, highlightthickness=0, background=colors.SURFACE)
        self.model = model
        self.boundary_fractions = []
        self._snapshot = None
        self.bind("<Configure>", lambda _event: self.refresh(force=True))

    def refresh(self, force=False):
        state = (self.model.segments, self.model.fraction, self.model.phase, self.model.state, self.winfo_width())
        if not force and state == self._snapshot:
            return
        self._snapshot = state
        self.delete("all")
        width = max(1, self.winfo_width() - 2)
        total = self.model.total
        self.boundary_fractions = []
        self.create_rectangle(1, 2, width + 1, 17, fill=colors.FIELD, outline="")
        if not total:
            return
        offset = 0.0
        for i, (name, seconds) in enumerate(self.model.segments):
            start, end = offset / total, (offset + seconds) / total
            self.create_rectangle(1 + start * width, 2, 1 + end * width, 17,
                                  fill=colors.RAISED if i % 2 else colors.FIELD, outline="")
            offset += seconds
            if 0 < end < 1 and end not in self.boundary_fractions:
                self.boundary_fractions.append(end)
        color = colors.WARNING if self.model.state in ("recovery", "interrupted", "error") else colors.ACCENT
        self.create_rectangle(1, 2, 1 + width * self.model.fraction, 17, fill=color, outline="", tags="fill")
        for fraction in self.boundary_fractions:
            x = 1 + width * fraction
            self.create_line(x, 1, x, 19, fill=colors.BORDER, width=1, tags="boundary")


class PlanOverview(ttk.Frame):
    """Replace compressed t1=… strings with named, independently readable fields."""
    def __init__(self, master):
        super().__init__(master)
        self.columnconfigure(0, weight=1)
        self.source = ttk.Label(self)
        self.source.pack(anchor="w")
        self.flow = ttk.Label(self, font=("Segoe UI", 12, "bold"))
        self.flow.pack(anchor="w", fill="x", pady=(6, 4))
        self.details = ttk.Label(self)
        self.details.pack(anchor="w", fill="x", pady=(0, 4))
        self.counts = ttk.Label(self)
        self.counts.pack(anchor="w", fill="x", pady=(0, 10))
        self.delays = ttk.Frame(self)
        self.delays.pack(fill="x")
        self.delay_cells, self.delay_values, self.delay_labels = {}, {}, {}
        labels = {"t1": "Стабилизация потока", "t2": "После первого спектра",
                  "t3": "До второго спектра", "t4": "После второго спектра"}
        for i, (key, label) in enumerate(labels.items()):
            cell = ttk.Frame(self.delays, padding=(0, 2, 12, 8))
            cell.grid(row=i // 2, column=i % 2, sticky="ew")
            self.delays.columnconfigure(i % 2, weight=1, uniform="delays")
            caption = ttk.Label(cell, text=f"{key} · {label}", wraplength=180)
            caption.pack(anchor="w", fill="x")
            value = ttk.Label(cell, font=("Segoe UI", 11, "bold"))
            value.pack(anchor="w", pady=(3, 0))
            self.delay_cells[key], self.delay_values[key] = cell, value
            self.delay_labels[key] = caption
        self.relay = ttk.Label(self)
        self.relay.pack(anchor="w", fill="x", pady=(2, 4))
        self.bind("<Configure>", self._wrap)

    def _wrap(self, event):
        for label in (self.flow, self.details, self.counts, self.relay):
            label.configure(wraplength=max(180, event.width - 8))
        for label in self.delay_labels.values():
            label.configure(wraplength=max(100, event.width // 2 - 16))

    def update_plan(self, *, source, flow, details, counts, delays, relay):
        for key, value in (("source", source), ("flow", flow), ("details", details), ("counts", counts), ("relay", relay)):
            widget = getattr(self, key)
            if str(widget.cget("text")) != value:
                widget.configure(text=value)
        for key, cell in self.delay_cells.items():
            if key in delays:
                cell.grid()
                self.delay_values[key].configure(text=delays[key])
            else:
                cell.grid_remove()
