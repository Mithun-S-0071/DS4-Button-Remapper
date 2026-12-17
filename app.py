"""
DS4 Button Remapper

Supports DualShock 4 and compatible controllers over both USB (Report 0x01)
and Bluetooth (Report 0x11) with ViGEmBus virtual DS4/X360 output and
optional Nefarius HidHide cloaking.
"""

from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Optional
import uuid

from ds4_hid import (
    DPAD_LABELS,
    DS4_BUTTON_NAMES,
    DS4HidConnection,
    DS4State,
    HidDeviceInfo,
    enumerate_hid_devices,
    parse_ds4_report,
)
from hidhide_helper import (
    cloak_physical_device,
    ensure_app_registered,
    find_hidhide_cli,
    uncloak_physical_device,
)
from remap_engine import (
    ALL_TARGET_BUTTONS,
    CaptureResult,
    RawButtonDetector,
    RemapRule,
    RemapRuntime,
    load_config,
    save_config,
)


BG = "#0F172A"
CARD = "#1E293B"
CARD_ALT = "#293548"
BORDER = "#334155"
FG = "#F1F5F9"
MUTED = "#94A3B8"
ACCENT = "#38BDF8"
GREEN = "#22C55E"
AMBER = "#F59E0B"
RED = "#EF4444"
BLUE_OUT = "#2563EB"


class RuleEditorDialog(tk.Toplevel):
    """Modal dialog to create or edit a button remap rule."""

    def __init__(
        self,
        parent: tk.Widget,
        rule: Optional[RemapRule] = None,
        prefill_raw: Optional[tuple[int, int]] = None,
    ) -> None:
        super().__init__(parent)
        self.title("Edit Remap Rule" if rule else "New Remap Rule")
        self.configure(bg=BG)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.result: Optional[RemapRule] = None
        self._rule_id = rule.id if rule else f"rule_{uuid.uuid4().hex[:8]}"

        self.v_name = tk.StringVar(value=rule.name if rule else "Custom Remap")
        self.v_enabled = tk.BooleanVar(value=rule.enabled if rule else True)
        self.v_trig_type = tk.StringVar(
            value="raw_bit" if prefill_raw else (rule.trigger_type if rule else "button")
        )
        self.v_trig_byte = tk.IntVar(
            value=prefill_raw[0] if prefill_raw else (rule.trigger_byte if rule else 31)
        )
        self.v_trig_mask = tk.StringVar(
            value=(
                f"0x{prefill_raw[1]:02X}"
                if prefill_raw
                else (f"0x{rule.trigger_mask:02X}" if rule else "0x01")
            )
        )
        self.v_trig_invert = tk.BooleanVar(value=rule.trigger_invert if rule else False)
        self.v_trig_btn1 = tk.StringVar(
            value=(rule.trigger_buttons[0] if rule and rule.trigger_buttons else "TOUCHPAD")
        )
        self.v_trig_btn2 = tk.StringVar(
            value=(
                rule.trigger_buttons[1]
                if rule and len(rule.trigger_buttons) > 1
                else "L1"
            )
        )
        self.v_suppress = tk.BooleanVar(value=rule.suppress_source if rule else True)
        self.v_hold_extend = tk.IntVar(value=rule.hold_extend_ms if rule else 0)
        self.v_combo_win = tk.IntVar(value=rule.combo_window_ms if rule else 0)

        self.v_target1 = tk.StringVar(
            value=(rule.target_buttons[0] if rule and rule.target_buttons else "R1")
        )
        self.v_target2 = tk.StringVar(
            value=(
                rule.target_buttons[1]
                if rule and len(rule.target_buttons) > 1
                else "(none)"
            )
        )

        self._build_ui()
        self._update_visibility()
        self.wait_visibility()
        self.focus_set()

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 6}
        frm = tk.Frame(self, bg=BG)
        frm.pack(fill="both", expand=True, padx=12, pady=12)

        tk.Label(frm, text="Rule Name:", bg=BG, fg=FG).grid(row=0, column=0, sticky="w", **pad)
        tk.Entry(frm, textvariable=self.v_name, width=34, bg=CARD, fg=FG, insertbackground=FG, relief="flat").grid(
            row=0, column=1, columnspan=2, sticky="ew", **pad
        )
        tk.Checkbutton(
            frm,
            text="Enabled",
            variable=self.v_enabled,
            bg=BG,
            fg=FG,
            selectcolor=CARD,
            activebackground=BG,
            activeforeground=FG,
        ).grid(row=0, column=3, sticky="w", **pad)

        tk.Label(frm, text="Trigger Type:", bg=BG, fg=ACCENT, font=("Segoe UI", 9, "bold")).grid(
            row=1, column=0, sticky="w", **pad
        )
        trig_cb = ttk.Combobox(
            frm, textvariable=self.v_trig_type, values=["button", "combo", "raw_bit"], state="readonly", width=16
        )
        trig_cb.grid(row=1, column=1, sticky="w", **pad)
        trig_cb.bind("<<ComboboxSelected>>", lambda _e: self._update_visibility())

        self.raw_frame = tk.Frame(frm, bg=CARD, padx=10, pady=8)
        self.raw_frame.grid(row=2, column=0, columnspan=4, sticky="ew", padx=10, pady=4)
        tk.Label(self.raw_frame, text="Byte Index (0..77):", bg=CARD, fg=FG).grid(row=0, column=0, padx=4)
        tk.Spinbox(self.raw_frame, from_=0, to=77, textvariable=self.v_trig_byte, width=6, bg=CARD_ALT, fg=FG).grid(
            row=0, column=1, padx=4
        )
        tk.Label(self.raw_frame, text="Bit Mask (hex):", bg=CARD, fg=FG).grid(row=0, column=2, padx=4)
        tk.Entry(self.raw_frame, textvariable=self.v_trig_mask, width=8, bg=CARD_ALT, fg=FG).grid(
            row=0, column=3, padx=4
        )
        tk.Checkbutton(
            self.raw_frame, text="Invert (active-low)", variable=self.v_trig_invert, bg=CARD, fg=FG, selectcolor=CARD_ALT
        ).grid(row=0, column=4, padx=6)

        self.btn_frame = tk.Frame(frm, bg=CARD, padx=10, pady=8)
        self.btn_frame.grid(row=3, column=0, columnspan=4, sticky="ew", padx=10, pady=4)
        tk.Label(self.btn_frame, text="Button 1:", bg=CARD, fg=FG).grid(row=0, column=0, padx=4)
        ttk.Combobox(
            self.btn_frame, textvariable=self.v_trig_btn1, values=list(DS4_BUTTON_NAMES), state="readonly", width=13
        ).grid(row=0, column=1, padx=4)
        self.lbl_btn2 = tk.Label(self.btn_frame, text="+ Button 2:", bg=CARD, fg=FG)
        self.lbl_btn2.grid(row=0, column=2, padx=4)
        self.cb_btn2 = ttk.Combobox(
            self.btn_frame, textvariable=self.v_trig_btn2, values=list(DS4_BUTTON_NAMES), state="readonly", width=13
        )
        self.cb_btn2.grid(row=0, column=3, padx=4)
        tk.Checkbutton(
            self.btn_frame, text="Suppress source button(s)", variable=self.v_suppress, bg=CARD, fg=FG, selectcolor=CARD_ALT
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.lbl_cwin = tk.Label(self.btn_frame, text="Combo window (ms):", bg=CARD, fg=MUTED)
        self.lbl_cwin.grid(row=1, column=2, sticky="e", pady=(6, 0))
        self.sp_cwin = tk.Spinbox(
            self.btn_frame, from_=0, to=500, increment=20, textvariable=self.v_combo_win, width=7, bg=CARD_ALT, fg=FG
        )
        self.sp_cwin.grid(row=1, column=3, sticky="w", padx=4, pady=(6, 0))

        tk.Label(frm, text="Remap Target:", bg=BG, fg=ACCENT, font=("Segoe UI", 9, "bold")).grid(
            row=4, column=0, sticky="w", **pad
        )
        self.remap_frame = tk.Frame(frm, bg=CARD, padx=10, pady=8)
        self.remap_frame.grid(row=5, column=0, columnspan=4, sticky="ew", padx=10, pady=4)
        tk.Label(self.remap_frame, text="Output Button:", bg=CARD, fg=FG).grid(row=0, column=0, padx=4)
        ttk.Combobox(
            self.remap_frame, textvariable=self.v_target1, values=ALL_TARGET_BUTTONS, state="readonly", width=13
        ).grid(row=0, column=1, padx=4)
        tk.Label(self.remap_frame, text="+ Optional 2nd:", bg=CARD, fg=FG).grid(row=0, column=2, padx=4)
        ttk.Combobox(
            self.remap_frame,
            textvariable=self.v_target2,
            values=["(none)"] + ALL_TARGET_BUTTONS,
            state="readonly",
            width=13,
        ).grid(row=0, column=3, padx=4)
        tk.Label(self.remap_frame, text="Hold Extend (ms):", bg=CARD, fg=MUTED).grid(
            row=1, column=0, padx=4, pady=(6, 0), sticky="w"
        )
        tk.Spinbox(
            self.remap_frame, from_=0, to=2000, increment=20, textvariable=self.v_hold_extend, width=8, bg=CARD_ALT, fg=FG
        ).grid(row=1, column=1, padx=4, pady=(6, 0), sticky="w")
        tk.Label(
            self.remap_frame, text="(Optional release smoothing in ms)", bg=CARD, fg=MUTED
        ).grid(row=1, column=2, columnspan=2, padx=4, pady=(6, 0), sticky="w")

        btns = tk.Frame(frm, bg=BG)
        btns.grid(row=6, column=0, columnspan=4, sticky="e", pady=(10, 2))
        tk.Button(btns, text="Cancel", command=self.destroy, bg=CARD_ALT, fg=FG, width=10, relief="flat").pack(
            side="right", padx=4
        )
        tk.Button(btns, text="Save Rule", command=self._on_save, bg=ACCENT, fg="#08101E", width=12, relief="flat").pack(
            side="right", padx=4
        )

    def _update_visibility(self) -> None:
        tt = self.v_trig_type.get()
        if tt == "raw_bit":
            self.raw_frame.grid()
            self.btn_frame.grid_remove()
        else:
            self.raw_frame.grid_remove()
            self.btn_frame.grid()
            if tt == "combo":
                self.lbl_btn2.grid()
                self.cb_btn2.grid()
                self.lbl_cwin.grid()
                self.sp_cwin.grid()
            else:
                self.lbl_btn2.grid_remove()
                self.cb_btn2.grid_remove()
                self.lbl_cwin.grid_remove()
                self.sp_cwin.grid_remove()

    def _on_save(self) -> None:
        name = self.v_name.get().strip() or "Unnamed Rule"
        tt = self.v_trig_type.get()
        trig_byte = 0
        trig_mask = 0
        trig_btns: list[str] = []

        if tt == "raw_bit":
            trig_byte = int(self.v_trig_byte.get())
            try:
                trig_mask = int(self.v_trig_mask.get().strip(), 0) & 0xFF
            except ValueError:
                messagebox.showerror("Invalid Mask", "Bit mask must be a hex or integer number like 0x01.", parent=self)
                return
            if trig_mask == 0:
                messagebox.showerror("Invalid Mask", "Bit mask cannot be 0x00.", parent=self)
                return
        elif tt == "button":
            trig_btns = [self.v_trig_btn1.get()]
        else:
            b1, b2 = self.v_trig_btn1.get(), self.v_trig_btn2.get()
            trig_btns = [b1] if b1 == b2 else [b1, b2]

        targets = [self.v_target1.get()]
        if self.v_target2.get() != "(none)" and self.v_target2.get() not in targets:
            targets.append(self.v_target2.get())

        self.result = RemapRule(
            id=self._rule_id,
            name=name,
            enabled=self.v_enabled.get(),
            trigger_type=tt,
            trigger_byte=trig_byte,
            trigger_mask=trig_mask,
            trigger_invert=self.v_trig_invert.get(),
            trigger_buttons=trig_btns,
            target_buttons=targets,
            suppress_source=self.v_suppress.get(),
            hold_extend_ms=max(0, int(self.v_hold_extend.get())),
            combo_window_ms=max(0, int(self.v_combo_win.get())) if tt == "combo" else 0,
        )
        self.destroy()


class DS4RemapperApp(tk.Tk):
    def __init__(self, auto_start_virtual: bool = False) -> None:
        super().__init__()
        self.title("DS4 Button Remapper")
        self.geometry("1040x700")
        self.minsize(900, 620)
        self.configure(bg=BG)

        self._style_ttk()

        self.devices: list[HidDeviceInfo] = []
        self.conn: Optional[DS4HidConnection] = None
        self.detector = RawButtonDetector()
        self.runtime = RemapRuntime()
        self.runtime.on_log = self._enqueue_log
        self.runtime.on_rumble = self._on_virtual_rumble

        self.rules, vmode = load_config()
        self.runtime.set_rules(self.rules)

        self.v_device = tk.StringVar()
        self.v_conn_status = tk.StringVar(value="Disconnected")
        self.v_hz = tk.StringVar(value="0.0 Hz")
        self.v_battery = tk.StringVar(value="Battery: --")
        self.v_vpad_mode = tk.StringVar(value=vmode)
        self.v_vpad_status = tk.StringVar(value="Virtual Gamepad: Stopped")
        self.v_hide_physical = tk.BooleanVar(value=find_hidhide_cli() is not None)
        self.v_hidhide_status = tk.StringVar(
            value="HidHide: Installed (Ready)" if find_hidhide_cli() else "HidHide: Not Installed"
        )
        self.v_detect_status = tk.StringVar(
            value="Click 'Detect Extra / Unmapped Button' to test whether an extra controller button emits raw HID signals."
        )

        self._latest_raw: Optional[bytes] = None
        self._latest_state: Optional[DS4State] = None
        self._baseline_hex_ref: Optional[bytes] = None
        self._last_capture_raw_hit: Optional[tuple[int, int]] = None
        self._feat_snapshot_a: Optional[dict[int, bytes]] = None
        self._log_queue: queue.Queue[str] = queue.Queue()

        self._hex_labels: list[tk.Label] = []
        self._prev_hex_state: list[tuple[str, str, str]] = [("", "", "")] * 78
        self._btn_badges: dict[str, tk.Label] = {}
        self._prev_btn_style: dict[str, tuple[str, str]] = {}
        self._vout_badges: dict[str, tk.Label] = {}
        self._prev_vout_style: dict[str, tuple[str, str]] = {}
        self._prev_axes_txt = ""
        self._prev_bat_txt = ""

        self._build_ui()
        self._refresh_rules_views()
        ensure_app_registered()
        self._refresh_devices(auto_connect=True)
        if auto_start_virtual and self.conn and self.conn.is_open:
            self._toggle_virtual_pad(silent=True)

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(33, self._ui_tick)

    def _style_ttk(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", background=CARD, foreground=MUTED, padding=(14, 7), font=("Segoe UI", 9, "bold"))
        style.map("TNotebook.Tab", background=[("selected", CARD_ALT)], foreground=[("selected", ACCENT)])
        style.configure("Treeview", background=CARD, foreground=FG, fieldbackground=CARD, rowheight=26, borderwidth=0)
        style.configure("Treeview.Heading", background=CARD_ALT, foreground=ACCENT, relief="flat", font=("Segoe UI", 9, "bold"))
        style.map("Treeview", background=[("selected", "#0EA5E9")], foreground=[("selected", "#08101E")])
        style.configure("TProgressbar", troughcolor=CARD_ALT, background=ACCENT, thickness=10, borderwidth=0)

    def _enqueue_log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self._log_queue.put(f"[{ts}] {msg}")

    def _on_virtual_rumble(self, small: int, large: int, r: int, g: int, b: int) -> None:
        if self.conn and self.conn.is_open:
            self.conn.send_output_report(small_motor=small, large_motor=large, r=r, g=g, b=b)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        top = tk.Frame(self, bg=CARD, padx=14, pady=10, highlightbackground=BORDER, highlightthickness=1)
        top.pack(fill="x", padx=10, pady=(10, 8))

        tk.Label(top, text="Controller:", bg=CARD, fg=MUTED, font=("Segoe UI", 9, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        self.cb_devices = ttk.Combobox(top, textvariable=self.v_device, state="readonly", width=46)
        self.cb_devices.grid(row=0, column=1, padx=(6, 4), sticky="w")
        tk.Button(
            top, text="Refresh", command=lambda: self._refresh_devices(False), bg=CARD_ALT, fg=FG, relief="flat", padx=8
        ).grid(row=0, column=2, padx=2)
        self.btn_connect = tk.Button(
            top, text="Connect", command=self._toggle_connect, bg=ACCENT, fg="#08101E", relief="flat", padx=10, font=("Segoe UI", 9, "bold")
        )
        self.btn_connect.grid(row=0, column=3, padx=2)
        tk.Button(
            top, text="Test Rumble", command=self._test_rumble_led, bg=CARD_ALT, fg=FG, relief="flat", padx=8
        ).grid(row=0, column=4, padx=2)

        status_row = tk.Frame(top, bg=CARD)
        status_row.grid(row=1, column=0, columnspan=5, sticky="w", pady=(7, 0))
        self.lbl_conn = tk.Label(status_row, textvariable=self.v_conn_status, bg=CARD, fg=GREEN, font=("Segoe UI", 9, "bold"))
        self.lbl_conn.pack(side="left")
        tk.Label(status_row, text="  •  ", bg=CARD, fg=MUTED).pack(side="left")
        tk.Label(status_row, textvariable=self.v_hz, bg=CARD, fg=ACCENT, font=("Consolas", 9, "bold")).pack(side="left")
        tk.Label(status_row, text="  •  ", bg=CARD, fg=MUTED).pack(side="left")
        tk.Label(status_row, textvariable=self.v_battery, bg=CARD, fg=FG, font=("Segoe UI", 9)).pack(side="left")

        vbar = tk.Frame(top, bg=CARD)
        vbar.grid(row=0, column=5, rowspan=2, sticky="e", padx=(16, 0))
        top.grid_columnconfigure(5, weight=1)

        tk.Label(vbar, text="Output:", bg=CARD, fg=MUTED, font=("Segoe UI", 9, "bold")).grid(row=0, column=0, padx=4)
        mode_cb = ttk.Combobox(vbar, textvariable=self.v_vpad_mode, values=["DS4", "X360"], state="readonly", width=6)
        mode_cb.grid(row=0, column=1, padx=4)
        mode_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_vmode_changed())

        self.btn_vpad = tk.Button(
            vbar,
            text="Start Virtual Gamepad",
            command=self._toggle_virtual_pad,
            bg=GREEN,
            fg="#052E16",
            relief="flat",
            padx=12,
            font=("Segoe UI", 9, "bold"),
        )
        self.btn_vpad.grid(row=0, column=2, padx=(4, 0))

        tk.Checkbutton(
            vbar,
            text="Hide Original (HidHide)",
            variable=self.v_hide_physical,
            command=self._on_hide_toggle,
            bg=CARD,
            fg=FG,
            selectcolor=CARD_ALT,
            activebackground=CARD,
            activeforeground=FG,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(7, 0))
        tk.Label(vbar, textvariable=self.v_vpad_status, bg=CARD, fg=AMBER, font=("Segoe UI", 9, "bold")).grid(
            row=1, column=2, sticky="e", pady=(7, 0)
        )

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        self.tab_dash = tk.Frame(self.nb, bg=BG)
        self.tab_rules = tk.Frame(self.nb, bg=BG)
        self.tab_inspect = tk.Frame(self.nb, bg=BG)
        self.tab_setup = tk.Frame(self.nb, bg=BG)

        self.nb.add(self.tab_dash, text="1. Live Remapper")
        self.nb.add(self.tab_rules, text="2. Remap Rules")
        self.nb.add(self.tab_inspect, text="3. Button Detector & Raw HID")
        self.nb.add(self.tab_setup, text="4. Setup, HidHide & Probe")

        self._build_dashboard_tab()
        self._build_rules_tab()
        self._build_inspector_tab()
        self._build_setup_tab()

    def _build_dashboard_tab(self) -> None:
        wrap = tk.Frame(self.tab_dash, bg=BG, padx=6, pady=6)
        wrap.pack(fill="both", expand=True)
        wrap.grid_columnconfigure(0, weight=1)
        wrap.grid_columnconfigure(1, weight=1)
        wrap.grid_rowconfigure(0, weight=0)
        wrap.grid_rowconfigure(1, weight=1)

        left = tk.Frame(wrap, bg=CARD, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 5), pady=(0, 8))
        tk.Label(left, text="Physical Controller Input", bg=CARD, fg=ACCENT, font=("Segoe UI", 10, "bold")).pack(
            anchor="w"
        )
        grid = tk.Frame(left, bg=CARD)
        grid.pack(fill="x", pady=(8, 8))
        for idx, bname in enumerate(DS4_BUTTON_NAMES):
            r, c = divmod(idx, 4)
            lbl = tk.Label(grid, text=bname, bg=CARD_ALT, fg=MUTED, width=11, pady=5, font=("Segoe UI", 8, "bold"))
            lbl.grid(row=r, column=c, padx=3, pady=3, sticky="ew")
            grid.grid_columnconfigure(c, weight=1)
            self._btn_badges[bname] = lbl

        self.lbl_axes = tk.Label(
            left,
            text="LX:128 LY:128  RX:128 RY:128  |  DPAD: NONE",
            bg=CARD_ALT,
            fg=FG,
            font=("Consolas", 9),
            pady=5,
            padx=8,
        )
        self.lbl_axes.pack(fill="x", pady=(2, 6))

        trig_row = tk.Frame(left, bg=CARD)
        trig_row.pack(fill="x")
        tk.Label(trig_row, text="L2", bg=CARD, fg=MUTED, font=("Consolas", 9, "bold")).pack(side="left", padx=(0, 4))
        self.pb_l2 = ttk.Progressbar(trig_row, maximum=255, mode="determinate")
        self.pb_l2.pack(side="left", fill="x", expand=True, padx=(0, 12))
        tk.Label(trig_row, text="R2", bg=CARD, fg=MUTED, font=("Consolas", 9, "bold")).pack(side="left", padx=(0, 4))
        self.pb_r2 = ttk.Progressbar(trig_row, maximum=255, mode="determinate")
        self.pb_r2.pack(side="left", fill="x", expand=True)

        right = tk.Frame(wrap, bg=CARD, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        right.grid(row=0, column=1, sticky="nsew", padx=(5, 0), pady=(0, 8))
        hdr = tk.Frame(right, bg=CARD)
        hdr.pack(fill="x")
        tk.Label(hdr, text="Virtual Output Preview", bg=CARD, fg=GREEN, font=("Segoe UI", 10, "bold")).pack(side="left")
        tk.Label(hdr, text="(Green = Remapped  |  Blue = Passthrough)", bg=CARD, fg=MUTED, font=("Segoe UI", 8)).pack(
            side="right"
        )
        vgrid = tk.Frame(right, bg=CARD)
        vgrid.pack(fill="x", pady=(8, 8))
        for idx, bname in enumerate(DS4_BUTTON_NAMES):
            r, c = divmod(idx, 4)
            lbl = tk.Label(vgrid, text=bname, bg=CARD_ALT, fg=MUTED, width=11, pady=5, font=("Segoe UI", 8, "bold"))
            lbl.grid(row=r, column=c, padx=3, pady=3, sticky="ew")
            vgrid.grid_columnconfigure(c, weight=1)
            self._vout_badges[bname] = lbl

        tk.Label(
            right,
            text="Enabled rules below are applied live to the active Virtual Gamepad.",
            bg=CARD,
            fg=MUTED,
            font=("Segoe UI", 8),
        ).pack(anchor="w", pady=(6, 0))

        qcard = tk.Frame(wrap, bg=CARD, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        qcard.grid(row=1, column=0, columnspan=2, sticky="nsew")
        qhdr = tk.Frame(qcard, bg=CARD)
        qhdr.pack(fill="x", pady=(0, 6))
        tk.Label(
            qhdr, text="Active Remap Rules (Double-click to Toggle)", bg=CARD, fg=ACCENT, font=("Segoe UI", 10, "bold")
        ).pack(side="left")
        tk.Button(
            qhdr,
            text="Configure Rules ->",
            command=lambda: self.nb.select(self.tab_rules),
            bg=CARD_ALT,
            fg=FG,
            relief="flat",
            padx=8,
        ).pack(side="right")

        cols = ("enabled", "name", "trigger", "target", "hits")
        self.dash_tree = ttk.Treeview(qcard, columns=cols, show="headings", selectmode="browse", height=6)
        for c, title, w in [
            ("enabled", "Active", 70),
            ("name", "Rule Name", 280),
            ("trigger", "Input Trigger", 260),
            ("target", "Output Button", 220),
            ("hits", "Hits", 70),
        ]:
            self.dash_tree.heading(c, text=title)
            self.dash_tree.column(c, width=w, anchor="center" if c in ("enabled", "hits") else "w")
        self.dash_tree.pack(fill="both", expand=True)
        self.dash_tree.bind("<Double-1>", lambda _e: self._toggle_rule_from_tree(self.dash_tree))

    def _build_rules_tab(self) -> None:
        top = tk.Frame(self.tab_rules, bg=BG, padx=6, pady=6)
        top.pack(fill="both", expand=True)

        bar = tk.Frame(top, bg=CARD, padx=10, pady=8, highlightbackground=BORDER, highlightthickness=1)
        bar.pack(fill="x", pady=(0, 6))

        tk.Button(
            bar, text="+ New Rule", command=self._new_rule, bg=ACCENT, fg="#08101E", relief="flat", padx=10, font=("Segoe UI", 9, "bold")
        ).pack(side="left", padx=3)
        tk.Button(bar, text="Edit", command=self._edit_rule, bg=CARD_ALT, fg=FG, relief="flat", padx=10).pack(
            side="left", padx=3
        )
        tk.Button(
            bar, text="Toggle Enable", command=lambda: self._toggle_rule_from_tree(self.tree), bg=CARD_ALT, fg=FG, relief="flat", padx=10
        ).pack(side="left", padx=3)
        tk.Button(bar, text="Delete", command=self._delete_rule, bg=RED, fg=FG, relief="flat", padx=10).pack(
            side="left", padx=3
        )
        tk.Button(
            bar, text="Save config.json", command=self._save_rules, bg=GREEN, fg="#052E16", relief="flat", padx=10, font=("Segoe UI", 9, "bold")
        ).pack(side="right", padx=3)

        cols = ("enabled", "name", "trigger", "target", "suppress", "hits")
        self.tree = ttk.Treeview(top, columns=cols, show="headings", selectmode="browse")
        for c, title, w in [
            ("enabled", "Active", 70),
            ("name", "Rule Name", 250),
            ("trigger", "Input Trigger", 260),
            ("target", "Output Button", 220),
            ("suppress", "Suppress Src", 95),
            ("hits", "Hits", 70),
        ]:
            self.tree.heading(c, text=title)
            self.tree.column(c, width=w, anchor="center" if c in ("enabled", "suppress", "hits") else "w")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda _e: self._toggle_rule_from_tree(self.tree))

    def _build_inspector_tab(self) -> None:
        wrap = tk.Frame(self.tab_inspect, bg=BG, padx=6, pady=6)
        wrap.pack(fill="both", expand=True)

        det = tk.Frame(wrap, bg=CARD, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        det.pack(fill="x", pady=(0, 8))
        tk.Label(det, text="HID Button Detector (USB 0x01 & Bluetooth 0x11)", bg=CARD, fg=ACCENT, font=("Segoe UI", 10, "bold")).pack(
            anchor="w"
        )
        det_btns = tk.Frame(det, bg=CARD)
        det_btns.pack(fill="x", pady=6)
        self.btn_detect = tk.Button(
            det_btns,
            text="Detect Extra / Unmapped Button",
            command=self._start_button_detect,
            bg=AMBER,
            fg="#1C1917",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=12,
            pady=5,
        )
        self.btn_detect.pack(side="left")
        self.btn_add_detected = tk.Button(
            det_btns,
            text="Create Rule from Detected",
            command=self._create_rule_from_detected,
            bg=GREEN,
            fg="#052E16",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=12,
            pady=5,
            state="disabled",
        )
        self.btn_add_detected.pack(side="left", padx=8)
        tk.Label(
            det, textvariable=self.v_detect_status, bg=CARD_ALT, fg=FG, wraplength=940, justify="left", padx=10, pady=8
        ).pack(fill="x")

        hbox = tk.Frame(wrap, bg=CARD, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        hbox.pack(fill="both", expand=True)
        hex_hdr = tk.Frame(hbox, bg=CARD)
        hex_hdr.pack(fill="x")
        self.lbl_hex_title = tk.Label(
            hex_hdr, text="Live HID Input Report (Bytes 00..77)", bg=CARD, fg=ACCENT, font=("Segoe UI", 10, "bold")
        )
        self.lbl_hex_title.pack(side="left")
        tk.Button(
            hex_hdr, text="Pin Idle Baseline", command=self._pin_hex_baseline, bg=CARD_ALT, fg=FG, relief="flat", padx=10
        ).pack(side="right")

        hex_grid = tk.Frame(hbox, bg=CARD)
        hex_grid.pack(fill="both", expand=True, pady=(8, 4))
        for i in range(78):
            r, c = divmod(i, 16)
            cell = tk.Frame(hex_grid, bg=CARD_ALT, padx=2, pady=2)
            cell.grid(row=r, column=c, padx=1, pady=2, sticky="nsew")
            tk.Label(cell, text=f"{i:02d}", bg=CARD_ALT, fg=MUTED, font=("Consolas", 7)).pack()
            val_lbl = tk.Label(cell, text="--", bg=CARD_ALT, fg=FG, font=("Consolas", 9, "bold"), width=3)
            val_lbl.pack()
            self._hex_labels.append(val_lbl)
        for c in range(16):
            hex_grid.grid_columnconfigure(c, weight=1)

        tk.Label(
            hbox,
            text="Cyan = changed vs pinned baseline | Dim = dynamic counter / timestamp / IMU / CRC bytes.",
            bg=CARD,
            fg=MUTED,
            font=("Segoe UI", 8),
        ).pack(anchor="w")

    def _build_setup_tab(self) -> None:
        wrap = tk.Frame(self.tab_setup, bg=BG, padx=6, pady=6)
        wrap.pack(fill="both", expand=True)

        guide = tk.Frame(wrap, bg=CARD, padx=12, pady=10, highlightbackground=BORDER, highlightthickness=1)
        guide.pack(fill="x", pady=(0, 8))
        tk.Label(guide, text="Virtual Gamepad & Controller Hiding Setup", bg=CARD, fg=ACCENT, font=("Segoe UI", 10, "bold")).pack(
            anchor="w"
        )
        guide_text = (
            "  • ViGEmBus (Required): Creates the virtual DualShock 4 or Xbox 360 controller (winget install Nefarius.ViGEmBus).\n"
            "  • HidHide (Optional): Hides your physical controller from games while active so games only detect 1 controller.\n"
            "  • Start DS4 Button Remapper before launching games or Steam when using HidHide."
        )
        tk.Label(guide, text=guide_text, bg=CARD, fg=FG, justify="left", anchor="w").pack(fill="x", pady=(4, 6))

        hh_row = tk.Frame(guide, bg=CARD_ALT, padx=10, pady=8)
        hh_row.pack(fill="x")
        tk.Label(hh_row, textvariable=self.v_hidhide_status, bg=CARD_ALT, fg=AMBER, font=("Segoe UI", 9, "bold")).pack(
            side="left"
        )
        tk.Button(
            hh_row, text="Install HidHide (via winget)", command=self._install_hidhide, bg=ACCENT, fg="#08101E", relief="flat", padx=10, font=("Segoe UI", 9, "bold")
        ).pack(side="right")

        bottom = tk.Frame(wrap, bg=BG)
        bottom.pack(fill="both", expand=True)
        bottom.grid_columnconfigure(0, weight=1)
        bottom.grid_columnconfigure(1, weight=1)
        bottom.grid_rowconfigure(0, weight=1)

        fbox = tk.Frame(bottom, bg=CARD, padx=10, pady=10, highlightbackground=BORDER, highlightthickness=1)
        fbox.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        tk.Label(fbox, text="HID Feature Report Probe (0x00..0xFF)", bg=CARD, fg=ACCENT, font=("Segoe UI", 9, "bold")).pack(
            anchor="w"
        )
        fbtns = tk.Frame(fbox, bg=CARD)
        fbtns.pack(fill="x", pady=6)
        tk.Button(fbtns, text="1. Snapshot Idle", command=self._take_feat_snapshot_a, bg=ACCENT, fg="#08101E", relief="flat", padx=8).pack(
            side="left", padx=(0, 4)
        )
        tk.Button(fbtns, text="2. Compare Now", command=self._compare_feat_snapshot, bg=AMBER, fg="#1C1917", relief="flat", padx=8).pack(
            side="left", padx=(0, 8)
        )
        self.v_custom_feat = tk.StringVar(value="A3")
        tk.Entry(fbtns, textvariable=self.v_custom_feat, width=14, bg=CARD_ALT, fg=FG, font=("Consolas", 9)).pack(
            side="left", padx=4
        )
        tk.Button(fbtns, text="Get", command=self._get_single_feat, bg=CARD_ALT, fg=FG, relief="flat", padx=6).pack(
            side="left", padx=2
        )
        tk.Button(fbtns, text="Set", command=self._set_single_feat, bg=CARD_ALT, fg=FG, relief="flat", padx=6).pack(
            side="left", padx=2
        )
        self.txt_probe = tk.Text(fbox, bg=CARD_ALT, fg=FG, font=("Consolas", 8), wrap="none", relief="flat")
        self.txt_probe.pack(fill="both", expand=True)

        lbox = tk.Frame(bottom, bg=CARD, padx=10, pady=10, highlightbackground=BORDER, highlightthickness=1)
        lbox.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        tk.Label(lbox, text="Diagnostics Log", bg=CARD, fg=ACCENT, font=("Segoe UI", 9, "bold")).pack(anchor="w")
        self.txt_log = tk.Text(lbox, bg=CARD_ALT, fg=FG, font=("Consolas", 8), relief="flat")
        self.txt_log.pack(fill="both", expand=True, pady=(6, 0))

    # ------------------------------------------------------------------
    # Device connection & packet loop
    # ------------------------------------------------------------------
    def _refresh_devices(self, auto_connect: bool = False) -> None:
        all_devs = enumerate_hid_devices(only_gamepads=False)
        gamepads = [d for d in all_devs if d.usage_page == 0x0001 and d.usage in (0x0004, 0x0005)]
        self.devices = gamepads if gamepads else all_devs
        labels = [d.label for d in self.devices]
        self.cb_devices["values"] = labels
        if labels:
            self.cb_devices.current(0)
            if auto_connect and (self.conn is None or not self.conn.is_open):
                self._connect_selected()
        else:
            self.v_device.set("")
            self.v_conn_status.set("No physical gamepad found")
            self.lbl_conn.configure(fg=AMBER)

    def _toggle_connect(self) -> None:
        if self.conn and self.conn.is_open:
            self._disconnect()
        else:
            self._connect_selected()

    def _connect_selected(self) -> None:
        idx = self.cb_devices.current()
        if idx < 0 or idx >= len(self.devices):
            messagebox.showwarning("No Device", "No HID gamepad selected.")
            return
        self._disconnect()
        dev = self.devices[idx]
        conn = DS4HidConnection(dev)
        conn.on_report = self._on_hid_report
        conn.on_error = lambda err: self._enqueue_log(f"ERROR: {err}")
        try:
            conn.open()
        except OSError as exc:
            messagebox.showerror("Connection Failed", str(exc))
            self._enqueue_log(f"Failed to open {dev.label}: {exc}")
            return
        self.conn = conn
        self.v_conn_status.set(f"Connected • {dev.transport} (VID:{dev.vid:04X} PID:{dev.pid:04X})")
        self.lbl_conn.configure(fg=GREEN)
        self.btn_connect.configure(text="Disconnect", bg=RED, fg=FG)
        self._enqueue_log(f"Connected to {dev.label}")

    def _disconnect(self) -> None:
        if self.conn:
            self.conn.close()
            self.conn = None
        self.v_conn_status.set("Disconnected")
        self.lbl_conn.configure(fg=AMBER)
        self.v_hz.set("0.0 Hz")
        self.v_battery.set("Battery: --")
        self.btn_connect.configure(text="Connect", bg=ACCENT, fg="#08101E")

    def _on_hid_report(self, raw: bytes, _ts: float) -> None:
        self._latest_raw = raw
        self.detector.feed(raw)
        st = parse_ds4_report(raw)
        if st is not None:
            self._latest_state = st
            self.runtime.process_report(raw, st)

    def _test_rumble_led(self) -> None:
        if not self.conn or not self.conn.is_open:
            messagebox.showinfo("Not Connected", "Connect to the controller first.")
            return

        def pulse() -> None:
            if not self.conn:
                return
            self._enqueue_log(f"Sending {self.conn.info.transport} rumble + LED pulse...")
            self.conn.send_output_report(small_motor=180, large_motor=120, r=0, g=255, b=80)
            time.sleep(0.35)
            if self.conn and self.conn.is_open:
                self.conn.send_output_report(small_motor=0, large_motor=0, r=0, g=110, b=255)

        threading.Thread(target=pulse, daemon=True).start()

    def _on_vmode_changed(self) -> None:
        save_config(self.rules, self.v_vpad_mode.get())
        if self.runtime.active:
            self._toggle_virtual_pad(silent=True)
            self._toggle_virtual_pad(silent=True)

    def _toggle_virtual_pad(self, silent: bool = False) -> None:
        if self.runtime.active:
            self.runtime.stop_virtual()
            if find_hidhide_cli() is not None:
                _ok, msg = uncloak_physical_device(self.conn.info.path if self.conn else None)
                self._enqueue_log(msg)
            self.v_vpad_status.set("Virtual Gamepad: Stopped")
            self.btn_vpad.configure(text="Start Virtual Gamepad", bg=GREEN, fg="#052E16")
        else:
            mode = self.v_vpad_mode.get()
            try:
                self.runtime.start_virtual(mode=mode)
            except Exception as exc:
                self._enqueue_log(f"ViGEmBus error: {exc}")
                self.v_vpad_status.set("ViGEmBus Not Installed / Error")
                if not silent:
                    messagebox.showerror(
                        "ViGEmBus Error",
                        f"Failed to start virtual {mode} gamepad:\n{exc}\n\n"
                        "Install ViGEmBus on this PC (winget install Nefarius.ViGEmBus).",
                    )
                return
            self.v_vpad_status.set(f"Virtual {mode} Active")
            self.btn_vpad.configure(text="Stop Virtual Gamepad", bg=RED, fg=FG)
            self._apply_hidhide_state()

    def _on_hide_toggle(self) -> None:
        if self.runtime.active:
            self._apply_hidhide_state()

    def _apply_hidhide_state(self) -> None:
        if self.v_hide_physical.get():
            if not self.conn:
                return
            ok, msg = cloak_physical_device(self.conn.info.path)
            self._enqueue_log(msg)
            self.v_hidhide_status.set("HidHide: Active (Original Hidden)" if ok else f"HidHide: {msg}")
        else:
            if find_hidhide_cli() is not None:
                _ok, msg = uncloak_physical_device(self.conn.info.path if self.conn else None)
                self._enqueue_log(msg)
                self.v_hidhide_status.set("HidHide: Installed (Off)")

    def _install_hidhide(self) -> None:
        if find_hidhide_cli() is not None:
            messagebox.showinfo("HidHide Installed", "HidHide is already installed on this PC!")
            return
        cmd = (
            "winget install -e --id Nefarius.HidHide --accept-source-agreements --accept-package-agreements "
            "& echo. & echo Reboot Windows once after installation."
        )
        subprocess.Popen(["cmd.exe", "/c", "start", "", "cmd", "/k", cmd])
        self._enqueue_log("Launched HidHide installer (accept UAC prompt, then reboot Windows once).")

    # ------------------------------------------------------------------
    # Button Detector
    # ------------------------------------------------------------------
    def _start_button_detect(self) -> None:
        if not self.conn or not self.conn.is_open:
            messagebox.showinfo("Not Connected", "Connect to your controller first.")
            return
        self.btn_detect.configure(state="disabled")
        self.btn_add_detected.configure(state="disabled")
        self._last_capture_raw_hit = None
        self.v_detect_status.set("Step 1/2: Hands OFF the controller for 0.8s (learning idle baseline)...")
        self.detector.start_baseline()
        self.after(800, self._detect_step2)

    def _detect_step2(self) -> None:
        n = self.detector.finish_baseline_and_wait()
        self.v_detect_status.set(
            f"Step 2/2 ({n} idle pkts learned): NOW PRESS & HOLD the target button for 2.5s!"
        )
        self.after(2500, self._detect_finish)

    def _detect_finish(self) -> None:
        res: CaptureResult = self.detector.finish()
        self.btn_detect.configure(state="normal")
        lines = [f"Scan complete ({res.baseline_packets} idle pkts, {res.capture_packets} capture pkts):"]
        if res.raw_bit_changes:
            first = res.raw_bit_changes[0]
            self._last_capture_raw_hit = (first[0], first[1])
            self.btn_add_detected.configure(state="normal")
            for bidx, mask, base_v, act_v in res.raw_bit_changes:
                lines.append(f"  • RAW HID BIT FOUND: byte[{bidx}] mask=0x{mask:02X} (idle 0x{base_v:02X} -> pressed 0x{act_v:02X})")
        if res.standard_buttons_seen:
            lines.append("  • Standard DS4 button(s) triggered: " + ", ".join(res.standard_buttons_seen))
        if res.analog_changes:
            lines.append("  • Analog axis change: " + ", ".join(res.analog_changes))
        if res.other_report_ids:
            lines.append("  • Alternate Report ID(s): " + ", ".join(f"0x{x:02X}" for x in res.other_report_ids))
        if not (res.raw_bit_changes or res.standard_buttons_seen or res.analog_changes or res.other_report_ids):
            lines.append("  • No HID change detected during capture window.")
        msg = "\n".join(lines)
        self.v_detect_status.set(msg)
        self._enqueue_log(msg.replace("\n", " | "))

    def _create_rule_from_detected(self) -> None:
        if not self._last_capture_raw_hit:
            return
        dlg = RuleEditorDialog(self, prefill_raw=self._last_capture_raw_hit)
        self.wait_window(dlg)
        if dlg.result:
            self.rules.append(dlg.result)
            self._apply_and_refresh_rules()

    def _pin_hex_baseline(self) -> None:
        if self._latest_raw:
            self._baseline_hex_ref = self._latest_raw
            self._enqueue_log("Pinned current HID report as hex diff baseline.")

    # ------------------------------------------------------------------
    # Rules management
    # ------------------------------------------------------------------
    def _refresh_rules_views(self) -> None:
        for tree in (self.tree, self.dash_tree):
            for iid in tree.get_children():
                tree.delete(iid)
        for r in self.rules:
            hits = self.runtime.rule_hits.get(r.id, 0)
            active_txt = "ON" if r.enabled else "off"
            self.tree.insert(
                "",
                "end",
                iid=r.id,
                values=(active_txt, r.name, r.trigger_summary(), r.target_summary(), "Yes" if r.suppress_source else "No", hits),
            )
            self.dash_tree.insert(
                "",
                "end",
                iid=r.id,
                values=(active_txt, r.name, r.trigger_summary(), r.target_summary(), hits),
            )

    def _apply_and_refresh_rules(self) -> None:
        self.runtime.set_rules(self.rules)
        save_config(self.rules, self.v_vpad_mode.get())
        self._refresh_rules_views()

    def _selected_rule_index(self, tree: Optional[ttk.Treeview] = None) -> Optional[int]:
        t = tree or self.tree
        sel = t.selection()
        if not sel:
            return None
        rid = sel[0]
        for i, r in enumerate(self.rules):
            if r.id == rid:
                return i
        return None

    def _new_rule(self) -> None:
        dlg = RuleEditorDialog(self)
        self.wait_window(dlg)
        if dlg.result:
            self.rules.append(dlg.result)
            self._apply_and_refresh_rules()

    def _edit_rule(self) -> None:
        idx = self._selected_rule_index(self.tree)
        if idx is None:
            return
        dlg = RuleEditorDialog(self, rule=self.rules[idx])
        self.wait_window(dlg)
        if dlg.result:
            self.rules[idx] = dlg.result
            self._apply_and_refresh_rules()

    def _toggle_rule_from_tree(self, tree: ttk.Treeview) -> None:
        idx = self._selected_rule_index(tree)
        if idx is None:
            return
        self.rules[idx].enabled = not self.rules[idx].enabled
        self._apply_and_refresh_rules()

    def _delete_rule(self) -> None:
        idx = self._selected_rule_index(self.tree)
        if idx is None:
            return
        del self.rules[idx]
        self._apply_and_refresh_rules()

    def _save_rules(self) -> None:
        save_config(self.rules, self.v_vpad_mode.get())
        self._enqueue_log("Saved config.json.")

    # ------------------------------------------------------------------
    # Feature report probe
    # ------------------------------------------------------------------
    def _take_feat_snapshot_a(self) -> None:
        if not self.conn or not self.conn.is_open:
            messagebox.showinfo("Not Connected", "Connect to the controller first.")
            return
        self._set_probe_text("Scanning Feature Reports 0x00..0xFF...")

        def run() -> None:
            assert self.conn is not None
            snap = self.conn.scan_all_feature_reports()
            self._feat_snapshot_a = snap
            lines = [f"Snapshot A captured ({len(snap)} readable feature reports):"]
            for rid, data in sorted(snap.items()):
                if any(data[1:]):
                    lines.append(f"  0x{rid:02X}: {data[:32].hex(' ')}")
            lines.append("Now perform action on controller and click '2. Compare Now'.")
            self.after(0, lambda: self._set_probe_text("\n".join(lines)))

        threading.Thread(target=run, daemon=True).start()

    def _compare_feat_snapshot(self) -> None:
        if not self.conn or not self.conn.is_open or self._feat_snapshot_a is None:
            return

        def run() -> None:
            assert self.conn is not None
            snap_b = self.conn.scan_all_feature_reports()
            snap_a = self._feat_snapshot_a or {}
            diffs: list[str] = []
            for rid in sorted(set(snap_a) | set(snap_b)):
                a, b = snap_a.get(rid), snap_b.get(rid)
                if a != b:
                    diffs.append(f"CHANGED 0x{rid:02X}:\n  A: {a.hex(' ') if a else '-'}\n  B: {b.hex(' ') if b else '-'}")
            if not diffs:
                diffs.append("No differences across Feature Reports 0x00..0xFF.")
            self.after(0, lambda: self._set_probe_text("\n".join(diffs)))

        threading.Thread(target=run, daemon=True).start()

    def _get_single_feat(self) -> None:
        if not self.conn or not self.conn.is_open:
            return
        parts = self.v_custom_feat.get().strip().split()
        if not parts:
            return
        try:
            rid = int(parts[0], 16)
        except ValueError:
            return
        data = self.conn.get_feature_report(rid)
        self._set_probe_text(f"GetFeature(0x{rid:02X}) ->\n{data.hex(' ')}" if data else f"GetFeature(0x{rid:02X}) failed.")

    def _set_single_feat(self) -> None:
        if not self.conn or not self.conn.is_open:
            return
        try:
            raw = bytes(int(x, 16) for x in self.v_custom_feat.get().strip().split())
        except ValueError:
            messagebox.showerror("Invalid Hex", "Enter space-separated hex bytes like: A3 01 00")
            return
        ok = self.conn.set_feature_report(raw)
        self._set_probe_text(f"SetFeature({raw.hex(' ')}) -> {'OK' if ok else 'FAILED'}")

    def _set_probe_text(self, text: str) -> None:
        self.txt_probe.delete("1.0", "end")
        self.txt_probe.insert("end", text)

    # ------------------------------------------------------------------
    # Dirty-checked periodic UI refresh (~30 FPS)
    # ------------------------------------------------------------------
    def _ui_tick(self) -> None:
        while not self._log_queue.empty():
            line = self._log_queue.get_nowait()
            self.txt_log.insert("end", line + "\n")
            self.txt_log.see("end")

        if self.conn and self.conn.is_open:
            self.v_hz.set(f"{self.conn.hz:5.1f} Hz")

        st = self._latest_state
        raw = self._latest_raw
        if st is not None:
            for bname, lbl in self._btn_badges.items():
                style = (ACCENT, "#08101E") if bname in st.buttons else (CARD_ALT, MUTED)
                if self._prev_btn_style.get(bname) != style:
                    self._prev_btn_style[bname] = style
                    lbl.configure(bg=style[0], fg=style[1])

            eff = (set(st.buttons) - self.runtime.suppressed_buttons) | self.runtime.injected_buttons
            for bname, lbl in self._vout_badges.items():
                if bname in self.runtime.injected_buttons:
                    style = (GREEN, "#052E16")
                elif bname in eff:
                    style = (BLUE_OUT, FG)
                else:
                    style = (CARD_ALT, MUTED)
                if self._prev_vout_style.get(bname) != style:
                    self._prev_vout_style[bname] = style
                    lbl.configure(bg=style[0], fg=style[1])

            dpad_txt = DPAD_LABELS.get(st.dpad, str(st.dpad))
            axes_txt = f"LX:{st.lx:3d} LY:{st.ly:3d}  RX:{st.rx:3d} RY:{st.ry:3d}  |  DPAD: {dpad_txt}"
            if axes_txt != self._prev_axes_txt:
                self._prev_axes_txt = axes_txt
                self.lbl_axes.configure(text=axes_txt)

            self.pb_l2["value"] = st.l2_analog
            self.pb_r2["value"] = st.r2_analog

            pct = min(100, st.battery_level * 10)
            bat_txt = f"Battery: {pct}% ({'USB' if st.cable_connected else 'Wireless'})"
            if bat_txt != self._prev_bat_txt:
                self._prev_bat_txt = bat_txt
                self.v_battery.set(bat_txt)

        if raw is not None and self.nb.index(self.nb.select()) == 2:
            rid = raw[0]
            off = 2 if rid == 0x11 else 0
            show_len = 78 if rid == 0x11 else 64
            ref = self._baseline_hex_ref
            for i in range(78):
                lbl = self._hex_labels[i]
                if i >= show_len or i >= len(raw):
                    state_t = ("--", CARD_ALT, "#475569")
                else:
                    val = raw[i]
                    is_noise = (i == 7 + off) or (10 + off <= i <= 24 + off) or (rid == 0x11 and i >= 74)
                    if ref is not None and i < len(ref) and val != ref[i] and not is_noise:
                        state_t = (f"{val:02X}", ACCENT, "#08101E")
                    elif is_noise:
                        state_t = (f"{val:02X}", CARD_ALT, "#64748B")
                    else:
                        state_t = (f"{val:02X}", CARD_ALT, FG)
                if self._prev_hex_state[i] != state_t:
                    self._prev_hex_state[i] = state_t
                    lbl.configure(text=state_t[0], bg=state_t[1], fg=state_t[2])

        for r in self.rules:
            hits = str(self.runtime.rule_hits.get(r.id, 0))
            for tree in (self.tree, self.dash_tree):
                if tree.exists(r.id) and str(tree.set(r.id, "hits")) != hits:
                    tree.set(r.id, "hits", hits)

        self.after(33, self._ui_tick)

    def _on_close(self) -> None:
        save_config(self.rules, self.v_vpad_mode.get())
        if find_hidhide_cli() is not None:
            uncloak_physical_device(self.conn.info.path if self.conn else None)
        self.runtime.stop_virtual()
        self._disconnect()
        self.destroy()


if __name__ == "__main__":
    auto_v = getattr(sys, "frozen", False) or ("--start-virtual" in sys.argv)
    app = DS4RemapperApp(auto_start_virtual=auto_v)
    app.mainloop()
