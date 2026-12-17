# DS4 Button Remapper

A lightweight Windows utility for remapping buttons on DualShock 4 and DS4-compatible controllers over **USB** and **Bluetooth**, using **ViGEmBus** for virtual DualShock 4 / Xbox 360 controller output and optional **HidHide** integration to prevent duplicate controller detection in games.

---

## Screenshots

### Virtual DualShock 4 (`DS4`) Output
![DS4 Virtual Output](DS4%20virtual.png)

### Virtual Xbox 360 (`X360`) Output
![Xbox 360 Virtual Output](Xbox%20virtual.png)

---

## Features

- **USB & Bluetooth Support:** Reads DS4 USB input reports (`0x01`) and Bluetooth extended input reports (`0x11`), with rumble and lightbar feedback (`0x05` over USB, `0x11` CRC-32 over Bluetooth).
- **Virtual Controller Output:** Emulates either a **DualShock 4 (`DS4`)** or **Xbox 360 (`X360`)** controller through `ViGEmBus`.
- **Flexible Remap Rules:**
  - **Single Button:** Remap any DS4 button to one or two target outputs, with optional source suppression.
  - **Button Combo:** Trigger a remap when multiple buttons are held together (with optional sequential combo window in milliseconds).
  - **Raw HID Bit:** Remap extra controller buttons detected via raw HID byte/bit inspection.
- **Extra Button Detector & Raw HID Inspector:** Live 78-byte HID hex grid with baseline diffing and a 2-step detector for identifying unmapped HID inputs.
- **HidHide Integration:** Automatically registers the app, hides your physical controller while the virtual gamepad is active (so games only detect one controller), and restores visibility when closed.
- **Portable Configuration:** Saves rules and output mode to `config.json` next to the executable (or script directory).

---

## Requirements (Target PC)

1. **Windows 10 / 11 (64-bit)**
2. **Nefarius ViGEmBus Driver** (required for virtual controller output):
   ```powershell
   winget install -e --id Nefarius.ViGEmBus
   ```
3. **Nefarius HidHide Driver** (optional, recommended so games do not see both physical and virtual controllers):
   ```powershell
   winget install -e --id Nefarius.HidHide
   ```
   > Reboot Windows once after installing HidHide.

---

## Quick Start (Portable Executable)

1. Launch `DS4ButtonRemapper.exe` **before** opening your game or Steam.
2. Confirm your controller shows as **Connected** (`USB` or `Bluetooth`) and **Virtual DS4 / X360 Active** is running.
3. Open **2. Remap Rules** → **+ New Rule** to add your desired button remaps, then click **Save config.json** (or double-click rules on **1. Live Remapper** to toggle them).
4. If HidHide is installed, keep **Hide Original (HidHide)** checked in the top bar so games only detect the virtual controller.

---

## Running from Source

### Dependencies
- Python 3.11+ (with `tkinter`)
- `vgamepad`

```powershell
pip install vgamepad
python app.py --start-virtual
```
Or double-click `run_app.bat`.

---

## Building the Portable `.exe`

```powershell
pip install pyinstaller
$vgDir = python -c "import vgamepad, os; print(os.path.dirname(vgamepad.__file__))"
python -m PyInstaller --noconfirm --clean --onefile --windowed --name DS4ButtonRemapper `
  --add-binary "$vgDir\win\vigem\client\x64\ViGEmClient.dll;vgamepad\win\vigem\client\x64" `
  --add-binary "$vgDir\win\vigem\client\x86\ViGEmClient.dll;vgamepad\win\vigem\client\x86" `
  app.py
```
The standalone executable is written to `dist\DS4ButtonRemapper.exe`.

---

## License

This project is open source and licensed under the [MIT License](LICENSE).
