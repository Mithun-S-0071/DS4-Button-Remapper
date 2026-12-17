"""
Direct Windows HID reader, feature-report prober, and output-report sender
for DualShock 4 / replica controllers over both USB (0x01) and Bluetooth (0x11).

Uses only Python standard library ctypes + Windows setupapi/hid/kernel32/cfgmgr32 DLLs.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from dataclasses import dataclass
import threading
import time
from typing import Callable, Optional
import zlib


# Windows API setup
setupapi = ctypes.windll.setupapi
hid = ctypes.windll.hid
kernel32 = ctypes.windll.kernel32
cfgmgr32 = ctypes.windll.cfgmgr32

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
DIGCF_PRESENT = 0x00000002
DIGCF_DEVICEINTERFACE = 0x00000010

SONY_VID = 0x054C
DS4_PIDS = {0x09CC, 0x05C4, 0x0BA0}


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("InterfaceClassGuid", GUID),
        ("Flags", wt.DWORD),
        ("Reserved", ctypes.POINTER(ctypes.c_ulong)),
    ]


class HIDD_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Size", wt.ULONG),
        ("VendorID", wt.USHORT),
        ("ProductID", wt.USHORT),
        ("VersionNumber", wt.USHORT),
    ]


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", wt.USHORT),
        ("UsagePage", wt.USHORT),
        ("InputReportByteLength", wt.USHORT),
        ("OutputReportByteLength", wt.USHORT),
        ("FeatureReportByteLength", wt.USHORT),
        ("Reserved", wt.USHORT * 17),
        ("NumberLinkCollectionNodes", wt.USHORT),
        ("NumberInputButtonCaps", wt.USHORT),
        ("NumberInputValueCaps", wt.USHORT),
        ("NumberInputDataIndices", wt.USHORT),
        ("NumberOutputButtonCaps", wt.USHORT),
        ("NumberOutputValueCaps", wt.USHORT),
        ("NumberOutputDataIndices", wt.USHORT),
        ("NumberFeatureButtonCaps", wt.USHORT),
        ("NumberFeatureValueCaps", wt.USHORT),
        ("NumberFeatureDataIndices", wt.USHORT),
    ]


setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.POINTER(GUID),
    wt.DWORD,
    ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
]
setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
    ctypes.c_void_p,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
    ctypes.c_void_p,
]
setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]

kernel32.CreateFileW.restype = ctypes.c_void_p
kernel32.CreateFileW.argtypes = [
    wt.LPCWSTR,
    wt.DWORD,
    wt.DWORD,
    ctypes.c_void_p,
    wt.DWORD,
    wt.DWORD,
    ctypes.c_void_p,
]
kernel32.ReadFile.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
    ctypes.c_void_p,
]
kernel32.WriteFile.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
    ctypes.c_void_p,
]
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

hid.HidD_GetAttributes.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDD_ATTRIBUTES)]
hid.HidD_GetPreparsedData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
hid.HidD_GetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.ULONG]
hid.HidD_SetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.ULONG]

cfgmgr32.CM_Locate_DevNodeW.argtypes = [ctypes.POINTER(wt.DWORD), wt.LPCWSTR, wt.ULONG]
cfgmgr32.CM_Get_Parent.argtypes = [ctypes.POINTER(wt.DWORD), wt.DWORD, wt.ULONG]
cfgmgr32.CM_Get_Device_IDW.argtypes = [wt.DWORD, wt.LPWSTR, wt.ULONG, wt.ULONG]


DS4_BUTTON_NAMES = (
    "SQUARE",
    "CROSS",
    "CIRCLE",
    "TRIANGLE",
    "L1",
    "R1",
    "L2",
    "R2",
    "SHARE",
    "OPTIONS",
    "L3",
    "R3",
    "PS",
    "TOUCHPAD",
)

DPAD_LABELS = {
    0: "N",
    1: "NE",
    2: "E",
    3: "SE",
    4: "S",
    5: "SW",
    6: "W",
    7: "NW",
    8: "NONE",
}


def hid_path_to_instance_id(hid_path: str) -> str:
    s = hid_path
    if s.startswith("\\\\?\\"):
        s = s[4:]
    if s.endswith("}") and "#{" in s:
        s = s.rsplit("#{", 1)[0]
    return s.replace("#", "\\").upper()


def is_virtual_hid_device(hid_path: str) -> bool:
    """Return True if this HID device sits under ViGEmBus (ROOT\\SYSTEM\\) or synthetic gamepad."""
    inst_id = hid_path_to_instance_id(hid_path)
    dev = wt.DWORD(0)
    if cfgmgr32.CM_Locate_DevNodeW(ctypes.byref(dev), inst_id, 0) != 0:
        return False
    cur = dev
    buf = ctypes.create_unicode_buffer(256)
    for _ in range(6):
        par = wt.DWORD(0)
        if cfgmgr32.CM_Get_Parent(ctypes.byref(par), cur, 0) != 0:
            break
        if cfgmgr32.CM_Get_Device_IDW(par, buf, 256, 0) != 0:
            break
        pid_str = buf.value.upper()
        if pid_str.startswith("ROOT\\SYSTEM\\") or "SYNTHETICGAMEPAD" in pid_str:
            return True
        cur = par
    return False


@dataclass
class HidDeviceInfo:
    path: str
    vid: int
    pid: int
    version: int
    manufacturer: str
    product: str
    serial: str
    usage_page: int
    usage: int
    input_len: int
    output_len: int
    feature_len: int

    @property
    def is_bluetooth(self) -> bool:
        p = self.path.lower()
        return "{00001124" in p or self.input_len >= 547 or self.output_len >= 547

    @property
    def transport(self) -> str:
        return "Bluetooth" if self.is_bluetooth else "USB"

    @property
    def label(self) -> str:
        prod = self.product or "HID Gamepad"
        tag = "BT" if self.is_bluetooth else "USB"
        return f"[{tag}] {prod} (VID:{self.vid:04X} PID:{self.pid:04X} In:{self.input_len})"

    @property
    def is_ds4(self) -> bool:
        return self.vid == SONY_VID and self.pid in DS4_PIDS


@dataclass
class DS4State:
    raw: bytes
    report_id: int
    payload_offset: int  # 0 for USB 0x01, 2 for Bluetooth 0x11
    lx: int
    ly: int
    rx: int
    ry: int
    l2_analog: int
    r2_analog: int
    dpad: int
    buttons: frozenset[str]
    w_buttons: int
    b_special: int
    counter: int
    timestamp: int
    temp: int
    gyro: tuple[int, int, int]
    accel: tuple[int, int, int]
    battery_raw: int
    cable_connected: bool
    battery_level: int
    touch_packets: int
    touch1_active: bool
    touch1_xy: tuple[int, int]
    touch2_active: bool
    touch2_xy: tuple[int, int]


def enumerate_hid_devices(only_gamepads: bool = False, include_virtual: bool = False) -> list[HidDeviceInfo]:
    """Return all connected physical HID devices readable by user mode."""
    hid_guid = GUID()
    hid.HidD_GetHidGuid(ctypes.byref(hid_guid))
    hdev = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(hid_guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
    )
    if not hdev or hdev == INVALID_HANDLE_VALUE:
        return []

    devices: list[HidDeviceInfo] = []
    try:
        did = SP_DEVICE_INTERFACE_DATA()
        did.cbSize = ctypes.sizeof(did)
        idx = 0
        while setupapi.SetupDiEnumDeviceInterfaces(hdev, None, ctypes.byref(hid_guid), idx, ctypes.byref(did)):
            idx += 1
            req = wt.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(did), None, 0, ctypes.byref(req), None)
            if req.value == 0:
                continue
            buf = ctypes.create_string_buffer(req.value)
            ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0] = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(did), buf, req.value, None, None):
                continue
            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)

            if not include_virtual and is_virtual_hid_device(path):
                continue

            h = kernel32.CreateFileW(path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None)
            if not h or h == INVALID_HANDLE_VALUE:
                continue
            try:
                attrs = HIDD_ATTRIBUTES()
                attrs.Size = ctypes.sizeof(attrs)
                if not hid.HidD_GetAttributes(h, ctypes.byref(attrs)):
                    continue

                m_buf = ctypes.create_unicode_buffer(128)
                p_buf = ctypes.create_unicode_buffer(128)
                s_buf = ctypes.create_unicode_buffer(128)
                hid.HidD_GetManufacturerString(h, m_buf, 256)
                hid.HidD_GetProductString(h, p_buf, 256)
                hid.HidD_GetSerialNumberString(h, s_buf, 256)

                usage_page = usage = in_len = out_len = feat_len = 0
                ppd = ctypes.c_void_p()
                if hid.HidD_GetPreparsedData(h, ctypes.byref(ppd)):
                    try:
                        caps = HIDP_CAPS()
                        hid.HidP_GetCaps(ppd, ctypes.byref(caps))
                        usage_page = caps.UsagePage
                        usage = caps.Usage
                        in_len = caps.InputReportByteLength
                        out_len = caps.OutputReportByteLength
                        feat_len = caps.FeatureReportByteLength
                    finally:
                        hid.HidD_FreePreparsedData(ppd)

                if only_gamepads and not (usage_page == 0x0001 and usage in (0x0004, 0x0005)):
                    continue

                devices.append(
                    HidDeviceInfo(
                        path=path,
                        vid=attrs.VendorID,
                        pid=attrs.ProductID,
                        version=attrs.VersionNumber,
                        manufacturer=m_buf.value,
                        product=p_buf.value,
                        serial=s_buf.value,
                        usage_page=usage_page,
                        usage=usage,
                        input_len=in_len,
                        output_len=out_len,
                        feature_len=feat_len,
                    )
                )
            finally:
                kernel32.CloseHandle(h)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)

    devices.sort(key=lambda d: (not d.is_ds4, d.vid != SONY_VID, d.is_bluetooth, d.vid, d.pid))
    return devices


def _i16(lo: int, hi: int) -> int:
    val = lo | (hi << 8)
    return val - 65536 if val & 0x8000 else val


def parse_ds4_report(raw: bytes) -> Optional[DS4State]:
    """
    Parse a DS4 HID input report over USB (Report ID 0x01, offset 0)
    or Bluetooth (Report ID 0x11, offset +2; or minimal 0x01, offset 0).
    """
    if len(raw) < 10:
        return None
    rid = raw[0]
    if rid == 0x11:
        off = 2
        if len(raw) < 35:
            return None
    elif rid == 0x01:
        off = 0
    else:
        return None

    lx, ly, rx, ry = raw[1 + off], raw[2 + off], raw[3 + off], raw[4 + off]
    b5, b6, b7 = raw[5 + off], raw[6 + off], raw[7 + off]
    dpad = b5 & 0x0F
    if dpad > 8:
        dpad = 8

    pressed: set[str] = set()
    if b5 & 0x10:
        pressed.add("SQUARE")
    if b5 & 0x20:
        pressed.add("CROSS")
    if b5 & 0x40:
        pressed.add("CIRCLE")
    if b5 & 0x80:
        pressed.add("TRIANGLE")

    if b6 & 0x01:
        pressed.add("L1")
    if b6 & 0x02:
        pressed.add("R1")
    if b6 & 0x04:
        pressed.add("L2")
    if b6 & 0x08:
        pressed.add("R2")
    if b6 & 0x10:
        pressed.add("SHARE")
    if b6 & 0x20:
        pressed.add("OPTIONS")
    if b6 & 0x40:
        pressed.add("L3")
    if b6 & 0x80:
        pressed.add("R3")

    if b7 & 0x01:
        pressed.add("PS")
    if b7 & 0x02:
        pressed.add("TOUCHPAD")

    counter = (b7 >> 2) & 0x3F
    l2_analog = raw[8 + off]
    r2_analog = raw[9 + off]

    timestamp = 0
    temp = 0
    gyro = (0, 0, 0)
    accel = (0, 0, 0)
    battery_raw = 0x1A if off == 0 else 0x0A
    cable = off == 0
    bat_lvl = 10

    if len(raw) >= 31 + off:
        timestamp = raw[10 + off] | (raw[11 + off] << 8)
        temp = raw[12 + off]
        gyro = (
            _i16(raw[13 + off], raw[14 + off]),
            _i16(raw[15 + off], raw[16 + off]),
            _i16(raw[17 + off], raw[18 + off]),
        )
        accel = (
            _i16(raw[19 + off], raw[20 + off]),
            _i16(raw[21 + off], raw[22 + off]),
            _i16(raw[23 + off], raw[24 + off]),
        )
        battery_raw = raw[30 + off]
        cable = bool(battery_raw & 0x10)
        bat_lvl = battery_raw & 0x0F

    touch_packets = raw[33 + off] if len(raw) > 33 + off else 0
    t1_active = False
    t1_xy = (0, 0)
    t2_active = False
    t2_xy = (0, 0)
    if len(raw) >= 43 + off:
        t1_active = (raw[35 + off] & 0x80) == 0
        t1_x = raw[36 + off] | ((raw[37 + off] & 0x0F) << 8)
        t1_y = (raw[37 + off] >> 4) | (raw[38 + off] << 4)
        t1_xy = (t1_x, t1_y)
        t2_active = (raw[39 + off] & 0x80) == 0
        t2_x = raw[40 + off] | ((raw[41 + off] & 0x0F) << 8)
        t2_y = (raw[41 + off] >> 4) | (raw[42 + off] << 4)
        t2_xy = (t2_x, t2_y)

    return DS4State(
        raw=raw,
        report_id=rid,
        payload_offset=off,
        lx=lx,
        ly=ly,
        rx=rx,
        ry=ry,
        l2_analog=l2_analog,
        r2_analog=r2_analog,
        dpad=dpad,
        buttons=frozenset(pressed),
        w_buttons=b5 | (b6 << 8),
        b_special=b7 & 0x03,
        counter=counter,
        timestamp=timestamp,
        temp=temp,
        gyro=gyro,
        accel=accel,
        battery_raw=battery_raw,
        cable_connected=cable,
        battery_level=bat_lvl,
        touch_packets=touch_packets,
        touch1_active=t1_active,
        touch1_xy=t1_xy,
        touch2_active=t2_active,
        touch2_xy=t2_xy,
    )


class DS4HidConnection:
    """Thread-safe reader/writer for a single DS4 USB or Bluetooth HID device."""

    def __init__(self, dev_info: HidDeviceInfo):
        self.info = dev_info
        self._handle: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._io_lock = threading.Lock()
        self.on_report: Optional[Callable[[bytes, float], None]] = None
        self.on_error: Optional[Callable[[str], None]] = None
        self.packet_count = 0
        self.hz = 0.0
        self.last_raw: Optional[bytes] = None
        self.last_state: Optional[DS4State] = None

    @property
    def is_open(self) -> bool:
        return self._handle is not None

    def open(self) -> None:
        if self._handle is not None:
            return
        h = kernel32.CreateFileW(
            self.info.path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if not h or h == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error() or kernel32.GetLastError()
            raise OSError(f"Failed to open HID device (Win32 error {err})")
        self._handle = h
        if self.info.is_bluetooth:
            # Reading Feature Report 0x02 switches BT DS4 into 0x11 extended mode if in 0x01 minimal mode.
            self.get_feature_report(0x02)
        self._stop.clear()
        self._thread = threading.Thread(target=self._read_loop, daemon=True, name="DS4HidReader")
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        h = self._handle
        if h is not None:
            try:
                kernel32.CancelIoEx(h, None)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        if h is not None:
            kernel32.CloseHandle(h)
        self._handle = None
        self._thread = None

    def _read_loop(self) -> None:
        in_len = max(64, self.info.input_len or 64)
        buf = (ctypes.c_ubyte * in_len)()
        read_n = wt.DWORD(0)
        hz_t0 = time.perf_counter()
        hz_cnt = 0

        while not self._stop.is_set() and self._handle is not None:
            ok = kernel32.ReadFile(self._handle, buf, in_len, ctypes.byref(read_n), None)
            if not ok:
                if self._stop.is_set():
                    break
                err = kernel32.GetLastError()
                if self.on_error:
                    self.on_error(f"HID ReadFile failed (Win32 error {err})")
                break
            n = read_n.value
            if n <= 0:
                continue
            now = time.perf_counter()
            raw = bytes(buf[:n])
            self.packet_count += 1
            hz_cnt += 1
            if now - hz_t0 >= 0.5:
                self.hz = hz_cnt / (now - hz_t0)
                hz_cnt = 0
                hz_t0 = now

            self.last_raw = raw
            st = parse_ds4_report(raw)
            if st is not None:
                self.last_state = st
            if self.on_report:
                try:
                    self.on_report(raw, now)
                except Exception:
                    pass

    def send_output_report(
        self,
        small_motor: int = 0,
        large_motor: int = 0,
        r: int = 0,
        g: int = 64,
        b: int = 255,
        flash_on: int = 0,
        flash_off: int = 0,
    ) -> bool:
        """Send DS4 Output Report (0x05 over USB, 0x11 with CRC32 over Bluetooth)."""
        if self._handle is None:
            return False

        sm = max(0, min(255, small_motor))
        lg = max(0, min(255, large_motor))
        rr = max(0, min(255, r))
        gg = max(0, min(255, g))
        bb = max(0, min(255, b))
        fo = max(0, min(255, flash_on))
        ff = max(0, min(255, flash_off))

        if self.info.is_bluetooth:
            out_len = max(78, self.info.output_len or 547)
            payload = bytearray(out_len)
            payload[0] = 0x11
            payload[1] = 0xC0
            payload[2] = 0x20
            payload[3] = 0xF3
            payload[4] = 0x04
            payload[6] = sm
            payload[7] = lg
            payload[8] = rr
            payload[9] = gg
            payload[10] = bb
            payload[11] = fo
            payload[12] = ff
            crc = zlib.crc32(b"\xA2" + bytes(payload[:74])) & 0xFFFFFFFF
            payload[74:78] = crc.to_bytes(4, "little")
        else:
            out_len = max(32, self.info.output_len or 32)
            payload = bytearray(out_len)
            payload[0] = 0x05
            payload[1] = 0xFF
            payload[2] = 0x04
            payload[4] = sm
            payload[5] = lg
            payload[6] = rr
            payload[7] = gg
            payload[8] = bb
            payload[9] = fo
            payload[10] = ff

        buf = (ctypes.c_ubyte * out_len).from_buffer_copy(payload)
        written = wt.DWORD(0)
        with self._io_lock:
            return bool(kernel32.WriteFile(self._handle, buf, out_len, ctypes.byref(written), None))

    def get_feature_report(self, report_id: int) -> Optional[bytes]:
        if self._handle is None:
            return None
        feat_len = max(64, self.info.feature_len or 64)
        buf = (ctypes.c_ubyte * feat_len)()
        buf[0] = report_id & 0xFF
        with self._io_lock:
            if hid.HidD_GetFeature(self._handle, buf, feat_len):
                return bytes(buf)
        return None

    def set_feature_report(self, data: bytes) -> bool:
        if self._handle is None or not data:
            return False
        feat_len = max(len(data), self.info.feature_len or 64)
        buf = (ctypes.c_ubyte * feat_len)()
        for i, v in enumerate(data[:feat_len]):
            buf[i] = v
        with self._io_lock:
            return bool(hid.HidD_SetFeature(self._handle, buf, feat_len))

    def scan_all_feature_reports(self) -> dict[int, bytes]:
        results: dict[int, bytes] = {}
        for rid in range(256):
            res = self.get_feature_report(rid)
            if res is not None:
                results[rid] = res
        return results
