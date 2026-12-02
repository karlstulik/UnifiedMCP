from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from unified_mcp import startup
from unified_mcp.config_store import ConfigStore
from unified_mcp.manager import MCPServerManager
from unified_mcp.models import AppSettingsUpdateRequest
from unified_mcp.unified_server import create_unified_mcp_server
from unified_mcp.web import create_web_app


class _FakeRegKey:
    def __init__(self, store: dict[str, str], write_allowed: bool) -> None:
        self.store = store
        self.write_allowed = write_allowed

    def __enter__(self) -> "_FakeRegKey":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _FakeWinreg:
    HKEY_CURRENT_USER = object()
    KEY_READ = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, str]] = {}

    def OpenKey(self, root: Any, sub_key: str, reserved: int = 0, access: int = 1) -> _FakeRegKey:
        if sub_key not in self.keys:
            raise FileNotFoundError(sub_key)
        return _FakeRegKey(self.keys[sub_key], write_allowed=bool(access & self.KEY_SET_VALUE))

    def CreateKeyEx(
        self, root: Any, sub_key: str, reserved: int = 0, access: int = 2
    ) -> _FakeRegKey:
        bucket = self.keys.setdefault(sub_key, {})
        return _FakeRegKey(bucket, write_allowed=True)

    def QueryValueEx(self, key: _FakeRegKey, name: str) -> tuple[str, int]:
        if name not in key.store:
            raise FileNotFoundError(name)
        return key.store[name], self.REG_SZ

    def SetValueEx(
        self, key: _FakeRegKey, name: str, reserved: int, reg_type: int, value: str
    ) -> None:
        key.store[name] = value

    def DeleteValue(self, key: _FakeRegKey, name: str) -> None:
        if name not in key.store:
            raise FileNotFoundError(name)
        del key.store[name]


def test_startup_registry_enable_disable_and_minimized() -> None:
    fake_reg = _FakeWinreg()
    assert startup.get_start_on_boot(winreg_mod=fake_reg) is False

    enabled = startup.set_start_on_boot(True, minimized=False, winreg_mod=fake_reg)
    assert enabled is True
    assert startup.get_start_on_boot(winreg_mod=fake_reg) is True
    cmd = fake_reg.keys[startup.RUN_KEY_PATH][startup.APP_VALUE_NAME]
    assert "--minimized" not in cmd

    enabled_min = startup.set_start_on_boot(True, minimized=True, winreg_mod=fake_reg)
    assert enabled_min is True
    cmd_min = fake_reg.keys[startup.RUN_KEY_PATH][startup.APP_VALUE_NAME]
    assert "--minimized" in cmd_min

    disabled = startup.set_start_on_boot(False, winreg_mod=fake_reg)
    assert disabled is False
    assert startup.get_start_on_boot(winreg_mod=fake_reg) is False


def test_config_store_settings_persistence(tmp_path: Path) -> None:
    config_path = tmp_path / "mcp_servers.json"
    store = ConfigStore(config_path)

    defaults = store.get_settings()
    assert defaults.start_on_boot is False
    assert defaults.start_minimized is False
    assert defaults.auto_sync_ai_tools is True
    assert defaults.confirm_before_delete is True
    assert defaults.auto_refresh_interval_sec == 0

    updated = store.update_settings(
        AppSettingsUpdateRequest(
            start_on_boot=True,
            start_minimized=True,
            auto_sync_ai_tools=False,
            confirm_before_delete=False,
            auto_refresh_interval_sec=30,
        )
    )
    assert updated.start_on_boot is True
    assert updated.start_minimized is True
    assert updated.auto_sync_ai_tools is False
    assert updated.confirm_before_delete is False
    assert updated.auto_refresh_interval_sec == 30

    reloaded = ConfigStore(config_path).get_settings()
    assert reloaded == updated


@pytest.mark.asyncio
async def test_settings_api_get_put_and_ui_elements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_boot = {"enabled": False, "minimized": False}

    monkeypatch.setattr("unified_mcp.web.is_startup_supported", lambda: True)
    monkeypatch.setattr("unified_mcp.web.get_start_on_boot", lambda: fake_boot["enabled"])

    def fake_set_start_on_boot(enabled: bool, *, minimized: bool = False) -> bool:
        fake_boot["enabled"] = enabled
        fake_boot["minimized"] = minimized
        return enabled

    monkeypatch.setattr("unified_mcp.web.set_start_on_boot", fake_set_start_on_boot)

    config_path = tmp_path / "mcp_servers.json"
    store = ConfigStore(config_path)
    manager = MCPServerManager(store)
    mcp_server = create_unified_mcp_server(manager)
    app = create_web_app(manager, mcp_server, mount_mcp=False, manage_lifecycle=False)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.get("/api/settings")
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["start_on_boot"] is False
        assert d1["startup_supported"] is True

        r2 = await client.put(
            "/api/settings",
            json={
                "start_on_boot": True,
                "start_minimized": True,
                "auto_sync_ai_tools": False,
                "confirm_before_delete": False,
                "auto_refresh_interval_sec": 10,
            },
        )
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["start_on_boot"] is True
        assert d2["start_minimized"] is True
        assert d2["auto_sync_ai_tools"] is False
        assert d2["confirm_before_delete"] is False
        assert d2["auto_refresh_interval_sec"] == 10
        assert fake_boot == {"enabled": True, "minimized": True}

        r_html = await client.get("/")
        assert r_html.status_code == 200
        html = r_html.text
        assert 'id="optionsBtn"' in html
        assert 'id="optionsBackdrop"' in html
        assert 'id="optStartOnBoot"' in html
        assert 'id="optStartMinimized"' in html
        assert 'id="optAutoSync"' in html
        assert 'id="optConfirmDelete"' in html
        assert 'id="optAutoRefresh"' in html
