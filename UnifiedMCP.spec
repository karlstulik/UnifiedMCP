# -*- mode: python ; coding: utf-8 -*-
import os
import re
from pathlib import Path
from PyInstaller.utils.hooks import collect_all
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VSVersionInfo,
    VarFileInfo,
    VarStruct,
)


def _read_version() -> str:
    init_path = Path('src/unified_mcp/__init__.py')
    text = init_path.read_text(encoding='utf-8')
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not match:
        raise RuntimeError('Could not find __version__ in src/unified_mcp/__init__.py')
    return match.group(1)


def _version_tuple(version_str: str) -> tuple[int, int, int, int]:
    core = version_str.split('-', 1)[0].split('+', 1)[0]
    parts = [int(p) for p in core.split('.')]
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts[:4])


app_version = _read_version()
ver_tuple = _version_tuple(app_version)

version_info = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=ver_tuple,
        prodvers=ver_tuple,
        mask=0x3F,
        flags=0x0,
        OS=0x40004,
        fileType=0x1,
        subtype=0x0,
        date=(0, 0),
    ),
    kids=[
        StringFileInfo(
            [
                StringTable(
                    '040904B0',
                    [
                        StringStruct('CompanyName', 'UnifiedMCP'),
                        StringStruct('FileDescription', 'Unified MCP Server'),
                        StringStruct('FileVersion', app_version),
                        StringStruct('InternalName', 'UnifiedMCP'),
                        StringStruct('OriginalFilename', 'UnifiedMCP.exe'),
                        StringStruct('ProductName', 'Unified MCP Server'),
                        StringStruct('ProductVersion', app_version),
                    ],
                )
            ]
        ),
        VarFileInfo([VarStruct('Translation', [1033, 1200])]),
    ],
)

icon_candidate = Path('build/UnifiedMCP.ico')
icon_path = str(icon_candidate) if icon_candidate.exists() else None

datas = [('src/unified_mcp/static', 'unified_mcp/static')]
binaries = []
hiddenimports = []
tmp_ret = collect_all('uvicorn')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('webview')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pystray')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['UnifiedMCP.pyw'],
    pathex=['src'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['mcp.cli'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='UnifiedMCP',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_path,
    version=version_info,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='UnifiedMCP',
)
