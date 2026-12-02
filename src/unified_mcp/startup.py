from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "UnifiedMCP"


def is_startup_supported() -> bool:
    """Return True if OS-level start-on-boot registration is supported."""
    return sys.platform == "win32"


def _resolve_pythonw_executable() -> str:
    """Prefer pythonw.exe on Windows so boot launches do not flash a console window."""
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.exists():
            return str(pythonw)
    return str(exe)


def build_startup_command(*, minimized: bool = False) -> str:
    """Build the command line registered for start-on-boot launches."""
    args: list[str] = []
    if getattr(sys, "frozen", False):
        args.append(f'"{sys.executable}"')
    else:
        python_exe = _resolve_pythonw_executable()
        repo_launcher = Path(__file__).resolve().parent.parent.parent / "UnifiedMCP.pyw"
        if repo_launcher.exists():
            args.append(f'"{python_exe}"')
            args.append(f'"{repo_launcher}"')
        else:
            args.append(f'"{python_exe}"')
            args.extend(["-m", "unified_mcp.desktop"])

    if minimized:
        args.append("--minimized")
    return " ".join(args)


def _get_winreg(winreg_mod: Any | None = None) -> Any:
    if winreg_mod is not None:
        return winreg_mod
    import winreg

    return winreg


def get_start_on_boot(*, winreg_mod: Any | None = None) -> bool:
    """Return True if UnifiedMCP is currently registered to start on boot."""
    if winreg_mod is None and not is_startup_supported():
        return False
    winreg = _get_winreg(winreg_mod)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, APP_VALUE_NAME)
            return bool(str(value).strip())
    except FileNotFoundError:
        return False
    except OSError:
        return False


def set_start_on_boot(
    enabled: bool,
    *,
    minimized: bool = False,
    winreg_mod: Any | None = None,
) -> bool:
    """Enable or disable start-on-boot in the current user's Windows Run registry key."""
    if winreg_mod is None and not is_startup_supported():
        if enabled:
            raise RuntimeError("Start on boot is only supported on Windows.")
        return False

    winreg = _get_winreg(winreg_mod)
    if enabled:
        command = build_startup_command(minimized=minimized)
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, APP_VALUE_NAME, 0, winreg.REG_SZ, command)
        return True

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.DeleteValue(key, APP_VALUE_NAME)
    except FileNotFoundError:
        pass
    return False
