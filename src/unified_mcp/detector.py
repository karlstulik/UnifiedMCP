from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
from datetime import datetime, timezone
import json
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Literal

from unified_mcp.models import (
    AutoDetectResponse,
    DetectedComputerApp,
    DetectedRuntime,
    DetectedServer,
    ServerCreateRequest,
    TransportType,
)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", value.strip().lower()).strip("-_")
    if not slug or not slug[0].isalnum():
        slug = f"srv-{slug}" if slug else "server"
    return slug[:64]


def detect_runtimes() -> dict[str, DetectedRuntime]:
    """Check which common MCP runner executables are available on PATH."""
    candidates = ["npx", "node", "uvx", "uv", "python", "docker"]
    found: dict[str, DetectedRuntime] = {}
    for exe in candidates:
        path = shutil.which(exe)
        found[exe] = DetectedRuntime(name=exe, available=path is not None, path=path)
    return found


def _default_mcp_config_locations() -> list[tuple[str, Path]]:
    """Return well-known MCP client config file locations for the current OS."""
    home = Path.home()
    system = platform.system()
    locations: list[tuple[str, Path]] = []

    if system == "Windows":
        appdata = Path(os.environ.get("APPDATA", str(home / "AppData" / "Roaming")))
        locations.extend(
            [
                ("Claude Desktop", appdata / "Claude" / "claude_desktop_config.json"),
                ("VS Code", appdata / "Code" / "User" / "mcp.json"),
                ("VS Code Insiders", appdata / "Code - Insiders" / "User" / "mcp.json"),
            ]
        )
    elif system == "Darwin":
        app_support = home / "Library" / "Application Support"
        locations.extend(
            [
                ("Claude Desktop", app_support / "Claude" / "claude_desktop_config.json"),
                ("VS Code", app_support / "Code" / "User" / "mcp.json"),
            ]
        )
    else:
        locations.extend(
            [
                ("Claude Desktop", home / ".config" / "Claude" / "claude_desktop_config.json"),
                ("VS Code", home / ".config" / "Code" / "User" / "mcp.json"),
            ]
        )

    locations.extend(
        [
            ("Cursor", home / ".cursor" / "mcp.json"),
            ("Windsurf", home / ".codeium" / "windsurf" / "mcp_config.json"),
            ("Claude Code", home / ".claude.json"),
            ("Antigravity", home / ".gemini" / "config" / "mcp_config.json"),
            ("Gemini / Antigravity (Legacy)", home / ".gemini" / "antigravity" / "mcp_config.json"),
            ("Gemini CLI", home / ".gemini" / "settings.json"),
            ("Current Directory", Path.cwd() / ".mcp.json"),
        ]
    )
    plugins_dir = home / ".gemini" / "config" / "plugins"
    if plugins_dir.is_dir():
        try:
            for plugin_cfg in sorted(plugins_dir.glob("*/mcp_config.json")):
                locations.append((f"Antigravity Plugin ({plugin_cfg.parent.name})", plugin_cfg))
        except OSError:
            pass
    return locations


def _parse_mcp_servers_dict(
    raw_servers: dict[str, Any],
    *,
    source_name: str,
    source_path: Path,
    existing_ids: set[str],
) -> list[DetectedServer]:
    results: list[DetectedServer] = []
    for raw_name, entry in raw_servers.items():
        if not isinstance(entry, dict):
            continue
        server_id = _slugify(str(raw_name))
        # Avoid self-importing the unified server itself
        if server_id in {"unified", "unified-mcp"}:
            continue

        url = entry.get("url") or entry.get("serverUrl") or entry.get("httpUrl")
        command = entry.get("command")
        args = entry.get("args") if isinstance(entry.get("args"), list) else []
        env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
        headers = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
        cwd = entry.get("cwd") if isinstance(entry.get("cwd"), str) else None

        if url and isinstance(url, str):
            raw_type = str(entry.get("type", "")).lower()
            transport = (
                TransportType.SSE
                if raw_type == "sse" or url.rstrip("/").endswith("/sse")
                else TransportType.STREAMABLE_HTTP
            )
            results.append(
                DetectedServer(
                    id=server_id,
                    name=str(raw_name),
                    category="existing_config",
                    source=source_name,
                    source_detail=str(source_path),
                    description=f"Imported from {source_name}",
                    transport=transport,
                    url=url,
                    headers={str(k): str(v) for k, v in headers.items()},
                    already_added=server_id in existing_ids,
                )
            )
        elif command and isinstance(command, str):
            results.append(
                DetectedServer(
                    id=server_id,
                    name=str(raw_name),
                    category="existing_config",
                    source=source_name,
                    source_detail=str(source_path),
                    description=f"Imported from {source_name}",
                    transport=TransportType.STDIO,
                    command=command,
                    args=[str(a) for a in args],
                    env={str(k): str(v) for k, v in env.items()},
                    cwd=cwd,
                    already_added=server_id in existing_ids,
                )
            )
    return results


def detect_existing_mcp_configs(
    existing_ids: set[str] | None = None,
    config_locations: list[tuple[str, Path]] | None = None,
) -> list[DetectedServer]:
    """Scan known AI client config files for existing MCP server definitions."""
    existing = existing_ids or set()
    locations = config_locations if config_locations is not None else _default_mcp_config_locations()
    discovered: list[DetectedServer] = []
    seen_keys: set[tuple[str, str]] = set()

    for source_name, path in locations:
        try:
            if not path.exists() or not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        raw_servers = data.get("mcpServers") or data.get("servers")
        if not isinstance(raw_servers, dict):
            continue

        for item in _parse_mcp_servers_dict(
            raw_servers,
            source_name=source_name,
            source_path=path,
            existing_ids=existing,
        ):
            dedupe_key = (item.id, item.command or item.url or "")
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            discovered.append(item)

    return discovered


def _find_browser_executable() -> tuple[str, str] | None:
    """Detect Chromium-based browsers installed on the system."""
    for name in ("chrome", "google-chrome", "chromium", "msedge"):
        p = shutil.which(name)
        if p:
            return name, p

    if platform.system() == "Windows":
        candidates = [
            ("Google Chrome", Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")),
            ("Google Chrome", Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe")),
            (
                "Google Chrome",
                Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "Application" / "chrome.exe",
            ),
            (
                "Microsoft Edge",
                Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            ),
            (
                "Microsoft Edge",
                Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
            ),
        ]
        for label, path in candidates:
            if path.exists():
                return label, str(path)
    elif platform.system() == "Darwin":
        chrome_mac = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if chrome_mac.exists():
            return "Google Chrome", str(chrome_mac)
    return None


def detect_installed_software(
    runtimes: dict[str, DetectedRuntime] | None = None,
    existing_ids: set[str] | None = None,
) -> list[DetectedServer]:
    """Detect local developer tools & software and suggest matching MCP servers."""
    rt = runtimes if runtimes is not None else detect_runtimes()
    existing = existing_ids or set()
    has_npx = rt.get("npx", DetectedRuntime(name="npx", available=False)).available
    has_uvx = rt.get("uvx", DetectedRuntime(name="uvx", available=False)).available

    suggestions: list[DetectedServer] = []
    docs_dir = Path.home() / "Documents"
    default_fs_dir = str(docs_dir if docs_dir.exists() else Path.home())

    # 1. Local Filesystem MCP (universal)
    suggestions.append(
        DetectedServer(
            id="filesystem",
            name="Filesystem",
            category="installed_software",
            source="Local Filesystem",
            source_detail=default_fs_dir,
            description="Read, search, and manage files in an allowed local directory.",
            transport=TransportType.STDIO,
            command="npx",
            args=["-y", "@modelcontextprotocol/server-filesystem", default_fs_dir],
            already_added="filesystem" in existing,
            runtime_ready=has_npx,
            missing_runtime=None if has_npx else "npx (Node.js)",
        )
    )

    # 2. Git (if git is installed)
    git_path = shutil.which("git")
    if git_path:
        suggestions.append(
            DetectedServer(
                id="git",
                name="Git",
                category="installed_software",
                source="Git",
                source_detail=git_path,
                description="Inspect repositories, diffs, commits, and branches using local Git.",
                transport=TransportType.STDIO,
                command="uvx",
                args=["mcp-server-git"],
                already_added="git" in existing,
                runtime_ready=has_uvx,
                missing_runtime=None if has_uvx else "uvx (uv)",
            )
        )

    # 3. Chrome / Edge DevTools MCP (if browser is installed)
    browser = _find_browser_executable()
    if browser:
        browser_label, browser_path = browser
        suggestions.append(
            DetectedServer(
                id="chrome-devtools",
                name="Chrome DevTools",
                category="installed_software",
                source=browser_label,
                source_detail=browser_path,
                description="Control, inspect, and debug web pages using Chrome DevTools MCP.",
                transport=TransportType.STDIO,
                command="npx",
                args=["-y", "chrome-devtools-mcp@latest"],
                already_added="chrome-devtools" in existing,
                runtime_ready=has_npx,
                missing_runtime=None if has_npx else "npx (Node.js)",
            )
        )

    # 4. GitHub (if gh CLI is installed)
    gh_path = shutil.which("gh")
    if gh_path:
        suggestions.append(
            DetectedServer(
                id="github",
                name="GitHub",
                category="installed_software",
                source="GitHub CLI (gh)",
                source_detail=gh_path,
                description="Manage GitHub issues, pull requests, and repositories.",
                transport=TransportType.STDIO,
                command="npx",
                args=["-y", "@modelcontextprotocol/server-github"],
                env={"GITHUB_PERSONAL_ACCESS_TOKEN": ""},
                already_added="github" in existing,
                runtime_ready=has_npx,
                missing_runtime=None if has_npx else "npx (Node.js)",
                needs_configuration=True,
                configuration_hint="Set GITHUB_PERSONAL_ACCESS_TOKEN in Environment Variables before enabling.",
            )
        )

    # 5. Docker (if docker is installed)
    docker_path = shutil.which("docker")
    if docker_path:
        suggestions.append(
            DetectedServer(
                id="docker",
                name="Docker",
                category="installed_software",
                source="Docker",
                source_detail=docker_path,
                description="Manage local Docker containers, images, volumes, and compose stacks.",
                transport=TransportType.STDIO,
                command="uvx",
                args=["docker-mcp"],
                already_added="docker" in existing,
                runtime_ready=has_uvx,
                missing_runtime=None if has_uvx else "uvx (uv)",
            )
        )

    # 6. PostgreSQL (if psql is installed)
    psql_path = shutil.which("psql")
    if psql_path:
        suggestions.append(
            DetectedServer(
                id="postgres",
                name="PostgreSQL",
                category="installed_software",
                source="PostgreSQL (psql)",
                source_detail=psql_path,
                description="Inspect schemas and run read-only SQL queries against PostgreSQL.",
                transport=TransportType.STDIO,
                command="npx",
                args=[
                    "-y",
                    "@modelcontextprotocol/server-postgres",
                    "postgresql://localhost/postgres",
                ],
                already_added="postgres" in existing,
                runtime_ready=has_npx,
                missing_runtime=None if has_npx else "npx (Node.js)",
                needs_configuration=True,
                configuration_hint="Update the PostgreSQL connection string in Arguments.",
            )
        )

    # 7. SQLite (if sqlite3 is installed)
    sqlite_path = shutil.which("sqlite3")
    if sqlite_path:
        suggestions.append(
            DetectedServer(
                id="sqlite",
                name="SQLite",
                category="installed_software",
                source="SQLite",
                source_detail=sqlite_path,
                description="Query and analyze local SQLite databases.",
                transport=TransportType.STDIO,
                command="uvx",
                args=["mcp-server-sqlite", "--db-path", str(Path.home() / "database.db")],
                already_added="sqlite" in existing,
                runtime_ready=has_uvx,
                missing_runtime=None if has_uvx else "uvx (uv)",
                needs_configuration=True,
                configuration_hint="Update --db-path to point to your SQLite database file.",
            )
        )

    # 8. Web Fetch MCP (if uvx is available)
    if has_uvx:
        suggestions.append(
            DetectedServer(
                id="fetch",
                name="Web Fetch",
                category="installed_software",
                source="uvx (Python)",
                source_detail=rt["uvx"].path or "uvx",
                description="Fetch web pages and convert HTML content to clean Markdown.",
                transport=TransportType.STDIO,
                command="uvx",
                args=["mcp-server-fetch"],
                already_added="fetch" in existing,
                runtime_ready=True,
            )
        )

    # 9. Knowledge Graph Memory MCP (if npx is available)
    if has_npx:
        suggestions.append(
            DetectedServer(
                id="memory",
                name="Memory (Knowledge Graph)",
                category="installed_software",
                source="npx (Node.js)",
                source_detail=rt["npx"].path or "npx",
                description="Persistent local knowledge graph memory across conversations.",
                transport=TransportType.STDIO,
                command="npx",
                args=["-y", "@modelcontextprotocol/server-memory"],
                already_added="memory" in existing,
                runtime_ready=True,
            )
        )

    return suggestions


_UNINSTALLER_WORDS = (
    "unins",
    "uninstall",
    "setup",
    "updater",
    "update",
    "crashreporter",
    "helper",
    "ssh-askpass",
    "ssh-proxy",
    "make-data-folder",
    "elevate",
    "squirrel",
)

_IGNORED_SHORTCUT_WORDS = (
    "uninstall",
    "readme",
    "manual",
    "documentation",
    "help",
    "license",
    "release notes",
    "website",
    "homepage",
)

_IGNORED_DRIVE_ROOT_DIRS = {
    "$recycle.bin",
    "system volume information",
    "windows",
    "users",
    "perflogs",
    "programdata",
    "recovery",
    "msocache",
    "config.msi",
    "documents and settings",
    "downloads",
    "downloads backup",
    "temp",
    "tmp",
    "games",
    "steam",
    "steamlibrary",
    "video projects",
    "vm's",
    "vms",
    "recovered",
}

_WINDOWS_SYSTEM_UTILITY_NAMES = {
    "administrative tools",
    "character map",
    "click to do",
    "clock",
    "command prompt",
    "component services",
    "computer management",
    "control panel",
    "defragment and optimize drives",
    "disk cleanup",
    "event viewer",
    "file explorer",
    "get help",
    "get started",
    "iscsi initiator",
    "live captions",
    "magnifier",
    "microsoft copilot",
    "narrator",
    "odbc data sources (32-bit)",
    "odbc data sources (64-bit)",
    "on-screen keyboard",
    "performance monitor",
    "print management",
    "recovery drive",
    "registry editor",
    "remote desktop connection",
    "resource monitor",
    "run",
    "services",
    "settings",
    "snipping tool",
    "steps recorder",
    "system configuration",
    "system information",
    "task manager",
    "task scheduler",
    "voice access",
    "windows backup",
    "windows defender firewall with advanced security",
    "windows media player legacy",
    "windows memory diagnostic",
    "windows powershell",
    "windows powershell (x86)",
    "windows powershell ise",
    "windows powershell ise (x86)",
    "windows security",
    "windows tools",
    "xbox",
    "application verifier (wow)",
    "application verifier (x64)",
}

# Cache native MCP CLI probe results across rescans: exe_path -> (is_mcp, args)
_MCP_CLI_PROBE_CACHE: dict[str, tuple[bool, list[str]]] = {}


def _resolve_msi_shortcut(lnk_path: str) -> str | None:
    """Resolve a Windows Installer (MSI) advertised .lnk shortcut to its real executable."""
    if platform.system() != "Windows":
        return None
    try:
        msi = ctypes.windll.msi
        prod = ctypes.create_unicode_buffer(39)
        feat = ctypes.create_unicode_buffer(64)
        comp = ctypes.create_unicode_buffer(39)
        if msi.MsiGetShortcutTargetW(lnk_path, prod, feat, comp) != 0:
            return None
        if not prod.value or not comp.value:
            return None
        buf_len = ctypes.c_ulong(1024)
        buf = ctypes.create_unicode_buffer(1024)
        state = msi.MsiGetComponentPathW(prod.value, comp.value, buf, ctypes.byref(buf_len))
        if state > 0 and buf.value:
            return _clean_exe_candidate(buf.value)
    except Exception:
        return None
    return None


def _get_windows_fixed_drives() -> list[Path]:
    drives: list[Path] = []
    try:
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for idx in range(26):
            if bitmask & (1 << idx):
                root = f"{chr(65 + idx)}:\\"
                # DRIVE_FIXED == 3
                if ctypes.windll.kernel32.GetDriveTypeW(root) == 3:
                    drives.append(Path(root))
    except Exception:
        drives = [Path("C:\\")]
    return drives


def _scan_windows_drive_software_dirs() -> list[tuple[str, str, str]]:
    """Scan program folders across all fixed drives (including D:\\ArtCraft\\*, Program Files, etc.)."""
    discovered: list[tuple[str, str, str]] = []
    candidate_app_dirs: list[tuple[Path, str]] = []

    local_programs = Path.home() / "AppData" / "Local" / "Programs"
    if local_programs.is_dir():
        try:
            for sub in local_programs.iterdir():
                if sub.is_dir() and not sub.name.startswith("."):
                    candidate_app_dirs.append((sub, "AppData Programs"))
        except OSError:
            pass

    for drive in _get_windows_fixed_drives():
        for std_name in ("Program Files", "Program Files (x86)"):
            pf = drive / std_name
            if pf.is_dir():
                try:
                    for vendor_or_app in pf.iterdir():
                        if not vendor_or_app.is_dir() or vendor_or_app.name.startswith("."):
                            continue
                        candidate_app_dirs.append((vendor_or_app, f"{drive}{std_name}"))
                        # Also check 1 level deeper (e.g. Program Files\Blender Foundation\Blender 5.3)
                        try:
                            for child in vendor_or_app.iterdir():
                                if (
                                    child.is_dir()
                                    and not child.name.startswith(".")
                                    and child.name.lower() not in {"bin", "lib", "share", "resources", "locales"}
                                ):
                                    candidate_app_dirs.append((child, f"{drive}{std_name}"))
                        except OSError:
                            pass
                except OSError:
                    pass

        # Scan custom software directories on fixed drives (e.g. D:\ArtCraft\<App>)
        try:
            top_dirs = list(drive.iterdir())
        except OSError:
            continue
        for top in top_dirs:
            if not top.is_dir() or top.name.startswith("."):
                continue
            low = top.name.lower()
            if (
                low in _IGNORED_DRIVE_ROOT_DIRS
                or low in {"program files", "program files (x86)"}
                or "backup" in low
                or low.startswith("new folder")
            ):
                continue
            candidate_app_dirs.append((top, f"Drive {drive}"))
            try:
                for sub in top.iterdir():
                    if (
                        sub.is_dir()
                        and not sub.name.startswith(".")
                        and sub.name.lower() not in {"bin", "lib", "share", "resources", "locales"}
                    ):
                        candidate_app_dirs.append((sub, f"Drive {drive}{top.name}"))
            except OSError:
                pass

    for app_dir, source_label in candidate_app_dirs:
        exe = _find_exe_in_dir(app_dir, prefer_non_cli=True)
        if exe:
            discovered.append((app_dir.name, exe, source_label))

    return discovered


def _find_exe_in_dir(
    app_dir: Path,
    display_name: str | None = None,
    *,
    prefer_non_cli: bool = False,
) -> str | None:
    """Pick the main executable in an application folder."""
    try:
        if not app_dir.is_dir():
            return None
        search_dirs = [app_dir]
        bin_dir = app_dir / "bin"
        if bin_dir.is_dir():
            search_dirs.append(bin_dir)

        exes: list[Path] = []
        for d in search_dirs:
            try:
                exes.extend(
                    p
                    for p in d.iterdir()
                    if p.is_file()
                    and p.suffix.lower() == ".exe"
                    and not any(w in p.stem.lower() for w in _UNINSTALLER_WORDS)
                )
            except OSError:
                continue
    except OSError:
        return None

    if not exes:
        return None

    pool = [p for p in exes if not p.stem.lower().endswith("-cli")] if prefer_non_cli else exes
    if not pool:
        pool = exes

    if display_name:
        tokens = [t for t in re.split(r"[^a-z0-9]+", display_name.lower()) if len(t) >= 2]
        for exe in pool:
            stem = exe.stem.lower()
            if any(tok in stem for tok in tokens):
                return str(exe)
    else:
        dir_slug = re.sub(r"[^a-z0-9]+", "", app_dir.name.lower())
        for exe in pool:
            stem_slug = re.sub(r"[^a-z0-9]+", "", exe.stem.lower())
            if stem_slug == dir_slug or (dir_slug and dir_slug in stem_slug):
                return str(exe)

    return str(pool[0])


def _default_user_documents_dir() -> str:
    for candidate in (
        Path.home() / "OneDrive" / "Documents",
        Path.home() / "Documents",
        Path.home(),
    ):
        if candidate.is_dir():
            return str(candidate)
    return str(Path.home())


def _probe_single_cli_for_mcp(cli_exe: Path) -> tuple[bool, list[str]]:
    key = os.path.normcase(os.path.normpath(str(cli_exe)))
    if key in _MCP_CLI_PROBE_CACHE:
        return _MCP_CLI_PROBE_CACHE[key]

    stem_low = cli_exe.stem.lower()
    # Direct *-mcp.exe or mcp-*.exe binaries
    if stem_low.endswith("-mcp") or stem_low.startswith("mcp-"):
        mcp_flags: list[str] = []
        try:
            proc = subprocess.run(
                [str(cli_exe), "--help"],
                capture_output=True,
                text=True,
                timeout=2.5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            help_out = f"{proc.stdout}\n{proc.stderr}"
            if "--stdio" in help_out:
                mcp_flags = ["--stdio"]
        except Exception:
            pass
        res = (True, mcp_flags)
        _MCP_CLI_PROBE_CACHE[key] = res
        return res

    try:
        proc = subprocess.run(
            [str(cli_exe), "--help"],
            capture_output=True,
            text=True,
            timeout=3.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = f"{proc.stdout}\n{proc.stderr}"
        stem_pat = re.escape(cli_exe.stem)
        # Match '  mcp  ...', '<cli-name> mcp ...', or 'Model Context Protocol'
        if re.search(
            rf"(?im)(?:^\s*mcp\s+\S+|\b{stem_pat}(?:\.exe)?\s+mcp\b|model context protocol)",
            out,
        ):
            args = ["mcp"]
            # Check if 'mcp --help' supports/requires --automation-read-root / --automation-write-root
            try:
                sub_proc = subprocess.run(
                    [str(cli_exe), "mcp", "--help"],
                    capture_output=True,
                    text=True,
                    timeout=2.5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                sub_out = f"{sub_proc.stdout}\n{sub_proc.stderr}"
                if "--automation-read-root" in sub_out and "--automation-write-root" in sub_out:
                    root_dir = _default_user_documents_dir()
                    args.extend(
                        [
                            "--automation-read-root",
                            root_dir,
                            "--automation-write-root",
                            root_dir,
                        ]
                    )
            except Exception:
                pass
            res = (True, args)
            _MCP_CLI_PROBE_CACHE[key] = res
            return res
    except Exception:
        pass

    res = (False, [])
    _MCP_CLI_PROBE_CACHE[key] = res
    return res


def _detect_companion_capabilities(app: DetectedComputerApp) -> None:
    """Attach companion CLI and detect native MCP support for an installed application."""
    if app.executable.lower().startswith("shell:"):
        return
    exe_path = Path(app.executable)
    app_dir = exe_path.parent
    if not app_dir.is_dir():
        return

    try:
        sibling_exes = [
            p
            for p in app_dir.iterdir()
            if p.is_file()
            and p.suffix.lower() == ".exe"
            and not any(w in p.stem.lower() for w in _UNINSTALLER_WORDS)
        ]
    except OSError:
        return

    # 1. Check for *-cli.exe / *mcp*.exe candidates for Native MCP
    mcp_candidates = [
        p
        for p in sibling_exes
        if p.stem.lower().endswith("-cli") or "mcp" in p.stem.lower()
    ]
    for cand in mcp_candidates:
        is_mcp, mcp_args = _probe_single_cli_for_mcp(cand)
        if is_mcp:
            app.has_native_mcp = True
            app.mcp_command = str(cand)
            app.mcp_args = mcp_args
            app.cli_executable = str(cand)
            return

    # 2. Check for known companion CLI binaries (Blender, 7-Zip, FFmpeg, Inkscape, GIMP, etc.)
    by_name = {p.name.lower(): p for p in sibling_exes}
    if "blender.exe" in by_name:
        app.cli_executable = str(by_name["blender.exe"])
    elif "7z.exe" in by_name:
        app.cli_executable = str(by_name["7z.exe"])
    elif "ffmpeg.exe" in by_name:
        app.cli_executable = str(by_name["ffmpeg.exe"])
    elif mcp_candidates:
        app.cli_executable = str(mcp_candidates[0])
    elif exe_path.name.lower() in {"ffmpeg.exe", "7z.exe", "git.exe"}:
        app.cli_executable = str(exe_path)


def _clean_exe_candidate(raw: str | None) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    if "," in s:
        s = s.split(",", 1)[0].strip()
    s = s.strip('"').strip("'")
    if not s:
        return None
    p = Path(s)
    if p.suffix.lower() != ".exe":
        return None
    low_str = str(p).lower()
    if (
        "\\windows\\installer\\" in low_str
        or "\\windows\\systemapps\\" in low_str
        or "\\program files\\windowsapps\\" in low_str
        or "\\program files (x86)\\microsoft\\copilot\\" in low_str
    ):
        return None
    if any(w in p.stem.lower() for w in _UNINSTALLER_WORDS):
        return None
    try:
        if p.is_file():
            return str(p)
    except OSError:
        return None
    return None


def _find_exe_in_install_dir(install_dir: str | None, display_name: str) -> str | None:
    if not install_dir:
        return None
    return _find_exe_in_dir(Path(str(install_dir).strip().strip('"')), display_name)


def _scan_windows_start_menu_shortcuts() -> list[tuple[str, str, str]]:
    """Resolve Start Menu & Desktop .lnk shortcuts -> (display_name, exe_path, source)."""
    shortcut_dirs: list[tuple[str, Path]] = []
    progdata = os.environ.get("PROGRAMDATA")
    appdata = os.environ.get("APPDATA")
    public_dir = os.environ.get("PUBLIC")
    if progdata:
        shortcut_dirs.append(
            ("Start Menu", Path(progdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        )
    if appdata:
        shortcut_dirs.append(
            ("Start Menu", Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
        )
    shortcut_dirs.append(("Desktop", Path.home() / "Desktop"))
    if public_dir:
        shortcut_dirs.append(("Desktop", Path(public_dir) / "Desktop"))

    try:
        import win32com.client  # type: ignore[import-untyped]

        shell = win32com.client.Dispatch("WScript.Shell")
    except Exception:
        return []

    results: list[tuple[str, str, str]] = []
    for source_label, root in shortcut_dirs:
        if not root.is_dir():
            continue
        try:
            lnk_files = list(root.rglob("*.lnk"))
        except OSError:
            continue
        for lnk in lnk_files:
            stem_lower = lnk.stem.lower()
            if any(w in stem_lower for w in _IGNORED_SHORTCUT_WORDS):
                continue
            try:
                sc = shell.CreateShortCut(str(lnk))
                raw_target = str(getattr(sc, "Targetpath", "") or "")
                target = _clean_exe_candidate(raw_target)
                if not target and "\\windows\\installer\\" in raw_target.lower():
                    target = _resolve_msi_shortcut(str(lnk))
                if target:
                    results.append((lnk.stem.strip(), target, source_label))
            except Exception:
                continue
    return results


def _scan_windows_start_apps() -> list[tuple[str, str]]:
    """Query Windows Get-StartApps to discover UWP/Store/MSIX and registered Start apps."""
    try:
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Get-StartApps | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode != 0 or not res.stdout.strip():
            return []
        raw = json.loads(res.stdout)
        if isinstance(raw, dict):
            raw = [raw]
        if not isinstance(raw, list):
            return []
    except Exception:
        return []

    results: list[tuple[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or "").strip()
        app_id = str(item.get("AppID") or "").strip()
        if not name or not app_id:
            continue
        name_lower = name.lower()
        if any(w in name_lower for w in _IGNORED_SHORTCUT_WORDS):
            continue
        # Skip help/docs/web links
        lower_id = app_id.lower()
        if lower_id.endswith((".chm", ".url", ".html", ".htm", ".txt", ".pdf")):
            continue
        results.append((name, app_id))
    return results


def _scan_windows_computer_apps(
    previous_apps: list[DetectedComputerApp] | None = None,
) -> list[DetectedComputerApp]:
    found_by_key: dict[str, DetectedComputerApp] = {}
    seen_dirs: set[str] = set()
    seen_names: set[str] = set()
    used_ids: set[str] = set()

    def _unique_id(name: str) -> str:
        base = _slugify(name)
        candidate = base
        counter = 2
        while candidate in used_ids:
            candidate = f"{base[:58]}-{counter}"
            counter += 1
        used_ids.add(candidate)
        return candidate

    def _add_app(
        *,
        name: str,
        executable: str,
        source: str,
        publisher: str = "",
        version: str = "",
        dedupe_by_dir: bool = False,
    ) -> None:
        norm_key = os.path.normcase(os.path.normpath(executable))
        norm_name = re.sub(r"\s+", " ", name.strip().lower())
        norm_dir = (
            os.path.normcase(os.path.normpath(str(Path(executable).parent)))
            if not executable.lower().startswith("shell:")
            else ""
        )
        if norm_key in found_by_key or norm_name in seen_names:
            return
        if dedupe_by_dir and norm_dir and norm_dir in seen_dirs:
            return
        seen_names.add(norm_name)
        if norm_dir:
            seen_dirs.add(norm_dir)

        low_exe = executable.lower()
        is_sys = (
            norm_name in _WINDOWS_SYSTEM_UTILITY_NAMES
            or "\\windows\\system32\\" in low_exe
            or "\\windows\\syswow64\\" in low_exe
            or low_exe.startswith("shell:appsfolder\\microsoft.windows.")
            or low_exe.startswith("shell:appsfolder\\microsoft.autogenerated.")
            or low_exe.startswith("shell:appsfolder\\{1ac14e77-")
            or low_exe.startswith("shell:appsfolder\\{d65231b0-")
        )
        found_by_key[norm_key] = DetectedComputerApp(
            id=_unique_id(name),
            name=name.strip(),
            executable=executable,
            publisher=publisher,
            version=version,
            source=source,
            is_system_utility=is_sys,
        )

    # 1. Start Menu & Desktop shortcuts (including MSI shortcuts)
    for disp_name, exe_path, source_label in _scan_windows_start_menu_shortcuts():
        _add_app(name=disp_name, executable=exe_path, source=source_label)

    # 1b. Program folders across all fixed drives (C:\, D:\, Program Files, AppData\Local\Programs)
    for disp_name, exe_path, source_label in _scan_windows_drive_software_dirs():
        _add_app(name=disp_name, executable=exe_path, source=source_label, dedupe_by_dir=True)

    # 2. Windows Registry Uninstall & App Paths
    try:
        import winreg
    except ImportError:
        winreg = None  # type: ignore[assignment]

    if winreg is not None:
        def _read_str(key: Any, value_name: str) -> str:
            try:
                val, _ = winreg.QueryValueEx(key, value_name)
                return str(val).strip() if val is not None else ""
            except OSError:
                return ""

        def _read_int(key: Any, value_name: str) -> int:
            try:
                val, _ = winreg.QueryValueEx(key, value_name)
                return int(val)
            except (OSError, ValueError, TypeError):
                return 0

        uninstall_roots = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]

        for hkey, subkey_path in uninstall_roots:
            try:
                with winreg.OpenKey(hkey, subkey_path) as root_key:
                    count = winreg.QueryInfoKey(root_key)[0]
                    for i in range(count):
                        try:
                            sub_name = winreg.EnumKey(root_key, i)
                            with winreg.OpenKey(root_key, sub_name) as sk:
                                if _read_int(sk, "SystemComponent") == 1:
                                    continue
                                if _read_str(sk, "ParentKeyName"):
                                    continue
                                display_name = _read_str(sk, "DisplayName")
                                if not display_name:
                                    continue

                                exe = _clean_exe_candidate(_read_str(sk, "DisplayIcon"))
                                if not exe:
                                    exe = _find_exe_in_install_dir(
                                        _read_str(sk, "InstallLocation"), display_name
                                    )
                                if not exe:
                                    continue

                                _add_app(
                                    name=display_name,
                                    executable=exe,
                                    publisher=_read_str(sk, "Publisher"),
                                    version=_read_str(sk, "DisplayVersion"),
                                    source="Windows Registry",
                                )
                        except OSError:
                            continue
            except OSError:
                continue

        for hkey in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hkey, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths") as root_key:
                    count = winreg.QueryInfoKey(root_key)[0]
                    for i in range(count):
                        try:
                            sub_name = winreg.EnumKey(root_key, i)
                            with winreg.OpenKey(root_key, sub_name) as sk:
                                exe = _clean_exe_candidate(_read_str(sk, ""))
                                if not exe:
                                    continue
                                _add_app(
                                    name=Path(exe).stem,
                                    executable=exe,
                                    source="Windows App Paths",
                                )
                        except OSError:
                            continue
            except OSError:
                continue

    # 3. Windows Start Apps (Microsoft Store / UWP / MSIX apps)
    for app_name, app_id in _scan_windows_start_apps():
        if Path(app_id).suffix.lower() == ".exe" and Path(app_id).is_file():
            exe = _clean_exe_candidate(app_id)
            if exe:
                _add_app(name=app_name, executable=exe, source="Windows Start Apps")
        else:
            # UWP / MSIX / Shell AppUserModelID (launched via explorer.exe shell:AppsFolder\<AppID>)
            _add_app(
                name=app_name,
                executable=f"shell:AppsFolder\\{app_id}",
                source="Windows Store / Start Apps",
            )

    apps = list(found_by_key.values())

    prev_by_exe: dict[str, DetectedComputerApp] = {}
    if previous_apps:
        for prev in previous_apps:
            prev_by_exe[prev.executable.lower()] = prev

    to_probe: list[DetectedComputerApp] = []
    for app in apps:
        prev = prev_by_exe.get(app.executable.lower())
        if prev is not None and prev.version == app.version and prev.name == app.name:
            app.cli_executable = prev.cli_executable
            app.has_native_mcp = prev.has_native_mcp
            app.mcp_command = prev.mcp_command
            app.mcp_args = list(prev.mcp_args)
            app.is_system_utility = prev.is_system_utility
        else:
            to_probe.append(app)

    if to_probe:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_detect_companion_capabilities, to_probe))

    # Rank: 1) Native MCP apps, 2) CLI-capable creative/dev apps (Blender, FFmpeg, 7-Zip)
    def _sort_key(a: DetectedComputerApp) -> tuple[int, str]:
        tier = 0 if a.has_native_mcp else 1
        return (tier, a.name.lower())

    filtered = [
        a
        for a in apps
        if a.has_native_mcp or (a.cli_executable and not a.is_system_utility)
    ]
    return sorted(filtered, key=_sort_key)


def _scan_macos_computer_apps() -> list[DetectedComputerApp]:
    apps: list[DetectedComputerApp] = []
    seen: set[str] = set()
    for base in (Path("/Applications"), Path.home() / "Applications"):
        if not base.is_dir():
            continue
        for entry in sorted(base.glob("*.app")):
            app_id = _slugify(entry.stem)
            if app_id in seen:
                continue
            seen.add(app_id)
            apps.append(
                DetectedComputerApp(
                    id=app_id,
                    name=entry.stem,
                    executable=str(entry),
                    source="macOS Applications",
                )
            )
    return apps


def _scan_linux_computer_apps() -> list[DetectedComputerApp]:
    apps: list[DetectedComputerApp] = []
    seen: set[str] = set()
    dirs = [Path("/usr/share/applications"), Path.home() / ".local/share/applications"]
    for d in dirs:
        if not d.is_dir():
            continue
        for desktop in sorted(d.glob("*.desktop")):
            try:
                text = desktop.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            name = ""
            exec_cmd = ""
            for line in text.splitlines():
                if line.startswith("Name=") and not name:
                    name = line.split("=", 1)[1].strip()
                elif line.startswith("Exec=") and not exec_cmd:
                    exec_cmd = line.split("=", 1)[1].strip().split(" ", 1)[0]
            if not name or not exec_cmd:
                continue
            app_id = _slugify(name)
            if app_id in seen:
                continue
            seen.add(app_id)
            apps.append(
                DetectedComputerApp(
                    id=app_id,
                    name=name,
                    executable=exec_cmd,
                    source="Linux Desktop Entries",
                )
            )
    return apps


def scan_computer_software(
    existing_app_ids: set[str] | None = None,
    existing_server_ids: set[str] | None = None,
    previous_apps: list[DetectedComputerApp] | None = None,
) -> list[DetectedComputerApp]:
    """Scan installed desktop software on the user's computer."""
    sw_ids = existing_app_ids or set()
    srv_ids = existing_server_ids or set()
    system = platform.system()
    if system == "Windows":
        apps = _scan_windows_computer_apps(previous_apps=previous_apps)
    elif system == "Darwin":
        apps = _scan_macos_computer_apps()
    else:
        apps = _scan_linux_computer_apps()

    apps = [
        app
        for app in apps
        if app.has_native_mcp or (app.cli_executable and not app.is_system_utility)
    ]
    for app in apps:
        if app.has_native_mcp:
            app.already_added = app.id in srv_ids
        else:
            app.already_added = app.id in sw_ids or app.id in srv_ids
    return apps


def refresh_detected_added_flags(
    response: AutoDetectResponse,
    existing_ids: set[str] | None = None,
    existing_software_ids: set[str] | None = None,
) -> AutoDetectResponse:
    """Return a copy of a stored AutoDetectResponse with up-to-date already_added flags."""
    srv_ids = existing_ids or set()
    sw_ids = existing_software_ids or set()
    updated = response.model_copy(deep=True)
    updated.computer_apps = [
        app
        for app in updated.computer_apps
        if app.has_native_mcp or (app.cli_executable and not app.is_system_utility)
    ]
    for app in updated.computer_apps:
        if app.has_native_mcp:
            app.already_added = app.id in srv_ids
        else:
            app.already_added = app.id in sw_ids or app.id in srv_ids
    for srv in updated.existing_configs:
        srv.already_added = srv.id in srv_ids
    for srv in updated.software_suggestions:
        srv.already_added = srv.id in srv_ids
    return updated


def run_auto_detect(
    existing_ids: set[str] | None = None,
    existing_software_ids: set[str] | None = None,
    previous_result: AutoDetectResponse | None = None,
) -> AutoDetectResponse:
    """Run full auto-detection for runtimes, computer apps, existing MCP configs, and MCP templates."""
    existing = existing_ids or set()
    existing_sw = existing_software_ids or set()
    runtimes_map = detect_runtimes()
    computer_apps = scan_computer_software(
        existing_app_ids=existing_sw,
        existing_server_ids=existing,
        previous_apps=previous_result.computer_apps if previous_result else None,
    )
    existing_configs = detect_existing_mcp_configs(existing_ids=existing)
    software_suggestions = detect_installed_software(runtimes=runtimes_map, existing_ids=existing)
    return AutoDetectResponse(
        runtimes=list(runtimes_map.values()),
        computer_apps=computer_apps,
        existing_configs=existing_configs,
        software_suggestions=software_suggestions,
        cached=False,
        last_scanned_at=datetime.now(timezone.utc).isoformat(),
    )
