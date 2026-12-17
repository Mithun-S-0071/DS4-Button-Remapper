"""
Optional integration with Nefarius HidHide (HidHideCLI.exe) to cloak the
physical DS4 replica from games while keeping it readable by this remapper.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Optional

from ds4_hid import hid_path_to_instance_id


HIDHIDE_CLI_CANDIDATES = [
    Path(r"C:\Program Files\Nefarius Software Solutions\HidHide\x64\HidHideCLI.exe"),
    Path(r"C:\Program Files\Nefarius Software Solutions\HidHide\HidHideCLI.exe"),
]


def find_hidhide_cli() -> Optional[Path]:
    for p in HIDHIDE_CLI_CANDIDATES:
        if p.exists():
            return p
    return None


def _exe_paths_to_register() -> list[str]:
    candidates: list[str] = []
    for raw in (sys.executable, getattr(sys, "_base_executable", "")):
        if not raw:
            continue
        for p in (Path(raw), Path(raw).resolve()):
            sp = str(p)
            if sp and os.path.exists(sp) and sp not in candidates:
                candidates.append(sp)
    return candidates


def _run_cli(cli: Path, args: list[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            [str(cli), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (proc.stdout or proc.stderr or "").strip()
        return proc.returncode == 0, out or f"exit {proc.returncode}"
    except Exception as exc:
        return False, str(exc)


def ensure_app_registered() -> None:
    """Register current exe/python in HidHide so it can always see cloaked controllers."""
    cli = find_hidhide_cli()
    if cli is None:
        return
    for exe in _exe_paths_to_register():
        _run_cli(cli, ["--app-reg", exe])


def cloak_physical_device(hid_path: str) -> tuple[bool, str]:
    cli = find_hidhide_cli()
    if cli is None:
        return False, "HidHide is not installed."

    inst_id = hid_path_to_instance_id(hid_path)
    ensure_app_registered()
    ok_hide, msg_hide = _run_cli(cli, ["--dev-hide", inst_id])
    ok_on, msg_on = _run_cli(cli, ["--cloak-on"])
    if ok_hide and ok_on:
        return True, f"HidHide cloaking ON for {inst_id}"
    return False, f"HidHide error (hide={msg_hide}, cloak={msg_on})"


def uncloak_physical_device(hid_path: Optional[str] = None) -> tuple[bool, str]:
    cli = find_hidhide_cli()
    if cli is None:
        return False, "HidHide is not installed."

    ok_off, msg_off = _run_cli(cli, ["--cloak-off"])
    if hid_path:
        inst_id = hid_path_to_instance_id(hid_path)
        _run_cli(cli, ["--dev-unhide", inst_id])
    return ok_off, "HidHide cloaking OFF" if ok_off else f"HidHide uncloak error: {msg_off}"
