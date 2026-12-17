"""
Button remap engine, raw HID button detector, and ViGEmBus virtual gamepad
bridge (DualShock 4 & Xbox 360) for DS4-compatible controllers.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Optional

import vgamepad as vg

from ds4_hid import DS4_BUTTON_NAMES, DS4State, parse_ds4_report


def get_config_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().with_name("config.json")
    return Path(__file__).with_name("config.json")


CONFIG_PATH = get_config_path()

# Bitmasks inside DS4 wButtons (raw[5] | (raw[6] << 8)) and bSpecial (raw[7] & 0x03)
BUTTON_TO_WBUTTONS_MASK = {
    "SQUARE": 0x0010,
    "CROSS": 0x0020,
    "CIRCLE": 0x0040,
    "TRIANGLE": 0x0080,
    "L1": 0x0100,
    "R1": 0x0200,
    "L2": 0x0400,
    "R2": 0x0800,
    "SHARE": 0x1000,
    "OPTIONS": 0x2000,
    "L3": 0x4000,
    "R3": 0x8000,
}

BUTTON_TO_SPECIAL_MASK = {
    "PS": 0x01,
    "TOUCHPAD": 0x02,
}

ALL_TARGET_BUTTONS = list(DS4_BUTTON_NAMES) + [
    "DPAD_UP",
    "DPAD_DOWN",
    "DPAD_LEFT",
    "DPAD_RIGHT",
]

DS4_TO_XUSB = {
    "SQUARE": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
    "CROSS": vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
    "CIRCLE": vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
    "TRIANGLE": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
    "L1": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER,
    "R1": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
    "SHARE": vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK,
    "OPTIONS": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
    "L3": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB,
    "R3": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_THUMB,
    "PS": vg.XUSB_BUTTON.XUSB_GAMEPAD_GUIDE,
    "DPAD_UP": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP,
    "DPAD_DOWN": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN,
    "DPAD_LEFT": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
    "DPAD_RIGHT": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
}

DPAD_NAME_TO_CODE = {
    "DPAD_UP": 0,
    "DPAD_RIGHT": 2,
    "DPAD_DOWN": 4,
    "DPAD_LEFT": 6,
}


@dataclass
class RemapRule:
    id: str
    name: str
    enabled: bool = True
    trigger_type: str = "button"  # "raw_bit" | "button" | "combo"
    trigger_byte: int = 0
    trigger_mask: int = 0
    trigger_invert: bool = False
    trigger_buttons: list[str] = field(default_factory=list)
    target_buttons: list[str] = field(default_factory=lambda: ["R1"])
    suppress_source: bool = True
    hold_extend_ms: int = 0
    combo_window_ms: int = 0

    def trigger_summary(self) -> str:
        if self.trigger_type == "raw_bit":
            inv = " (active-low)" if self.trigger_invert else ""
            return f"RAW byte[{self.trigger_byte}] & 0x{self.trigger_mask:02X}{inv}"
        if self.trigger_type == "combo":
            return " + ".join(self.trigger_buttons) if self.trigger_buttons else "(empty combo)"
        if self.trigger_buttons:
            return self.trigger_buttons[0]
        return "(none)"

    def target_summary(self) -> str:
        return " + ".join(self.target_buttons) if self.target_buttons else "(none)"

    def is_triggered(self, raw: bytes, state: DS4State) -> bool:
        if self.trigger_type == "raw_bit":
            if self.trigger_byte < 0 or self.trigger_byte >= len(raw) or self.trigger_mask == 0:
                return False
            matched = (raw[self.trigger_byte] & self.trigger_mask) == self.trigger_mask
            return (not matched) if self.trigger_invert else matched
        if self.trigger_type == "button":
            return bool(self.trigger_buttons) and (self.trigger_buttons[0] in state.buttons)
        if self.trigger_type == "combo":
            return bool(self.trigger_buttons) and all(b in state.buttons for b in self.trigger_buttons)
        return False


def default_rules() -> list[RemapRule]:
    return []


def save_config(rules: list[RemapRule], virtual_mode: str = "DS4", path: Optional[Path] = None) -> None:
    target = path or get_config_path()
    payload = {
        "virtual_mode": virtual_mode,
        "rules": [asdict(r) for r in rules],
    }
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def load_config(path: Optional[Path] = None) -> tuple[list[RemapRule], str]:
    target = path or get_config_path()
    if not target.exists():
        return default_rules(), "DS4"
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        mode = data.get("virtual_mode", "DS4")
        if mode not in ("DS4", "X360"):
            mode = "DS4"
        rules: list[RemapRule] = []
        valid_fields = {f for f in RemapRule.__dataclass_fields__}
        for item in data.get("rules", []):
            filtered = {k: v for k, v in item.items() if k in valid_fields}
            rules.append(RemapRule(**filtered))
        return rules, mode
    except Exception:
        return default_rules(), "DS4"


@dataclass
class CaptureResult:
    baseline_packets: int
    capture_packets: int
    raw_bit_changes: list[tuple[int, int, int, int]]  # (byte_idx, mask, base_val, active_val)
    standard_buttons_seen: list[str]
    analog_changes: list[str]
    other_report_ids: list[int]


class RawButtonDetector:
    """
    Two-phase detector to discover whether extra/unmapped controller buttons
    emit raw HID bits, standard buttons, or alternate report IDs.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.phase = "idle"  # "idle" | "baseline" | "waiting" | "done"
        self.baseline_raws: list[bytes] = []
        self.baseline_ref: Optional[bytes] = None
        self.noise_mask: list[int] = [0] * 80
        self._base_rid: int = 0x01
        self._base_offset: int = 0
        self.capture_count = 0
        self.raw_hits: dict[tuple[int, int], tuple[int, int]] = {}
        self.buttons_seen: set[str] = set()
        self.analog_seen: set[str] = set()
        self.other_rids: set[int] = set()
        self._base_buttons: frozenset[str] = frozenset()

    def start_baseline(self) -> None:
        with self._lock:
            self.phase = "baseline"
            self.baseline_raws.clear()
            self.baseline_ref = None
            self.noise_mask = [0] * 80
            self._base_rid = 0x01
            self._base_offset = 0
            self.capture_count = 0
            self.raw_hits.clear()
            self.buttons_seen.clear()
            self.analog_seen.clear()
            self.other_rids.clear()

    def finish_baseline_and_wait(self) -> int:
        with self._lock:
            n = len(self.baseline_raws)
            if n > 0:
                ref = self.baseline_raws[0]
                self.baseline_ref = ref
                rid = ref[0]
                off = 2 if rid == 0x11 else 0
                self._base_rid = rid
                self._base_offset = off
                limit = min(len(ref), 78 if rid == 0x11 else 64)
                mask = [0] * max(80, limit)
                for pkt in self.baseline_raws[1:]:
                    for i in range(min(limit, len(pkt))):
                        mask[i] |= ref[i] ^ pkt[i]
                mask[7 + off] |= 0xFC
                for idx in range(10 + off, 25 + off):
                    if idx < len(mask):
                        mask[idx] = 0xFF
                if rid == 0x11:
                    for idx in range(74, 78):
                        if idx < len(mask):
                            mask[idx] = 0xFF
                self.noise_mask = mask
                st = parse_ds4_report(ref)
                self._base_buttons = st.buttons if st else frozenset()
            self.phase = "waiting"
            return n

    def feed(self, raw: bytes) -> None:
        with self._lock:
            if self.phase == "baseline":
                if raw and raw[0] in (0x01, 0x11):
                    self.baseline_raws.append(raw)
                return
            if self.phase != "waiting":
                return

            self.capture_count += 1
            if not raw:
                return
            if raw[0] != self._base_rid:
                self.other_rids.add(raw[0])
                return

            ref = self.baseline_ref
            if ref is None:
                return
            off = self._base_offset

            st = parse_ds4_report(raw)
            if st is not None:
                for btn in st.buttons - self._base_buttons:
                    self.buttons_seen.add(btn)
                if st.l2_analog > 20 and ref[8 + off] <= 10:
                    self.analog_seen.add(f"L2_ANALOG({st.l2_analog})")
                if st.r2_analog > 20 and ref[9 + off] <= 10:
                    self.analog_seen.add(f"R2_ANALOG({st.r2_analog})")

            limit = min(len(ref), len(raw), 78 if self._base_rid == 0x11 else 64)
            stick_bytes = {1 + off, 2 + off, 3 + off, 4 + off, 8 + off, 9 + off}
            for i in range(limit):
                if i in stick_bytes:
                    if abs(raw[i] - ref[i]) > 25 and i in (1 + off, 2 + off, 3 + off, 4 + off):
                        axis = {1 + off: "LX", 2 + off: "LY", 3 + off: "RX", 4 + off: "RY"}[i]
                        self.analog_seen.add(f"{axis}({raw[i]})")
                    continue
                diff = (raw[i] ^ ref[i]) & (~self.noise_mask[i] & 0xFF)
                if diff:
                    for bit in range(8):
                        bmask = 1 << bit
                        if diff & bmask:
                            is_std = (
                                (i == 5 + off)
                                or (i == 6 + off)
                                or (i == 7 + off and bit in (0, 1))
                            )
                            if not is_std:
                                self.raw_hits[(i, bmask)] = (ref[i], raw[i])

    def finish(self) -> CaptureResult:
        with self._lock:
            self.phase = "done"
            raw_changes = [
                (bidx, mask, vals[0], vals[1])
                for (bidx, mask), vals in sorted(self.raw_hits.items())
            ]
            return CaptureResult(
                baseline_packets=len(self.baseline_raws),
                capture_packets=self.capture_count,
                raw_bit_changes=raw_changes,
                standard_buttons_seen=sorted(self.buttons_seen),
                analog_changes=sorted(self.analog_seen),
                other_report_ids=sorted(self.other_rids),
            )


class RemapRuntime:
    """Evaluates remap rules on incoming DS4 reports and drives a ViGEmBus virtual controller."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.rules: list[RemapRule] = []
        self.virtual_mode: str = "DS4"  # "DS4" | "X360"
        self.gamepad: Optional[Any] = None
        self.active = False

        self.rule_hits: dict[str, int] = {}
        self._prev_triggered: dict[str, bool] = {}
        self._hold_until: dict[str, float] = {}
        self._combo_seen_at: dict[str, dict[str, float]] = {}
        self.injected_buttons: set[str] = set()
        self.suppressed_buttons: set[str] = set()

        self.on_log: Optional[Callable[[str], None]] = None
        self.on_rumble: Optional[Callable[[int, int, int, int, int], None]] = None
        self._last_rumble_send = 0.0

    def set_rules(self, rules: list[RemapRule]) -> None:
        with self._lock:
            self.rules = list(rules)

    def start_virtual(self, mode: str = "DS4") -> None:
        self.stop_virtual()
        with self._lock:
            self.virtual_mode = mode
            if mode == "X360":
                gp = vg.VX360Gamepad()
                gp.register_notification(self._on_x360_notify)
            else:
                gp = vg.VDS4Gamepad()
                gp.register_notification(self._on_ds4_notify)
            self.gamepad = gp
            self.active = True
        self._log(f"Virtual {mode} controller connected via ViGEmBus.")

    def stop_virtual(self) -> None:
        with self._lock:
            gp = self.gamepad
            self.gamepad = None
            self.active = False
            self._prev_triggered.clear()
            self._hold_until.clear()
            self._combo_seen_at.clear()
            self.injected_buttons.clear()
            self.suppressed_buttons.clear()
        if gp is not None:
            try:
                gp.unregister_notification()
            except Exception:
                pass
            try:
                del gp
            except Exception:
                pass
            self._log("Virtual controller disconnected.")

    def _log(self, msg: str) -> None:
        if self.on_log:
            self.on_log(msg)

    def _on_ds4_notify(self, client, target, large_motor, small_motor, lightbar_color, user_data) -> None:
        if self.on_rumble:
            now = time.perf_counter()
            if now - self._last_rumble_send >= 0.03:
                self._last_rumble_send = now
                self.on_rumble(
                    int(small_motor),
                    int(large_motor),
                    int(lightbar_color.Red),
                    int(lightbar_color.Green),
                    int(lightbar_color.Blue),
                )

    def _on_x360_notify(self, client, target, large_motor, small_motor, led_number, user_data) -> None:
        if self.on_rumble:
            now = time.perf_counter()
            if now - self._last_rumble_send >= 0.03:
                self._last_rumble_send = now
                self.on_rumble(int(small_motor), int(large_motor), 0, 128, 255)

    def process_report(self, raw: bytes, state: DS4State) -> None:
        with self._lock:
            gp = self.gamepad
            mode = self.virtual_mode
            rules = list(self.rules)

            held_inject: set[str] = set()
            suppress: set[str] = set()
            now = time.perf_counter()

            for rule in rules:
                if not rule.enabled:
                    self._prev_triggered[rule.id] = False
                    self._hold_until.pop(rule.id, None)
                    self._combo_seen_at.pop(rule.id, None)
                    continue
                trig = rule.is_triggered(raw, state)
                if (
                    not trig
                    and rule.trigger_type == "combo"
                    and rule.combo_window_ms > 0
                    and rule.trigger_buttons
                ):
                    seen = self._combo_seen_at.setdefault(rule.id, {})
                    win_s = rule.combo_window_ms / 1000.0
                    for b in rule.trigger_buttons:
                        if b in state.buttons:
                            seen[b] = now
                    if all((now - seen.get(b, -1e9)) <= win_s for b in rule.trigger_buttons) and any(
                        b in state.buttons for b in rule.trigger_buttons
                    ):
                        trig = True

                was = self._prev_triggered.get(rule.id, False)
                self._prev_triggered[rule.id] = trig

                if trig:
                    if not was:
                        self.rule_hits[rule.id] = self.rule_hits.get(rule.id, 0) + 1
                    held_inject.update(rule.target_buttons)
                    if rule.hold_extend_ms > 0:
                        self._hold_until[rule.id] = now + (rule.hold_extend_ms / 1000.0)
                    if rule.suppress_source and rule.trigger_type in ("button", "combo"):
                        suppress.update(rule.trigger_buttons)
                elif rule.hold_extend_ms > 0:
                    until = self._hold_until.get(rule.id, 0.0)
                    if now < until:
                        held_inject.update(rule.target_buttons)

            self.injected_buttons = held_inject
            self.suppressed_buttons = suppress

            if gp is None or not self.active:
                return

            effective_buttons = (set(state.buttons) - suppress) | held_inject

            if mode == "DS4":
                self._push_ds4(gp, raw, state, effective_buttons)
            else:
                self._push_x360(gp, state, effective_buttons)

    def _push_ds4(self, gp: vg.VDS4Gamepad, raw: bytes, state: DS4State, effective_buttons: set[str]) -> None:
        rep = gp.extended_report.Report
        rep.bThumbLX = state.lx
        rep.bThumbLY = state.ly
        rep.bThumbRX = state.rx
        rep.bThumbRY = state.ry

        dpad = state.dpad
        for dname, dcode in DPAD_NAME_TO_CODE.items():
            if dname in effective_buttons:
                dpad = dcode
                break

        w_btn = dpad & 0x0F
        for bname, mask in BUTTON_TO_WBUTTONS_MASK.items():
            if bname in effective_buttons:
                w_btn |= mask

        b_spec = (state.counter << 2) & 0xFC
        for bname, mask in BUTTON_TO_SPECIAL_MASK.items():
            if bname in effective_buttons:
                b_spec |= mask

        rep.wButtons = w_btn
        rep.bSpecial = b_spec

        # Ensure analog trigger value when digital L2/R2 is remapped
        rep.bTriggerL = 255 if ("L2" in effective_buttons and state.l2_analog < 200) else state.l2_analog
        rep.bTriggerR = 255 if ("R2" in effective_buttons and state.r2_analog < 200) else state.r2_analog

        rep.wTimestamp = state.timestamp
        rep.bBatteryLvl = state.temp
        rep.wGyroX, rep.wGyroY, rep.wGyroZ = state.gyro
        rep.wAccelX, rep.wAccelY, rep.wAccelZ = state.accel
        rep.bBatteryLvlSpecial = state.battery_raw

        off = state.payload_offset
        if len(raw) >= 43 + off:
            rep.bTouchPacketsN = 1 if state.touch_packets > 0 else 0
            touch = rep.sCurrentTouch
            touch.bPacketCounter = raw[34 + off]
            touch.bIsUpTrackingNum1 = raw[35 + off]
            touch.bTouchData1[0] = raw[36 + off]
            touch.bTouchData1[1] = raw[37 + off]
            touch.bTouchData1[2] = raw[38 + off]
            touch.bIsUpTrackingNum2 = raw[39 + off]
            touch.bTouchData2[0] = raw[40 + off]
            touch.bTouchData2[1] = raw[41 + off]
            touch.bTouchData2[2] = raw[42 + off]

        gp.update_from_extended_report(gp.extended_report)

    def _push_x360(self, gp: vg.VX360Gamepad, state: DS4State, effective_buttons: set[str]) -> None:
        gp.reset()
        lx = max(-32768, min(32767, (state.lx - 128) * 256))
        ly = max(-32768, min(32767, -(state.ly - 128) * 256))
        rx = max(-32768, min(32767, (state.rx - 128) * 256))
        ry = max(-32768, min(32767, -(state.ry - 128) * 256))
        gp.left_joystick(x_value=lx, y_value=ly)
        gp.right_joystick(x_value=rx, y_value=ry)

        lt = 255 if ("L2" in effective_buttons and state.l2_analog < 200) else state.l2_analog
        rt = 255 if ("R2" in effective_buttons and state.r2_analog < 200) else state.r2_analog
        gp.left_trigger(value=lt)
        gp.right_trigger(value=rt)

        hat = state.dpad
        if hat in (7, 0, 1):
            gp.press_button(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP)
        if hat in (1, 2, 3):
            gp.press_button(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT)
        if hat in (3, 4, 5):
            gp.press_button(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN)
        if hat in (5, 6, 7):
            gp.press_button(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT)

        for bname in effective_buttons:
            xbtn = DS4_TO_XUSB.get(bname)
            if xbtn is not None:
                gp.press_button(xbtn)

        gp.update()
