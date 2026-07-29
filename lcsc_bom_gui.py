# -*- coding: utf-8 -*-
"""
lcsc_bom_gui.py -- desktop UI for the LCSC BOM pricer.

Run it (double-click run_gui.bat, or `python lcsc_bom_gui.py`) and a window
opens where you:
  * choose a BOM file (.xlsx / .xls / .csv),
  * type the number of boards,
  * (optionally) tweak the approved alternate brands / toggle the alternate
    search,
  * press "Run".
Progress streams live into the log; when it finishes you can open the Excel
report or its folder.

The heavy work runs on a background thread so the window stays responsive, and
the engine's stdout/stderr is piped into the log via a thread-safe queue.
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import traceback

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

# engine
from lcsc_bom_pricer import load_bom, DEFAULT_BRANDS
from multi_pricer import price_bom_multi, write_excel, load_config

HERE = os.path.dirname(os.path.abspath(__file__))

SOURCES = [("lcsc", "LCSC"), ("digikey", "DigiKey*"), ("mouser", "Mouser*"),
           ("sharvi", "Sharvi"), ("sunrom", "Sunrom"),
           ("robu", "Robu"), ("evelta", "Evelta")]


class _QueueWriter:
    """A minimal file-like object that funnels writes into a queue."""
    def __init__(self, q: "queue.Queue[str]"):
        self.q = q

    def write(self, s):
        if s:
            self.q.put(s)
        return len(s)

    def flush(self):
        pass


class App(ttk.Frame):
    def __init__(self, master):
        super().__init__(master, padding=12)
        self.grid(sticky="nsew")
        master.columnconfigure(0, weight=1)
        master.rowconfigure(0, weight=1)
        self.columnconfigure(1, weight=1)

        self.msg_q: "queue.Queue[str]" = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.output_path: str | None = None

        self._build_widgets()
        self.after(100, self._drain_log)

    # ------------------------------------------------------------------ UI --
    def _build_widgets(self):
        pad = dict(padx=6, pady=5)

        ttk.Label(self, text="LCSC BOM Pricer", font=("Segoe UI", 15, "bold")
                  ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))

        # BOM file
        ttk.Label(self, text="BOM file:").grid(row=1, column=0, sticky="e", **pad)
        self.bom_var = tk.StringVar()
        ttk.Entry(self, textvariable=self.bom_var).grid(row=1, column=1, sticky="ew", **pad)
        ttk.Button(self, text="Browse…", command=self._pick_bom).grid(row=1, column=2, **pad)

        # boards
        ttk.Label(self, text="Number of boards:").grid(row=2, column=0, sticky="e", **pad)
        self.boards_var = tk.StringVar(value="100")
        ttk.Spinbox(self, from_=1, to=10_000_000, textvariable=self.boards_var, width=12
                    ).grid(row=2, column=1, sticky="w", **pad)

        # output
        ttk.Label(self, text="Save report to:").grid(row=3, column=0, sticky="e", **pad)
        self.out_var = tk.StringVar()
        ttk.Entry(self, textvariable=self.out_var).grid(row=3, column=1, sticky="ew", **pad)
        ttk.Button(self, text="Browse…", command=self._pick_output).grid(row=3, column=2, **pad)

        # alternates toggle + brands
        self.alt_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(self, text="Find cheaper resistor/capacitor alternates from:",
                        variable=self.alt_var, command=self._toggle_brands
                        ).grid(row=4, column=0, columnspan=2, sticky="w", **pad)
        self.brands_var = tk.StringVar(value=",".join(DEFAULT_BRANDS))
        self.brands_entry = ttk.Entry(self, textvariable=self.brands_var)
        self.brands_entry.grid(row=4, column=2, sticky="ew", **pad)

        # price sources
        srcframe = ttk.LabelFrame(self, text="Price sources  (* DigiKey/Mouser need free API keys in config.json)")
        srcframe.grid(row=5, column=0, columnspan=3, sticky="ew", **pad)
        cfg = load_config()
        enabled = cfg.get("enable", {})
        self.src_vars = {}
        for i, (key, label) in enumerate(SOURCES):
            v = tk.BooleanVar(value=bool(enabled.get(key, True)))
            self.src_vars[key] = v
            ttk.Checkbutton(srcframe, text=label, variable=v).grid(
                row=0, column=i, padx=6, pady=4, sticky="w")

        # currency + request delay
        adv = ttk.Frame(self)
        adv.grid(row=6, column=0, columnspan=3, sticky="w", **pad)
        ttk.Label(adv, text="Show prices in:").grid(row=0, column=0, sticky="w")
        self.currency_var = tk.StringVar(value=(cfg.get("display_currency") or "INR").upper())
        ttk.Combobox(adv, textvariable=self.currency_var, values=["INR", "USD"],
                     width=6, state="readonly").grid(row=0, column=1, padx=(6, 16))
        ttk.Label(adv, text="Delay between LCSC requests (s):").grid(row=0, column=2, sticky="w")
        self.delay_var = tk.StringVar(value="2.5")
        ttk.Spinbox(adv, from_=0.5, to=30, increment=0.5, textvariable=self.delay_var,
                    width=6).grid(row=0, column=3, padx=(6, 0))

        # buttons
        btns = ttk.Frame(self)
        btns.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(6, 4))
        self.run_btn = ttk.Button(btns, text="Run", command=self._start)
        self.run_btn.pack(side="left")
        self.cancel_btn = ttk.Button(btns, text="Stop", command=self._cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=6)
        self.open_btn = ttk.Button(btns, text="Open report", command=self._open_report, state="disabled")
        self.open_btn.pack(side="left", padx=6)
        self.folder_btn = ttk.Button(btns, text="Open folder", command=self._open_folder, state="disabled")
        self.folder_btn.pack(side="left")

        # progress bar
        self.progress = ttk.Progressbar(self, mode="indeterminate")
        self.progress.grid(row=8, column=0, columnspan=3, sticky="ew", **pad)

        # log
        logframe = ttk.LabelFrame(self, text="Progress")
        logframe.grid(row=9, column=0, columnspan=3, sticky="nsew", **pad)
        logframe.columnconfigure(0, weight=1)
        logframe.rowconfigure(0, weight=1)
        self.rowconfigure(9, weight=1)
        self.log = tk.Text(logframe, height=15, wrap="word", state="disabled",
                           font=("Consolas", 9))
        self.log.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(logframe, command=self.log.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.log["yscrollcommand"] = sb.set

        # status bar
        self.status = tk.StringVar(value="Ready. Choose a BOM and press Run.")
        ttk.Label(self, textvariable=self.status, relief="sunken", anchor="w"
                  ).grid(row=10, column=0, columnspan=3, sticky="ew", pady=(4, 0))

    # -------------------------------------------------------------- actions --
    def _pick_bom(self):
        path = filedialog.askopenfilename(
            title="Select BOM",
            filetypes=[("BOM files", "*.xlsx *.xls *.csv *.tsv"),
                       ("Excel", "*.xlsx *.xls"), ("CSV/TSV", "*.csv *.tsv"),
                       ("All files", "*.*")])
        if path:
            self.bom_var.set(path)
            if not self.out_var.get():
                self.out_var.set(os.path.splitext(path)[0] + "_priced.xlsx")

    def _pick_output(self):
        path = filedialog.asksaveasfilename(
            title="Save report as", defaultextension=".xlsx",
            filetypes=[("Excel", "*.xlsx")])
        if path:
            self.out_var.set(path)

    def _toggle_brands(self):
        self.brands_entry.configure(state="normal" if self.alt_var.get() else "disabled")

    def _log_write(self, text: str):
        self.log.configure(state="normal")
        self.log.insert("end", text)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _drain_log(self):
        """Pump queued engine output into the Text widget (runs on UI thread)."""
        try:
            while True:
                self._log_write(self.msg_q.get_nowait())
        except queue.Empty:
            pass
        self.after(100, self._drain_log)

    # ------------------------------------------------------------- run flow --
    def _start(self):
        bom = self.bom_var.get().strip()
        if not bom or not os.path.exists(bom):
            messagebox.showerror("Missing BOM", "Please choose a BOM file that exists.")
            return
        try:
            boards = int(float(self.boards_var.get()))
            if boards < 1:
                raise ValueError
        except ValueError:
            messagebox.showerror("Bad quantity", "Number of boards must be a positive whole number.")
            return
        try:
            delay = float(self.delay_var.get())
        except ValueError:
            delay = 2.5
        output = self.out_var.get().strip() or (os.path.splitext(bom)[0] + "_priced.xlsx")
        self.out_var.set(output)
        do_alt = self.alt_var.get()
        brands = [b.strip() for b in self.brands_var.get().split(",") if b.strip()] \
            if do_alt else DEFAULT_BRANDS
        # build config from file (API keys) + UI (enabled sources, currency)
        config = load_config()
        config["enable"] = {k: bool(v.get()) for k, v in self.src_vars.items()}
        config["display_currency"] = self.currency_var.get()

        # reset UI
        self.log.configure(state="normal"); self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.cancel_event.clear()
        self.output_path = output
        self.run_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.open_btn.configure(state="disabled")
        self.folder_btn.configure(state="disabled")
        self.progress.start(12)
        self.status.set("Working… querying LCSC (this can take a while for big BOMs).")

        self.worker = threading.Thread(
            target=self._run_job,
            args=(bom, boards, output, brands, do_alt, delay, config),
            daemon=True)
        self.worker.start()

    def _run_job(self, bom_path, boards, output, brands, do_alt, delay, config):
        """Runs on the worker thread. No tkinter calls here."""
        old_out, old_err = sys.stdout, sys.stderr
        writer = _QueueWriter(self.msg_q)
        sys.stdout = sys.stderr = writer
        result = {"ok": False, "msg": "", "cancelled": False}
        try:
            df = load_bom(bom_path)
            print(f"Loaded {len(df)} line item(s). Building {boards} board(s).")
            rows, meta = price_bom_multi(df, boards, config, do_alternates=do_alt,
                                         alt_brands=brands,
                                         should_cancel=self.cancel_event.is_set)
            if self.cancel_event.is_set():
                result["cancelled"] = True
                print("\nCancelled by user; no report written.")
            else:
                write_excel(rows, meta, output, boards, brands)
                priced = sum(1 for r in rows if r["status"] == "OK")
                sym = "₹" if meta["disp"] == "INR" else "$"
                basket = sum(r["cheapest_line"] for r in rows
                             if isinstance(r.get("cheapest_line"), (int, float)))
                result["ok"] = True
                result["msg"] = (f"{priced}/{len(rows)} priced · optimized basket "
                                 f"{sym}{basket:,.2f} ({meta['disp']})")
                print(f"\nDone. {result['msg']}\nWrote {output}")
        except Exception as e:
            result["msg"] = str(e)
            print("\nERROR:", e)
            print(traceback.format_exc())
        finally:
            sys.stdout, sys.stderr = old_out, old_err
        # schedule UI finalize on the main thread
        self.after(0, lambda: self._finish(result))

    def _finish(self, result):
        self.progress.stop()
        self.run_btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")
        if result.get("cancelled"):
            self.status.set("Cancelled.")
            return
        if result.get("ok"):
            self.status.set("Finished: " + result["msg"])
            self.open_btn.configure(state="normal")
            self.folder_btn.configure(state="normal")
            messagebox.showinfo("Done", result["msg"] + f"\n\nSaved to:\n{self.output_path}")
        else:
            self.status.set("Failed: " + (result.get("msg") or "see log"))
            messagebox.showerror("Failed", result.get("msg") or "See the log for details.")

    def _cancel(self):
        self.cancel_event.set()
        self.status.set("Stopping after the current part…")
        self.cancel_btn.configure(state="disabled")

    def _open_report(self):
        if self.output_path and os.path.exists(self.output_path):
            try:
                os.startfile(self.output_path)          # Windows
            except AttributeError:
                import subprocess
                subprocess.Popen(["open", self.output_path])
        else:
            messagebox.showwarning("Not found", "Report file not found.")

    def _open_folder(self):
        if self.output_path:
            folder = os.path.dirname(os.path.abspath(self.output_path))
            try:
                os.startfile(folder)
            except AttributeError:
                import subprocess
                subprocess.Popen(["open", folder])


def main():
    root = tk.Tk()
    root.title("BOM Price Comparison — LCSC · DigiKey · Mouser · Sharvi · Sunrom · Robu · Evelta")
    root.geometry("900x700")
    root.minsize(760, 600)
    try:
        ttk.Style().theme_use("vista")                  # native-ish on Windows
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
