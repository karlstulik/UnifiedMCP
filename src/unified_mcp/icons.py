from __future__ import annotations

import ctypes
import io
import os
import shutil
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Any

from PIL import Image

_ICON_CACHE_MAX = 256
_icon_cache: OrderedDict[tuple[str, int, int], bytes | None] = OrderedDict()

_IMAGE_EXTENSIONS = {".ico", ".png", ".jpg", ".jpeg", ".webp", ".bmp"}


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


def resolve_icon_executable(
    executable: str | None = None,
    command: str | None = None,
    name: str | None = None,
) -> Path | None:
    """Resolve the best local executable or icon file for an agent or software item."""
    exe_path = _find_exe_candidate(executable)
    if exe_path is not None:
        if exe_path.suffix.lower() in _IMAGE_EXTENSIONS or exe_path.suffix.lower() == ".exe":
            return exe_path

    cmd_path = _find_exe_candidate(command)
    if cmd_path is not None:
        suffix = cmd_path.suffix.lower()
        if suffix in _IMAGE_EXTENSIONS:
            return cmd_path
        if suffix == ".exe":
            # For CLI wrappers like cadcraft-cli.exe, prefer a companion GUI .exe in the same dir.
            stem_lower = cmd_path.stem.lower()
            if stem_lower.endswith("-cli") or stem_lower.endswith("_cli"):
                base_stem = stem_lower[:-4]
                parent = cmd_path.parent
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
            return cmd_path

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
