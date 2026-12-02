"""Unified build script for Unified MCP Server.

Handles semantic versioning (from ``src/unified_mcp/__init__.py``),
application icon generation, PyInstaller bundling, and Inno Setup
Windows installer creation.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INIT_PATH = REPO_ROOT / "src" / "unified_mcp" / "__init__.py"
SPEC_PATH = REPO_ROOT / "UnifiedMCP.spec"
ISS_PATH = REPO_ROOT / "installer" / "UnifiedMCP.iss"
ICO_PATH = REPO_ROOT / "build" / "UnifiedMCP.ico"

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_VERSION_LINE_RE = re.compile(
    r'^(__version__\s*=\s*)(["\'])([^"\']+)(["\'])',
    re.MULTILINE,
)


def read_version(init_path: Path = INIT_PATH) -> str:
    """Read ``__version__`` from ``src/unified_mcp/__init__.py``."""
    text = init_path.read_text(encoding="utf-8")
    match = _VERSION_LINE_RE.search(text)
    if not match:
        raise RuntimeError(f"Could not find __version__ in {init_path}")
    return match.group(3)


def parse_semver(version: str) -> tuple[int, int, int]:
    """Validate and parse a ``MAJOR.MINOR.PATCH`` semantic version string."""
    match = _SEMVER_RE.match(version.strip())
    if not match:
        raise ValueError(
            f"Invalid semantic version {version!r}; expected MAJOR.MINOR.PATCH (e.g. 0.1.0)."
        )
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def bump_semver(version: str, part: str) -> str:
    """Return *version* bumped by *part* (``major``, ``minor``, or ``patch``)."""
    major, minor, patch = parse_semver(version)
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    if part == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"Unknown bump part {part!r}; expected major, minor, or patch.")


def write_version(version: str, init_path: Path = INIT_PATH) -> None:
    """Update ``__version__`` in ``src/unified_mcp/__init__.py``."""
    parse_semver(version)
    text = init_path.read_text(encoding="utf-8")
    new_text, count = _VERSION_LINE_RE.subn(rf'\g<1>"{version}"', text, count=1)
    if count != 1:
        raise RuntimeError(f"Could not update __version__ in {init_path}")
    init_path.write_text(new_text, encoding="utf-8")


def generate_icon(ico_path: Path = ICO_PATH) -> Path:
    """Generate a multi-resolution Windows ``.ico`` file from the app icon."""
    src_dir = str(REPO_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    from unified_mcp.desktop import create_tray_image

    ico_path.parent.mkdir(parents=True, exist_ok=True)
    img = create_tray_image(size=256)
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    img.save(ico_path, format="ICO", sizes=sizes)
    return ico_path


def find_iscc() -> Path | None:
    """Locate the Inno Setup compiler (``ISCC.exe``) if installed."""
    on_path = shutil.which("iscc") or shutil.which("ISCC")
    if on_path:
        return Path(on_path)

    candidates = [
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup 6" / "ISCC.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _run(cmd: list[str]) -> None:
    print(f"+ {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=REPO_ROOT, check=True)


def run_pyinstaller(clean: bool = True) -> Path:
    """Build the Windows application bundle via PyInstaller."""
    cmd = [sys.executable, "-m", "PyInstaller", str(SPEC_PATH), "--noconfirm"]
    if clean:
        cmd.append("--clean")
    _run(cmd)
    exe_path = REPO_ROOT / "dist" / "UnifiedMCP" / "UnifiedMCP.exe"
    if not exe_path.is_file():
        raise FileNotFoundError(f"Expected PyInstaller output not found: {exe_path}")
    return exe_path


def run_inno_setup(version: str) -> Path:
    """Compile the Inno Setup Windows installer."""
    iscc = find_iscc()
    if iscc is None:
        raise FileNotFoundError(
            "Inno Setup compiler (ISCC.exe) not found. "
            "Install it with: winget install -e --id JRSoftware.InnoSetup"
        )
    _run([str(iscc), f"/DMyAppVersion={version}", str(ISS_PATH)])
    installer_path = REPO_ROOT / "dist" / f"UnifiedMCP-Setup-{version}.exe"
    if not installer_path.is_file():
        raise FileNotFoundError(f"Expected installer not found: {installer_path}")
    return installer_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build Unified MCP Server executable and Windows installer.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--version",
        help="Set explicit semantic version (MAJOR.MINOR.PATCH) before building.",
    )
    group.add_argument(
        "--bump",
        choices=["major", "minor", "patch"],
        help="Bump semantic version before building (default: patch).",
    )
    group.add_argument(
        "--no-bump",
        action="store_true",
        help="Keep the current version without bumping before building.",
    )
    parser.add_argument(
        "--no-clean",
        action="store_true",
        help="Skip PyInstaller --clean flag for faster incremental builds.",
    )
    parser.add_argument(
        "--skip-installer",
        action="store_true",
        help="Build only the PyInstaller bundle without creating the Windows installer.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resolved version and build steps without modifying files or running builds.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    current_version = read_version()

    if args.version:
        parse_semver(args.version)
        target_version = args.version.strip()
    elif args.no_bump:
        parse_semver(current_version)
        target_version = current_version
    else:
        target_version = bump_semver(current_version, args.bump or "patch")

    print(f"Unified MCP Server build version: {target_version} (was {current_version})")
    if args.dry_run:
        return 0

    if target_version != current_version:
        write_version(target_version)
        print(f"Updated {INIT_PATH.relative_to(REPO_ROOT)} to {target_version}")

    icon_path = generate_icon()
    print(f"Generated icon: {icon_path.relative_to(REPO_ROOT)}")

    exe_path = run_pyinstaller(clean=not args.no_clean)
    print(f"Built executable: {exe_path.relative_to(REPO_ROOT)}")

    if not args.skip_installer:
        installer_path = run_inno_setup(target_version)
        print(f"Built installer: {installer_path.relative_to(REPO_ROOT)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
