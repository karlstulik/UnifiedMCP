from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel, Field

from unified_mcp.models import LocalSoftwareConfig, ServerConfig

# Known file extensions created by common programs / ArtCraft suite.
# Keys are normalized program identifiers (lowercase, alphanumeric + hyphens).
PROGRAM_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "solidcraft": (".sc",),
    "cadcraft": (".cad", ".cadcraft", ".step", ".stp", ".dxf"),
    "deckcraft": (".deck", ".pptx", ".ppt"),
    "wordcraft": (".docx", ".doc", ".rtf", ".odt"),
    "gridcraft": (".xlsx", ".xls", ".csv", ".ods"),
    "pdfcraft": (".pdf",),
    "photocraft": (".psd", ".png", ".jpg", ".jpeg", ".webp"),
    "vectorcraft": (".svg", ".ai", ".eps"),
    "figcraft": (".fig",),
    "designcraft": (".design",),
    "anicraft": (".ani", ".gif", ".mp4", ".lottie"),
    "filmcraft": (".mp4", ".mov", ".mkv", ".avi", ".webm"),
    "soundcraft": (".wav", ".mp3", ".flac", ".ogg"),
    "effectcraft": (".fx",),
    "materialcraft": (".mat", ".mtl", ".sbsar"),
    "texturecraft": (".tex", ".exr", ".tga", ".dds"),
    "lightcraft": (".light", ".ies"),
    "fieldcraft": (".field",),
    "blender": (".blend",),
    "gimp": (".xcf",),
    "inkscape": (".svg",),
    "krita": (".kra",),
    "audacity": (".aup3", ".aup"),
    "7-zip": (".7z", ".zip"),
    "7z": (".7z", ".zip"),
    "obs": (".mkv", ".mp4"),
    "libreoffice-writer": (".docx", ".doc", ".odt"),
    "libreoffice-calc": (".xlsx", ".xls", ".ods"),
    "libreoffice-impress": (".pptx", ".ppt", ".odp"),
}

_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        "build",
        "dist",
        "$recycle.bin",
        "system volume information",
        "appdata",
    }
)

_PATH_ARG_KEYS = frozenset(
    {
        "path",
        "file",
        "file_path",
        "filepath",
        "output",
        "output_path",
        "save_path",
        "save_to",
        "dest",
        "destination",
        "target",
        "filename",
        "blend_file",
    }
)

_WIN_PATH_RE = re.compile(r"""[A-Za-z]:\\(?:[^\\/:*?"<>|\r\n]+\\)*[^\\/:*?"<>|\r\n]+""")
_POSIX_PATH_RE = re.compile(r"""/(?:[^/\0\s"'`]+/)+[^/\0\s"'`]+\.[A-Za-z0-9]{1,10}""")


class ProgramFileEntry(BaseModel):
    """Metadata for a file created by or associated with a program."""

    name: str
    path: str
    extension: str = ""
    size_bytes: int = 0
    created_at: str
    modified_at: str
    timestamp: float = Field(..., description="Unix timestamp used for newest-first sorting")
    source: str = Field(default="scan", description="'tracked' or 'scan'")


def _normalize_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")


def resolve_program_extensions(
    program_id: str,
    name: str = "",
    executable: str | None = None,
) -> tuple[str, ...]:
    """Return known file extensions for a program based on its id, name, or executable."""
    candidates: list[str] = [_normalize_key(program_id)]
    if name:
        candidates.append(_normalize_key(name))
    if executable:
        stem = Path(executable).stem
        candidates.append(_normalize_key(stem))
        for suffix in ("-cli", "_cli"):
            if stem.lower().endswith(suffix):
                candidates.append(_normalize_key(stem[: -len(suffix)]))

    for candidate in candidates:
        if not candidate:
            continue
        if candidate in PROGRAM_EXTENSIONS:
            return PROGRAM_EXTENSIONS[candidate]
        for key, exts in PROGRAM_EXTENSIONS.items():
            if candidate.startswith(f"{key}-") or candidate.startswith(key):
                return exts
    return ()


def default_user_search_roots() -> list[Path]:
    """Return existing standard user document directories to scan."""
    home = Path.home()
    candidates = [
        home / "OneDrive" / "Documents",
        home / "Documents",
        home / "Desktop",
        home / "Downloads",
    ]
    roots: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        try:
            if p.is_dir():
                norm = os.path.normcase(str(p.resolve()))
                if norm not in seen:
                    seen.add(norm)
                    roots.append(p)
        except OSError:
            continue
    return roots


def extract_cli_roots(args: list[str], cwd: str | None = None) -> list[Path]:
    """Extract directory roots from CLI args like --automation-write-root and cwd."""
    roots: list[Path] = []
    flag_names = {"--automation-write-root", "--automation-read-root", "--workspace", "--output-dir"}
    for idx, arg in enumerate(args):
        if arg in flag_names and idx + 1 < len(args):
            roots.append(Path(args[idx + 1]))
        else:
            for flag in flag_names:
                if arg.startswith(f"{flag}="):
                    roots.append(Path(arg.split("=", 1)[1]))
    if cwd:
        roots.append(Path(cwd))

    existing: list[Path] = []
    seen: set[str] = set()
    for p in roots:
        try:
            if p.is_dir():
                norm = os.path.normcase(str(p.resolve()))
                if norm not in seen:
                    seen.add(norm)
                    existing.append(p)
        except OSError:
            continue
    return existing


def _build_file_entry(path: Path, source: str) -> ProgramFileEntry | None:
    try:
        st = path.stat()
        if not path.is_file():
            return None
    except OSError:
        return None

    ts = float(st.st_mtime)
    created_iso = datetime.fromtimestamp(st.st_ctime, tz=timezone.utc).isoformat()
    modified_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
    return ProgramFileEntry(
        name=path.name,
        path=str(path),
        extension=path.suffix.lower(),
        size_bytes=int(st.st_size),
        created_at=created_iso,
        modified_at=modified_iso,
        timestamp=ts,
        source=source,
    )


def scan_files_for_extensions(
    roots: list[Path],
    extensions: tuple[str, ...],
    *,
    max_depth: int = 4,
    max_dirs: int = 400,
    limit: int = 20,
) -> list[ProgramFileEntry]:
    """Scan roots up to max_depth for files matching extensions, newest first."""
    if not extensions or not roots:
        return []
    ext_set = {e.lower() for e in extensions}
    entries: list[ProgramFileEntry] = []
    seen_files: set[str] = set()
    dirs_visited = 0

    def _walk(directory: Path, depth: int) -> None:
        nonlocal dirs_visited
        if depth > max_depth or dirs_visited >= max_dirs:
            return
        dirs_visited += 1
        try:
            with os.scandir(directory) as it:
                subdirs: list[Path] = []
                for entry in it:
                    name_lower = entry.name.lower()
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if name_lower not in _SKIP_DIR_NAMES and not name_lower.startswith("."):
                                subdirs.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            if Path(entry.name).suffix.lower() in ext_set:
                                norm = os.path.normcase(entry.path)
                                if norm not in seen_files:
                                    seen_files.add(norm)
                                    built = _build_file_entry(Path(entry.path), "scan")
                                    if built is not None:
                                        entries.append(built)
                    except OSError:
                        continue
                for sub in subdirs:
                    if dirs_visited >= max_dirs:
                        break
                    _walk(sub, depth + 1)
        except OSError:
            return

    for root in roots:
        _walk(root, 0)

    entries.sort(key=lambda item: item.timestamp, reverse=True)
    return entries[:limit]


class RecentFilesTracker:
    """Tracks files created via MCP/software tool calls and combines them with disk scans."""

    def __init__(
        self,
        history_path: str | Path,
        *,
        user_roots_provider: Any | None = None,
    ) -> None:
        self.history_path = Path(history_path).resolve()
        self._lock = threading.RLock()
        self._records: dict[str, list[dict[str, Any]]] = {}
        self._listeners: list[Callable[[], None]] = []
        self._version: int = 0
        self._user_roots_provider = user_roots_provider or default_user_search_roots
        self._load()

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def add_listener(self, callback: Callable[[], None]) -> None:
        """Register a callback invoked whenever a file is recorded."""
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[], None]) -> None:
        """Unregister a previously added file-change listener."""
        with self._lock:
            self._listeners = [cb for cb in self._listeners if cb != callback]

    def _notify_listeners(self) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb()
            except Exception:
                continue

    def _load(self) -> None:
        with self._lock:
            if not self.history_path.exists():
                self._records = {}
                return
            try:
                raw = json.loads(self.history_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._records = {
                        str(k): [r for r in v if isinstance(r, dict) and r.get("path")]
                        for k, v in raw.items()
                        if isinstance(v, list)
                    }
            except Exception:
                self._records = {}

    def _save_locked(self) -> None:
        try:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.history_path.with_suffix(self.history_path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._records, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.history_path)
        except OSError:
            pass

    def record_file(self, program_id: str, file_path: str | Path) -> bool:
        """Record an existing file path under a program ID and notify listeners."""
        try:
            resolved = Path(file_path).resolve()
            if not resolved.is_file():
                return False
        except OSError:
            return False

        norm = os.path.normcase(str(resolved))
        now = time.time()
        with self._lock:
            items = self._records.get(program_id, [])
            filtered = [r for r in items if os.path.normcase(str(r.get("path", ""))) != norm]
            filtered.insert(0, {"path": str(resolved), "recorded_at": now})
            self._records[program_id] = filtered[:50]
            self._save_locked()
            self._version += 1
        self._notify_listeners()
        return True

    def record_from_tool_call(
        self,
        program_id: str,
        arguments: dict[str, Any] | None,
        result_texts: list[str],
        *,
        search_roots: list[Path] | None = None,
    ) -> None:
        """Extract any existing file paths from tool arguments or outputs and record them."""
        candidates: list[str] = []

        if isinstance(arguments, dict):
            for key, val in arguments.items():
                if isinstance(val, str) and key.lower() in _PATH_ARG_KEYS:
                    candidates.append(val.strip())

        for text in result_texts:
            if not text:
                continue
            stripped = text.strip()
            if stripped.startswith("{") or stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                    self._collect_json_paths(parsed, candidates)
                except Exception:
                    pass
            candidates.extend(_WIN_PATH_RE.findall(text))
            candidates.extend(_POSIX_PATH_RE.findall(text))

        roots = search_roots or []
        for raw in candidates:
            if not raw:
                continue
            p = Path(raw)
            if p.is_absolute():
                self.record_file(program_id, p)
            else:
                for root in roots:
                    candidate = root / p
                    if candidate.is_file():
                        self.record_file(program_id, candidate)
                        break

    def _collect_json_paths(self, obj: Any, out: list[str]) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, str) and (
                    k.lower() in _PATH_ARG_KEYS or k.lower().endswith("_file") or k.lower().endswith("_path")
                ):
                    out.append(v.strip())
                elif isinstance(v, (dict, list)):
                    self._collect_json_paths(v, out)
        elif isinstance(obj, list):
            for item in obj:
                self._collect_json_paths(item, out)

    def _get_tracked_entries(self, program_id: str) -> list[ProgramFileEntry]:
        with self._lock:
            records = list(self._records.get(program_id, []))
        entries: list[ProgramFileEntry] = []
        for rec in records:
            p = Path(str(rec.get("path", "")))
            built = _build_file_entry(p, "tracked")
            if built is not None:
                entries.append(built)
        return entries

    def list_files_for_server(self, config: ServerConfig, limit: int = 20) -> list[ProgramFileEntry]:
        roots = extract_cli_roots(config.args, config.cwd)
        for r in self._user_roots_provider():
            if r not in roots:
                roots.append(r)
        extensions = resolve_program_extensions(config.id, config.name, config.command)
        return self._merge_files(config.id, roots, extensions, limit=limit)

    def list_files_for_software(
        self, config: LocalSoftwareConfig, limit: int = 20
    ) -> list[ProgramFileEntry]:
        roots = extract_cli_roots(config.default_args, config.cwd)
        for r in self._user_roots_provider():
            if r not in roots:
                roots.append(r)
        extensions = resolve_program_extensions(config.id, config.name, config.executable)
        return self._merge_files(config.id, roots, extensions, limit=limit)

    def _merge_files(
        self,
        program_id: str,
        roots: list[Path],
        extensions: tuple[str, ...],
        *,
        limit: int,
    ) -> list[ProgramFileEntry]:
        tracked = self._get_tracked_entries(program_id)
        scanned = scan_files_for_extensions(roots, extensions, limit=limit * 2)

        by_norm: dict[str, ProgramFileEntry] = {}
        for item in tracked:
            by_norm[os.path.normcase(item.path)] = item
        for item in scanned:
            norm = os.path.normcase(item.path)
            if norm not in by_norm:
                by_norm[norm] = item

        merged = sorted(by_norm.values(), key=lambda f: f.timestamp, reverse=True)
        return merged[:limit]
