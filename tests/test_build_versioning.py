from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from unified_mcp import __version__
from unified_mcp.cli import parse_args as cli_parse_args
from unified_mcp.desktop import parse_args as desktop_parse_args

_BUILD_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "build.py"
_SPEC = importlib.util.spec_from_file_location("unified_mcp_build", _BUILD_SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
build_mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(build_mod)


def test_parse_semver_and_bump() -> None:
    assert build_mod.parse_semver("0.1.0") == (0, 1, 0)
    assert build_mod.bump_semver("0.1.0", "patch") == "0.1.1"
    assert build_mod.bump_semver("0.1.9", "minor") == "0.2.0"
    assert build_mod.bump_semver("1.2.3", "major") == "2.0.0"

    with pytest.raises(ValueError):
        build_mod.parse_semver("0.1")


def test_read_and_write_version(tmp_path: Path) -> None:
    init_file = tmp_path / "__init__.py"
    init_file.write_text('"""Doc."""\n\n__version__ = "0.1.0"\n', encoding="utf-8")

    assert build_mod.read_version(init_file) == "0.1.0"
    build_mod.write_version("1.4.2", init_file)
    assert build_mod.read_version(init_file) == "1.4.2"


def test_cli_and_desktop_version_flags(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as cli_exc:
        cli_parse_args(["--version"])
    assert cli_exc.value.code == 0
    assert __version__ in capsys.readouterr().out

    with pytest.raises(SystemExit) as desktop_exc:
        desktop_parse_args(["--version"])
    assert desktop_exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_build_main_bumps_patch_by_default(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(build_mod, "read_version", lambda: "0.1.0")

    assert build_mod.main(["--dry-run"]) == 0
    assert "0.1.1 (was 0.1.0)" in capsys.readouterr().out

    assert build_mod.main(["--no-bump", "--dry-run"]) == 0
    assert "0.1.0 (was 0.1.0)" in capsys.readouterr().out

    assert build_mod.main(["--bump", "minor", "--dry-run"]) == 0
    assert "0.2.0 (was 0.1.0)" in capsys.readouterr().out

    assert build_mod.main(["--version", "2.0.0", "--dry-run"]) == 0
    assert "2.0.0 (was 0.1.0)" in capsys.readouterr().out
