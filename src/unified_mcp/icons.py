from __future__ import annotations

import ctypes
import io
import os
import re
import shutil
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Any

from PIL import Image

_ICON_CACHE_MAX = 256
_icon_cache: OrderedDict[tuple[str, int, int], bytes | None] = OrderedDict()

_IMAGE_EXTENSIONS = {".ico", ".png", ".jpg", ".jpeg", ".webp", ".bmp"}
_SCRIPT_EXTENSIONS = {".cmd", ".bat"}
_GENERIC_RUNTIME_EXES = {
    "bash.exe",
    "bun.exe",
    "bunx.exe",
    "cmd.exe",
    "cscript.exe",
    "deno.exe",
    "docker.exe",
    "dotnet.exe",
    "java.exe",
    "javaw.exe",
    "node.exe",
    "npm.exe",
    "npx.exe",
    "pipx.exe",
    "pnpm.exe",
    "podman.exe",
    "powershell.exe",
    "pwsh.exe",
    "py.exe",
    "python.exe",
    "python3.exe",
    "pythonw.exe",
    "ruby.exe",
    "sh.exe",
    "uv.exe",
    "uvx.exe",
    "wscript.exe",
    "wsl.exe",
    "yarn.exe",
}
_GENERIC_RUNNER_NAMES = {exe[:-4] for exe in _GENERIC_RUNTIME_EXES} | {
    "nodejs",
    "pip",
    "pnpx",
    "tsx",
    "ts-node",
    "go",
    "cargo",
    "zsh",
}
_CMD_EXE_RE = re.compile(r'"([^"\r\n]+?\.exe)"|([^\s"\'<>|&;]+\.exe)', re.IGNORECASE)


def _is_ignored_exe(path: Path) -> bool:
    lower = path.name.lower()
    return (
        lower.endswith("-cli.exe")
        or lower.endswith("_cli.exe")
        or lower.startswith("unins")
        or lower.startswith("uninstall")
        or lower.startswith("update")
        or lower in {"crashpad_handler.exe", "squirrel.exe"}
    )


def _find_exe_candidate(raw: str | None) -> Path | None:
    if not raw or not raw.strip():
        return None
    cleaned = raw.strip().strip('"')
    candidate = Path(os.path.expandvars(cleaned)).expanduser()
    if candidate.is_file():
        return candidate
    resolved = shutil.which(cleaned)
    if resolved:
        p = Path(resolved)
        if p.is_file():
            return p
    return None


def _prefer_gui_sibling(exe_path: Path, name: str | None = None) -> Path:
    """For CLI wrappers like cadcraft-cli.exe, prefer a companion GUI .exe in the same dir."""
    stem_lower = exe_path.stem.lower()
    if not (stem_lower.endswith("-cli") or stem_lower.endswith("_cli")):
        return exe_path

    base_stem = stem_lower[:-4]
    parent = exe_path.parent
    preferred_names = [f"{base_stem}.exe"]
    if name and name.strip():
        preferred_names.append(f"{name.strip().lower()}.exe")
    try:
        siblings = [p for p in parent.iterdir() if p.is_file() and p.suffix.lower() == ".exe"]
    except OSError:
        siblings = []
    for pref in preferred_names:
        for sib in siblings:
            if sib.name.lower() == pref:
                return sib
    for sib in siblings:
        if not _is_ignored_exe(sib):
            return sib
    return exe_path


def _resolve_cmd_target_exe(script_path: Path, name: str | None = None) -> Path | None:
    """Resolve the underlying GUI/app .exe invoked by a Windows .cmd/.bat wrapper."""
    try:
        if script_path.stat().st_size <= 65536:
            content = script_path.read_text(encoding="utf-8", errors="ignore")
        else:
            content = ""
    except OSError:
        content = ""

    script_dir = f"{script_path.parent}{os.sep}"
    for match in _CMD_EXE_RE.finditer(content):
        raw_ref = match.group(1) or match.group(2)
        if not raw_ref:
            continue
        expanded = re.sub(r"%~dp0", lambda _: script_dir, raw_ref, flags=re.IGNORECASE)
        expanded = re.sub(r"%dp0%", lambda _: script_dir, expanded, flags=re.IGNORECASE)
        expanded = os.path.expandvars(expanded)
        if "%" in expanded:
            continue
        target = Path(expanded)
        if not target.is_absolute():
            target = script_path.parent / target
        try:
            target = target.resolve()
        except OSError:
            continue
        if (
            target.is_file()
            and target.name.lower() not in _GENERIC_RUNTIME_EXES
            and not _is_ignored_exe(target)
        ):
            return _prefer_gui_sibling(target, name=name)

    candidate_names = {f"{script_path.stem.lower()}.exe"}
    if name and name.strip():
        candidate_names.add(f"{name.strip().lower()}.exe")
    search_dir = script_path.parent
    for _ in range(4):
        try:
            for sib in search_dir.iterdir():
                if (
                    sib.is_file()
                    and sib.suffix.lower() == ".exe"
                    and sib.name.lower() in candidate_names
                    and sib.name.lower() not in _GENERIC_RUNTIME_EXES
                    and not _is_ignored_exe(sib)
                ):
                    return sib
        except OSError:
            pass
        if search_dir.parent == search_dir:
            break
        search_dir = search_dir.parent
    return None


def _resolve_candidate_path(candidate: Path, name: str | None = None) -> Path | None:
    suffix = candidate.suffix.lower()
    if suffix in _IMAGE_EXTENSIONS:
        return candidate
    if suffix == ".exe":
        return _prefer_gui_sibling(candidate, name=name)
    if suffix in _SCRIPT_EXTENSIONS:
        return _resolve_cmd_target_exe(candidate, name=name)
    return None


def _is_generic_runner_command(raw: str | None) -> bool:
    if not raw or not raw.strip():
        return False
    cleaned = raw.strip().strip('"').strip("'")
    base = Path(cleaned).name.lower()
    for ext in (".exe", ".cmd", ".bat"):
        if base.endswith(ext):
            base = base[: -len(ext)]
            break
    return base in _GENERIC_RUNNER_NAMES


def resolve_icon_executable(
    executable: str | None = None,
    command: str | None = None,
    name: str | None = None,
) -> Path | None:
    """Resolve the best local executable or icon file for an agent or software item."""
    sources: list[str | None] = [executable]
    if not _is_generic_runner_command(command):
        sources.append(command)
    for raw in sources:
        candidate = _find_exe_candidate(raw)
        if candidate is not None:
            resolved = _resolve_candidate_path(candidate, name=name)
            if resolved is not None:
                return resolved
    return None


def _extract_windows_exe_icon_png(exe_path: Path, size: int = 48) -> bytes | None:
    """Extract the primary application icon from a Windows .exe as PNG bytes."""
    if sys.platform != "win32":
        return None

    from ctypes import wintypes

    shell32 = ctypes.windll.shell32
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    # Configure 64-bit-safe argtypes/restypes for Win32 handle APIs
    shell32.SHDefExtractIconW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.UINT,
        ctypes.POINTER(wintypes.HICON),
        ctypes.POINTER(wintypes.HICON),
        wintypes.UINT,
    ]
    shell32.SHDefExtractIconW.restype = ctypes.c_long

    shell32.ExtractIconExW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        ctypes.POINTER(wintypes.HICON),
        ctypes.POINTER(wintypes.HICON),
        wintypes.UINT,
    ]
    shell32.ExtractIconExW.restype = wintypes.UINT

    user32.GetIconInfo.argtypes = [wintypes.HICON, ctypes.c_void_p]
    user32.GetIconInfo.restype = wintypes.BOOL
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int

    gdi32.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
    gdi32.GetObjectW.restype = ctypes.c_int
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi32.DeleteObject.restype = wintypes.BOOL

    class ICONINFO(ctypes.Structure):
        _fields_ = [
            ("fIcon", wintypes.BOOL),
            ("xHotspot", wintypes.DWORD),
            ("yHotspot", wintypes.DWORD),
            ("hbmMask", wintypes.HBITMAP),
            ("hbmColor", wintypes.HBITMAP),
        ]

    class BITMAP(ctypes.Structure):
        _fields_ = [
            ("bmType", wintypes.LONG),
            ("bmWidth", wintypes.LONG),
            ("bmHeight", wintypes.LONG),
            ("bmWidthBytes", wintypes.LONG),
            ("bmPlanes", wintypes.WORD),
            ("bmBitsPixel", wintypes.WORD),
            ("bmBits", ctypes.c_void_p),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    hicon = wintypes.HICON()
    # Request a high-resolution icon (e.g. 48x48 or 64x64) via SHDefExtractIconW
    icon_size_param = (16 << 16) | (size & 0xFFFF)
    hr = shell32.SHDefExtractIconW(
        str(exe_path),
        0,
        0,
        ctypes.byref(hicon),
        None,
        icon_size_param,
    )
    if hr != 0 or not hicon:
        large = wintypes.HICON()
        count = shell32.ExtractIconExW(str(exe_path), 0, ctypes.byref(large), None, 1)
        if count <= 0 or not large:
            return None
        hicon = large

    info = ICONINFO()
    hdc = None
    try:
        if not user32.GetIconInfo(hicon, ctypes.byref(info)):
            return None
        if not info.hbmColor:
            return None

        bmp = BITMAP()
        if not gdi32.GetObjectW(info.hbmColor, ctypes.sizeof(BITMAP), ctypes.byref(bmp)):
            return None

        width = int(bmp.bmWidth)
        height = int(bmp.bmHeight)
        if width <= 0 or height <= 0:
            return None

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        hdc = user32.GetDC(None)
        color_buf = (ctypes.c_ubyte * (width * height * 4))()
        rows = gdi32.GetDIBits(hdc, info.hbmColor, 0, height, color_buf, ctypes.byref(bmi), 0)
        if rows == 0:
            return None

        raw_bytes = bytearray(color_buf)
        # If all alpha bytes are 0, derive alpha from the 1-bit/32-bit mask bitmap.
        has_alpha = any(raw_bytes[i] != 0 for i in range(3, len(raw_bytes), 4))
        if not has_alpha and info.hbmMask:
            mask_buf = (ctypes.c_ubyte * (width * height * 4))()
            mask_rows = gdi32.GetDIBits(hdc, info.hbmMask, 0, height, mask_buf, ctypes.byref(bmi), 0)
            if mask_rows:
                for i in range(0, len(raw_bytes), 4):
                    # Mask pixel is 0 for opaque icon pixels, 255 for transparent background
                    raw_bytes[i + 3] = 0 if mask_buf[i] > 127 else 255

        img = Image.frombuffer("RGBA", (width, height), bytes(raw_bytes), "raw", "BGRA", 0, 1)
        if img.size != (size, size):
            img = img.resize((size, size), Image.Resampling.LANCZOS)

        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()
    finally:
        if hdc:
            user32.ReleaseDC(None, hdc)
        if info.hbmColor:
            gdi32.DeleteObject(info.hbmColor)
        if info.hbmMask:
            gdi32.DeleteObject(info.hbmMask)
        if hicon:
            user32.DestroyIcon(hicon)


def extract_icon_png(icon_source: Path, size: int = 48) -> bytes | None:
    """Return PNG bytes for an executable or image icon, with in-memory LRU caching."""
    try:
        stat = icon_source.stat()
    except OSError:
        return None

    key = (str(icon_source), stat.st_mtime_ns, size)
    if key in _icon_cache:
        _icon_cache.move_to_end(key)
        return _icon_cache[key]

    png_bytes: bytes | None = None
    suffix = icon_source.suffix.lower()
    try:
        if suffix in _IMAGE_EXTENSIONS:
            with Image.open(icon_source) as img:
                rgba = img.convert("RGBA")
                if rgba.size != (size, size):
                    rgba = rgba.resize((size, size), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                rgba.save(buf, format="PNG")
                png_bytes = buf.getvalue()
        elif suffix == ".exe":
            png_bytes = _extract_windows_exe_icon_png(icon_source, size=size)
    except Exception:
        png_bytes = None

    _icon_cache[key] = png_bytes
    if len(_icon_cache) > _ICON_CACHE_MAX:
        _icon_cache.popitem(last=False)
    return png_bytes
