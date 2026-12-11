"""Held OK: Remote v2 START_LONG, wait, END_LONG; routing; the in-use guard. No device is contacted."""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import adbops
import tools
import tvremote
from inventory import DeviceError

SHIELD = {"name": "shield-a", "type": "shield", "ip": "192.0.2.1", "port": 5555}
FIRE = {"name": "fire-a", "type": "firetv", "ip": "192.0.2.3", "port": 5555}
LG = {"name": "lg-a", "type": "webos", "ip": "192.0.2.9"}


def go(coro: Any) -> Any:
    return asyncio.run(coro)


class Link:
    """Stands in for a ready Remote v2 connection and records each key with its time."""

    def __init__(self, fail_on: str = "") -> None:
        self.events: list[tuple[str, str, float]] = []
        self.fail_on = fail_on

    def send_key_command(self, key: str, direction: str = "SHORT") -> None:
        if direction == self.fail_on:
            raise ConnectionError("closed")
        self.events.append((key, direction, asyncio.get_running_loop().time()))


@pytest.fixture
def link(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Link:
    fake = Link()

    async def ready(dev: dict[str, Any]) -> Link:
        return fake

    monkeypatch.setattr(tvremote, "_ready", ready)
    return fake


def test_hold_sends_start_then_end_after_the_hold_time(link: Link) -> None:
    body = go(tvremote.send_key_long(SHIELD, "DPAD_CENTER", hold_s=0.2))
    assert [(k, d) for k, d, _ in link.events] == [
        ("DPAD_CENTER", "START_LONG"),
        ("DPAD_CENTER", "END_LONG"),
    ]
    assert link.events[1][2] - link.events[0][2] >= 0.2
    assert body == {
        "sent": "DPAD_CENTER",
        "long_press": True,
        "hold_ms": 200,
        "via": "remote",
    }


def test_default_hold_outlasts_the_android_long_press_timeout() -> None:
    assert tvremote.HOLD_S >= 1.0


def test_no_ready_link_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def none(dev: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(tvremote, "_ready", none)
    assert go(tvremote.send_key_long(SHIELD, "DPAD_CENTER", hold_s=0)) is None


def test_failed_start_falls_back_to_none(
    monkeypatch: pytest.MonkeyPatch, link: Link
) -> None:
    link.fail_on = "START_LONG"
    monkeypatch.setattr(tvremote, "_drop", lambda name: None)
    assert go(tvremote.send_key_long(SHIELD, "DPAD_CENTER", hold_s=0)) is None
    assert link.events == []


def test_lost_link_before_release_raises(
    monkeypatch: pytest.MonkeyPatch, link: Link
) -> None:
    link.fail_on = "END_LONG"
    dropped: list[str] = []
    monkeypatch.setattr(tvremote, "_drop", dropped.append)
    with pytest.raises(DeviceError, match="before the key release"):
        go(tvremote.send_key_long(SHIELD, "DPAD_CENTER", hold_s=0))
    assert dropped == ["shield-a"]


def test_release_is_sent_when_the_hold_is_cancelled(link: Link) -> None:
    async def scenario() -> None:
        task = asyncio.create_task(tvremote.send_key_long(SHIELD, "DPAD_CENTER", 5))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    go(scenario())
    assert [d for _, d, _ in link.events] == ["START_LONG", "END_LONG"]


def devices(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {"shield-a": SHIELD, "fire-a": FIRE}

    async def get_device(name: str) -> dict[str, Any]:
        return table.get(name, LG)

    monkeypatch.setattr(tools, "get_device", get_device)


def test_do_key_long_press_routes_to_the_remote_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    devices(monkeypatch)
    held = AsyncMock(return_value={"sent": "DPAD_CENTER", "long_press": True})
    plain = AsyncMock()
    monkeypatch.setattr(tvremote, "send_key_long", held)
    monkeypatch.setattr(tvremote, "send_key", plain)
    monkeypatch.setattr(adbops, "send_key_fast", plain)
    body = go(tools.do_key("shield-a", "OK", long_press=True))
    assert body["long_press"] is True
    held.assert_awaited_once_with(SHIELD, "DPAD_CENTER")
    plain.assert_not_called()


def test_do_key_long_press_without_a_link_refuses_and_sends_no_adb_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    devices(monkeypatch)
    plain = AsyncMock()
    monkeypatch.setattr(tvremote, "send_key_long", AsyncMock(return_value=None))
    monkeypatch.setattr(adbops, "send_key_fast", plain)
    monkeypatch.setattr(adbops, "send_key", plain)
    for name in ("shield-a", "fire-a"):
        body = go(tools.do_key(name, "OK", long_press=True))
        assert body["error"].startswith("unsupported_on_device")
    plain.assert_not_called()


def test_do_key_long_press_keeps_the_allow_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    devices(monkeypatch)
    held = AsyncMock()
    monkeypatch.setattr(tvremote, "send_key_long", held)
    body = go(tools.do_key("shield-a", "SLEEP", long_press=True))
    assert "not allowed" in body["error"]
    held.assert_not_called()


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
