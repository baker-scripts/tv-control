"""Long-press OK: ADB command shape, routing, the in-use guard, and the panel button. No device is contacted."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

import adbops
import tools
import tvremote
from inventory import DeviceError

SHIELD = {"name": "shield-a", "type": "shield", "ip": "192.0.2.1", "port": 5555}
LG = {"name": "lg-a", "type": "webos", "ip": "192.0.2.9"}


def go(coro: Any) -> Any:
    return asyncio.run(coro)


def fake_adb(
    monkeypatch: pytest.MonkeyPatch, keyevent: tuple[int, bytes, str] = (0, b"", "")
) -> list[str]:
    calls: list[str] = []

    async def run(*argv: str, **_: Any) -> tuple[int, bytes, str]:
        line = " ".join(argv)
        calls.append(line)
        if "keyevent" in line:
            return keyevent
        return 0, b"device" if "get-state" in line else b"", ""

    monkeypatch.setattr(adbops, "run", run)
    monkeypatch.setattr(adbops, "_active", {})
    monkeypatch.setattr(adbops, "_ready", {})
    return calls


def test_adb_long_press_uses_keyevent_longpress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = fake_adb(monkeypatch)
    body = go(adbops.send_key_long(SHIELD, "DPAD_CENTER"))
    assert body == {"sent": "DPAD_CENTER", "long_press": True}
    assert "input keyevent --longpress KEYCODE_DPAD_CENTER" in calls[-1]


def test_adb_long_press_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_adb(monkeypatch, (1, b"", "bad"))
    with pytest.raises(DeviceError, match="long-press keyevent failed"):
        go(adbops.send_key_long(SHIELD, "DPAD_CENTER"))


def test_adb_long_press_refuses_other_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake_adb(monkeypatch)
    with pytest.raises(DeviceError, match="long press"):
        go(adbops.send_key_long(SHIELD, "SLEEP"))
    assert not any("keyevent" in c for c in calls)


def devices(monkeypatch: pytest.MonkeyPatch) -> None:
    async def get_device(name: str) -> dict[str, Any]:
        return SHIELD if name == "shield-a" else LG

    monkeypatch.setattr(tools, "get_device", get_device)


def test_do_key_long_press_routes_to_adb_long(monkeypatch: pytest.MonkeyPatch) -> None:
    devices(monkeypatch)
    sent = AsyncMock(return_value={"sent": "DPAD_CENTER", "long_press": True})
    plain = AsyncMock()
    monkeypatch.setattr(adbops, "send_key_long", sent)
    monkeypatch.setattr(adbops, "send_key_fast", plain)
    monkeypatch.setattr(tvremote, "send_key", plain)
    body = go(tools.do_key("shield-a", "OK", long_press=True))
    assert body["long_press"] is True
    sent.assert_awaited_once_with(SHIELD, "DPAD_CENTER")
    plain.assert_not_called()


def test_do_key_long_press_is_android_only(monkeypatch: pytest.MonkeyPatch) -> None:
    devices(monkeypatch)
    body = go(tools.do_key("lg-a", "OK", long_press=True))
    assert body["error"].startswith("unsupported_on_device")


def test_send_key_long_press_keeps_the_in_use_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    devices(monkeypatch)
    seen: list[bool] = []

    async def busy(device: str, force: bool, **_: Any) -> dict[str, Any] | None:
        seen.append(force)
        return None if force else {"device": device, "error": "in_use: watching"}

    do = AsyncMock(return_value={"sent": "DPAD_CENTER", "long_press": True})
    monkeypatch.setattr(tools, "write_gate", busy)
    monkeypatch.setattr(tools, "do_key", do)
    refused = go(tools.send_key("shield-a", "OK", long_press=True))
    assert refused["error"].startswith("in_use")
    do.assert_not_called()
    forced = go(tools.send_key("shield-a", "OK", long_press=True, force=True))
    assert forced["long_press"] is True and seen == [False, True]
    do.assert_awaited_once_with("shield-a", "OK", long_press=True)
