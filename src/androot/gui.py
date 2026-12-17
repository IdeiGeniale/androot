"""Tkinter front end (standard library only).

All device work runs on a worker thread; the UI thread only touches widgets. Flashing keeps the
same guarantees as the CLI: pre-flight must pass, the plan is invalidated whenever an input
changes, and the exact confirmation phrase must be typed.
"""

from __future__ import annotations

import queue
import shlex
import threading
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any

from . import __version__, workflow
from .adb_manager import AdbManager
from .errors import AndrootError, SafetyError
from .safety_checks import (
    ALLOWED_PARTITIONS,
    Level,
    SafetyReport,
    confirmation_phrase,
    verify_image_file,
)

_LEVEL_TAG = {Level.PASS: "ok", Level.WARN: "warn", Level.FAIL: "fail"}
_Event = tuple[str, Any, Callable[[Any], None] | None]


class ConfirmDialog(tk.Toplevel):
    """Modal. The Flash button stays disabled until the phrase is typed exactly."""

    def __init__(self, parent: tk.Misc, phrase: str, product: str | None) -> None:
        super().__init__(parent)
        self.title("Confirm flash")
        self.transient(parent)
        self.resizable(False, False)
        self.confirmed = False
        self._phrase = phrase

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"This overwrites a partition on {product or 'the device'}.\n"
                             "A wrong image can leave the phone unbootable.\n\nType exactly:",
                  justify="left").pack(anchor="w")
        ttk.Label(body, text=phrase, font=("TkFixedFont", 11, "bold")).pack(anchor="w", pady=8)
        self._var = tk.StringVar()
        entry = ttk.Entry(body, textvariable=self._var, width=max(32, len(phrase) + 4))
        entry.pack(fill="x")
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        self._ok = ttk.Button(buttons, text="Flash", command=self._accept, state="disabled")
        self._ok.pack(side="right", padx=6)
        self._var.trace_add("write", self._on_change)
        entry.bind("<Return>", lambda _e: self._accept())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.wait_visibility()
        self.grab_set()
        entry.focus_set()
        self.wait_window()

    def _matches(self) -> bool:
        return self._var.get().strip() == self._phrase

    def _on_change(self, *_: object) -> None:
        self._ok.configure(state="normal" if self._matches() else "disabled")

    def _accept(self) -> None:
        if self._matches():
            self.confirmed = True
            self.destroy()


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title(f"androot {__version__} - safe boot-image workflow")
        root.geometry("900x720")
        root.minsize(760, 580)
        try:
            ttk.Style().theme_use("clam")
        except tk.TclError:
            pass

        self._events: queue.Queue[_Event] = queue.Queue()
        self._busy = False
        self._plan: workflow.FlashPlan | None = None
        self._action_buttons: list[ttk.Button] = []

        sv = tk.StringVar
        self.serial, self.stock_image, self.push_sha = sv(), sv(), sv()
        self.out_dir, self.pattern = sv(value=str(Path.home() / "androot-out")), sv(value="magisk_patched*.img")
        self.flash_image, self.flash_sha, self.fb_serial, self.accept_product = sv(), sv(), sv(), sv()
        self.partition = sv(value="auto")
        self.dry_run = tk.BooleanVar(value=True)
        self.allow_unknown = tk.BooleanVar(value=False)
        self.reboot_after = tk.BooleanVar(value=False)
        self.info_vars = {k: sv(value="-") for k in ("Device", "Serial", "Android", "Slots", "Patch target")}

        self._after_id: str | None = None
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build()
        self._poll()

    # ------------------------------------------------------------------ layout
    def _build(self) -> None:
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="x", padx=10, pady=(10, 4))
        for title, builder in (("1. Device", self._tab_device), ("2. Images", self._tab_images), ("3. Flash", self._tab_flash)):
            frame = ttk.Frame(notebook, padding=12)
            notebook.add(frame, text=title)
            frame.columnconfigure(1, weight=1)
            builder(frame)

        box = ttk.LabelFrame(self.root, text="Log", padding=4)
        box.pack(fill="both", expand=True, padx=10, pady=4)
        self.text = ScrolledText(box, height=12, state="disabled", wrap="word", bg="#101418", fg="#e6e6e6",
                                 insertbackground="#e6e6e6", font=("TkFixedFont", 10), relief="flat")
        self.text.pack(fill="both", expand=True)
        for tag, colour in (("head", "#7cc4ff"), ("ok", "#6fdc8c"), ("warn", "#ffb454"), ("fail", "#ff6b6b"), ("info", "#e6e6e6")):
            self.text.tag_configure(tag, foreground=colour)
        self.text.tag_configure("head", font=("TkFixedFont", 10, "bold"))

        bar = ttk.Frame(self.root)
        bar.pack(fill="x", padx=10, pady=(0, 10))
        self.status = ttk.Label(bar, text="Ready")
        self.status.pack(side="left")
        ttk.Button(bar, text="Clear log", command=self._clear_log).pack(side="right")
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=160)
        self.progress.pack(side="right", padx=8)

        for var in (self.flash_image, self.flash_sha, self.partition, self.fb_serial, self.accept_product, self.allow_unknown):
            var.trace_add("write", self._invalidate)
        self.dry_run.trace_add("write", lambda *_: self._update_flash_label())
        self._update_flash_label()
        self._refresh_buttons()
        self.log("androot ready. Start with step 1: Run doctor, then Read device info.", "head")

    def _entry_row(self, parent: ttk.Frame, row: int, label: str, var: tk.StringVar, browse: Callable[[], None] | None = None) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=3)
        ttk.Entry(parent, textvariable=var).grid(row=row, column=1, sticky="ew", padx=6)
        if browse:
            ttk.Button(parent, text="Browse...", command=browse).grid(row=row, column=2)

    def _button(self, parent: tk.Misc, text: str, command: Callable[[], None]) -> ttk.Button:
        btn = ttk.Button(parent, text=text, command=command)
        self._action_buttons.append(btn)
        return btn

    def _tab_device(self, f: ttk.Frame) -> None:
        self._entry_row(f, 0, "Pin ADB serial (optional)", self.serial)
        row = ttk.Frame(f)
        row.grid(row=1, column=0, columnspan=3, sticky="w", pady=8)
        self._button(row, "Run doctor", self.on_doctor).pack(side="left")
        self._button(row, "Read device info", self.on_info).pack(side="left", padx=8)
        info = ttk.LabelFrame(f, text="Device snapshot (saved for the flash safety checks)", padding=8)
        info.grid(row=2, column=0, columnspan=3, sticky="ew")
        info.columnconfigure(1, weight=1)
        for i, (key, var) in enumerate(self.info_vars.items()):
            ttk.Label(info, text=key + ":").grid(row=i, column=0, sticky="w")
            ttk.Label(info, textvariable=var).grid(row=i, column=1, sticky="w", padx=8)

    def _tab_images(self, f: ttk.Frame) -> None:
        self._entry_row(f, 0, "Stock image", self.stock_image, lambda: self._pick_file(self.stock_image))
        self._entry_row(f, 1, "SHA-256 (optional)", self.push_sha)
        self._button(f, "Verify and push to phone", self.on_push).grid(row=2, column=1, sticky="w", padx=6, pady=6)
        ttk.Separator(f).grid(row=3, column=0, columnspan=3, sticky="ew", pady=8)
        self._entry_row(f, 4, "Save patched image in", self.out_dir, lambda: self._pick_dir(self.out_dir))
        self._entry_row(f, 5, "Filename pattern", self.pattern)
        row = ttk.Frame(f)
        row.grid(row=6, column=1, sticky="w", padx=6, pady=6)
        self._button(row, "Pull newest patched image", self.on_pull).pack(side="left")
        self._button(row, "Reboot to bootloader", self.on_reboot_bootloader).pack(side="left", padx=8)

    def _tab_flash(self, f: ttk.Frame) -> None:
        self._entry_row(f, 0, "Patched image", self.flash_image, lambda: self._pick_file(self.flash_image))
        self._entry_row(f, 1, "SHA-256 (optional)", self.flash_sha)
        ttk.Label(f, text="Partition").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Combobox(f, textvariable=self.partition, values=("auto", *ALLOWED_PARTITIONS), state="readonly",
                     width=12).grid(row=2, column=1, sticky="w", padx=6)
        self._entry_row(f, 3, "Fastboot serial (optional)", self.fb_serial)
        self._entry_row(f, 4, "Accept fastboot product", self.accept_product)
        opts = ttk.Frame(f)
        opts.grid(row=5, column=1, sticky="w", padx=6, pady=4)
        ttk.Checkbutton(opts, text="Dry run (never writes)", variable=self.dry_run).pack(anchor="w")
        ttk.Checkbutton(opts, text="Allow unknown bootloader lock state", variable=self.allow_unknown).pack(anchor="w")
        ttk.Checkbutton(opts, text="Reboot after a successful flash", variable=self.reboot_after).pack(anchor="w")
        row = ttk.Frame(f)
        row.grid(row=6, column=1, sticky="w", padx=6, pady=6)
        self._button(row, "1. Run safety checks", self.on_checks).pack(side="left")
        self.flash_btn = ttk.Button(row, command=self.on_flash)
        self.flash_btn.pack(side="left", padx=8)

    def close(self) -> None:
        if self._after_id is not None:
            self.root.after_cancel(self._after_id)
            self._after_id = None
        self.root.destroy()

    # ------------------------------------------------------------------ helpers
    def _pick_file(self, var: tk.StringVar) -> None:
        path = filedialog.askopenfilename(filetypes=[("Android images", "*.img"), ("All files", "*")])
        if path:
            var.set(path)

    def _pick_dir(self, var: tk.StringVar) -> None:
        path = filedialog.askdirectory()
        if path:
            var.set(path)

    def log(self, text: str, tag: str = "info") -> None:
        self.text.configure(state="normal")
        self.text.insert("end", text + "\n", tag)
        self.text.see("end")
        self.text.configure(state="disabled")

    def _clear_log(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def show_report(self, report: SafetyReport, summary: bool = True) -> None:
        for check in report.checks:
            self.log(check.line, _LEVEL_TAG[check.level])
        if summary:
            self.log("Pre-flight: " + ("PASSED" if report.ok else "FAILED - nothing can be flashed"),
                     "ok" if report.ok else "fail")

    def qlog(self, text: str, tag: str = "info") -> None:
        """Thread-safe logging for worker threads."""
        self._events.put(("log", (text, tag), None))

    def qreport(self, report: SafetyReport) -> None:
        for check in report.checks:
            self.qlog(check.line, _LEVEL_TAG[check.level])

    def _inputs_key(self) -> tuple[str, ...]:
        return tuple(str(v.get()) for v in (self.flash_image, self.flash_sha, self.partition, self.fb_serial,
                                            self.accept_product, self.allow_unknown))

    def _invalidate(self, *_: object) -> None:
        self._plan = None
        self._refresh_buttons()

    def _update_flash_label(self) -> None:
        self.flash_btn.configure(text="2. Show command (dry run)" if self.dry_run.get() else "2. Flash...")

    def _refresh_buttons(self) -> None:
        for btn in self._action_buttons:
            btn.configure(state="disabled" if self._busy else "normal")
        ready = not self._busy and self._plan is not None and self._plan.ready
        self.flash_btn.configure(state="normal" if ready else "disabled")

    # ------------------------------------------------------------------ threading
    def run_async(self, label: str, work: Callable[[], Any], done: Callable[[Any], None] | None = None) -> None:
        if self._busy:
            return
        self._busy = True
        self.status.configure(text=label + "...")
        self.progress.start(12)
        self.log(f"==> {label}", "head")
        self._refresh_buttons()

        def target() -> None:
            try:
                self._events.put(("ok", work(), done))
            except AndrootError as exc:
                self._events.put(("err", str(exc), None))
            except Exception as exc:  # noqa: BLE001 - surface anything to the user, never die silently
                self._events.put(("err", f"Unexpected {type(exc).__name__}: {exc}", None))

        threading.Thread(target=target, daemon=True).start()

    def _poll(self) -> None:
        try:
            while True:
                kind, payload, done = self._events.get_nowait()
                if kind == "log":
                    self.log(*payload)
                    continue
                self._busy = False
                self.progress.stop()
                self.status.configure(text="Ready")
                if kind == "ok":
                    if done:
                        done(payload)
                else:
                    self.log(f"error: {payload}", "fail")
                    messagebox.showerror("androot", str(payload))
                self._refresh_buttons()
        except queue.Empty:
            pass
        self._after_id = self.root.after(100, self._poll)

    # ------------------------------------------------------------------ step 1
    def on_doctor(self) -> None:
        def done(result: tuple[SafetyReport, list[str]]) -> None:
            self.show_report(result[0], summary=False)
            for note in result[1]:
                self.log(note)

        self.run_async("Checking environment", workflow.doctor, done)

    def on_info(self) -> None:
        serial = self.serial.get().strip() or None

        def done(result: Any) -> None:
            info, advice, path = result
            v = self.info_vars
            v["Device"].set(f"{info.manufacturer} {info.model} ({info.codename})")
            v["Serial"].set(info.serial)
            v["Android"].set(f"SDK {info.sdk} (launch API {info.first_api_level})")
            v["Slots"].set(f"A/B, active {info.active_slot or '?'}" if info.is_ab else "A-only")
            v["Patch target"].set(f"{advice.partition} [{advice.confidence} confidence: {advice.reason}]")
            self.log(f"Snapshot saved to {path}", "ok")

        self.run_async("Reading device info", lambda: workflow.read_device_info(serial), done)

    # ------------------------------------------------------------------ step 2
    def on_push(self) -> None:
        raw = self.stock_image.get().strip()
        if not raw:
            messagebox.showwarning("androot", "Choose a stock image first.")
            return
        path, sha, serial = Path(raw), self.push_sha.get().strip() or None, self.serial.get().strip() or None

        def work() -> str:
            report = SafetyReport()
            image = verify_image_file(path, sha, report)
            self.qreport(report)
            if image is None or not report.ok:
                raise SafetyError("Image failed verification; not pushing.")
            return AdbManager.connect(serial).push(image.path)

        self.run_async("Pushing image", work,
                       lambda remote: self.log(f"Pushed to {remote}. Patch it in the Magisk/KernelSU app, then pull it back.", "ok"))

    def on_pull(self) -> None:
        out, pattern, serial = Path(self.out_dir.get().strip()), self.pattern.get().strip(), self.serial.get().strip() or None

        def work() -> Path:
            pulled = AdbManager.connect(serial).pull_latest_patched(out, pattern)
            report = SafetyReport()
            verify_image_file(pulled, None, report)
            self.qreport(report)
            return pulled

        def done(pulled: Path) -> None:
            self.flash_image.set(str(pulled))
            self.log(f"Pulled {pulled} (filled in on the Flash tab).", "ok")

        self.run_async("Pulling patched image", work, done)

    def on_reboot_bootloader(self) -> None:
        if not messagebox.askokcancel("Reboot to bootloader",
                                      "Reboot the phone into the bootloader now?\n\nSamsung devices enter "
                                      "Download mode instead, which is not fastboot."):
            return
        serial = self.serial.get().strip() or None
        self.run_async("Rebooting to bootloader", lambda: AdbManager.connect(serial).reboot_bootloader(),
                       lambda _: self.log("Reboot requested. Wait for the bootloader screen before step 3.", "ok"))

    # ------------------------------------------------------------------ step 3
    def on_checks(self) -> None:
        image = self.flash_image.get().strip()
        if not image:
            messagebox.showwarning("androot", "Choose the patched image first.")
            return
        key = self._inputs_key()
        choice = self.partition.get()
        kwargs: dict[str, Any] = dict(
            image_path=Path(image),
            partition=None if choice == "auto" else choice,
            sha256=self.flash_sha.get().strip() or None,
            serial=self.fb_serial.get().strip() or None,
            accept_product=self.accept_product.get().strip() or None,
            allow_unknown_lock_state=self.allow_unknown.get(),
        )
        self._plan = None
        report = SafetyReport()

        def work() -> workflow.FlashPlan:
            try:
                return workflow.prepare_flash(**kwargs, report=report)
            except AndrootError:
                self.qreport(report)
                raise

        def done(plan: workflow.FlashPlan) -> None:
            self.show_report(plan.report)
            if key != self._inputs_key():
                self.log("Inputs changed while checking; run the safety checks again.", "warn")
                return
            self._plan = plan
            if plan.ready and plan.command:
                self.log(f"Target partition: {plan.target}\nCommand: {shlex.join(plan.command)}", "info")

        self.run_async("Running safety checks", work, done)

    def _update_after_flash(self, plan: workflow.FlashPlan) -> None:
        self._plan = None
        self.log(f"Flashed {plan.target}." + (" Rebooting." if self.reboot_after.get() else " Reboot when ready."), "ok")

    def on_flash(self) -> None:
        plan = self._plan
        if plan is None or not plan.ready or plan.command is None or plan.target is None:
            return
        if self.dry_run.get():
            self.log("[dry-run] would execute:\n  " + shlex.join(plan.command), "info")
            return
        phrase = confirmation_phrase(plan.target, plan.serial or "?")
        if not ConfirmDialog(self.root, phrase, plan.product).confirmed:
            self.log("Flash cancelled; nothing was written.", "warn")
            return
        reboot = self.reboot_after.get()
        self.run_async(f"Flashing {plan.target}", lambda: workflow.execute_flash(plan, reboot=reboot),
                       lambda _: self._update_after_flash(plan))


def main() -> int:
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise AndrootError(f"Cannot open a display ({exc}). Start this from a desktop session.") from exc
    App(root)
    root.mainloop()
    return 0
