"""webos against a fake WebOsClient, and the MCP tool wrappers against patched do_* verbs."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock

import pytest
from aiowebostv import (
    WebOsTvCommandError,
    WebOsTvConnectionError,
    WebOsTvPairError,
    WebOsTvRegistrationError,
)

import tools
import webos
from inventory import DeviceError

DEV = {"name": "lg-a", "type": "webos", "ip": "192.0.2.2", "site": "home"}


class FakeTv:
    instances: ClassVar[list[FakeTv]] = []
    fail: type[BaseException] | BaseException | None = None

    def __init__(self, ip: str, key: str | None) -> None:
        self.client_key = "new-key"  # pragma: allowlist secret
        self.sent: list[tuple[str, Any]] = []
        self.tv_state = SimpleNamespace(
            is_on=True,
            is_screen_on=True,
            power_state={"state": "Active"},
            current_app_id="hdmi2",
            apps={"plex": {"title": "Plex"}, "abc": {}},
            media_state=True,
            muted=False,
            volume=7,
        )
        FakeTv.instances.append(self)

    async def connect(self) -> None:
        if FakeTv.fail:
            raise FakeTv.fail() if isinstance(FakeTv.fail, type) else FakeTv.fail

    async def disconnect(self) -> None:
        return None

    async def get_inputs(self) -> list[dict[str, str]]:
        return [{"id": "HDMI_2", "label": "Shield", "appId": "hdmi2"}]

    async def button(self, name: str) -> None:
        self.sent.append(("button", name))

    async def volume_up(self) -> None:
        self.sent.append(("volume_up", None))

    async def volume_down(self) -> None:
        self.sent.append(("volume_down", None))

    async def get_volume(self) -> int:
        return 41

    async def get_muted(self) -> bool:
        return False

    async def set_mute(self, value: bool) -> None:
        self.sent.append(("mute", value))

    async def power_off(self) -> None:
        self.sent.append(("power_off", None))

    async def set_input(self, input_id: str) -> None:
        self.sent.append(("input", input_id))

    async def launch_app(self, app_id: str) -> None:
        self.sent.append(("launch", app_id))

    async def send_message(self, text: str) -> None:
        self.sent.append(("toast", text))

    async def get_sound_output(self) -> str:
        return "external_arc"

    async def request(self, uri: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.sent.append((uri, payload))
        return {"settings": {"simplinkEnable": "on"}}


@pytest.fixture(autouse=True)
def fake_tv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    FakeTv.instances, FakeTv.fail = [], None
    monkeypatch.setattr(webos, "WebOsClient", FakeTv)
    monkeypatch.setattr(webos, "WEBOS_KEYS_FILE", tmp_path / "keys.json")
    monkeypatch.setattr(webos, "RETRY_DELAY_S", 0)


def go(coro: Any) -> Any:
    return asyncio.run(coro)


def paired() -> None:
    webos.write_key("lg-a", "k")


def test_keys_roundtrip() -> None:
    assert webos.read_keys() == {} and not webos.is_paired("lg-a")
    paired()
    assert webos.is_paired("lg-a")


def test_unpaired_call_is_refused_and_status_says_so() -> None:
    with pytest.raises(DeviceError, match="pairing pending"):
        go(webos.launch(DEV, "plex"))
    assert go(webos.status(DEV))["webos_state"] == "not_paired"


def test_pair_stores_key_and_reports_failure() -> None:
    assert go(webos.pair(DEV)) == {"paired": True}
    assert webos.read_keys()["lg-a"] == "new-key"
    FakeTv.fail = OSError
    with pytest.raises(DeviceError, match="pairing failed"):
        go(webos.pair(DEV))


def test_status_reports_unknown_configured_input() -> None:
    paired()
    body = go(webos.status({**DEV, "inputs": {"HDMI_2": "Shield", "HDMI_9": "X"}}))
    assert body["current_input"] == "HDMI_2" and body["volume"] == 7
    assert list(body["input_errors"]) == ["HDMI_9"]


def test_status_unreachable_after_retry() -> None:
    paired()
    FakeTv.fail = TimeoutError
    body = go(webos.status(DEV))
    assert body["webos_state"] == "unreachable" and len(FakeTv.instances) == 2


@pytest.mark.parametrize(
    "exc",
    [
        WebOsTvConnectionError("Timed out connecting to wss://192.0.2.2:3001/"),
        WebOsTvRegistrationError("Registration failed"),
    ],
)
def test_v2_connect_errors_are_retried_then_unreachable(exc: Exception) -> None:
    paired()
    FakeTv.fail = exc
    body = go(webos.status(DEV))
    assert body["webos_state"] == "unreachable" and len(FakeTv.instances) == 2


def test_handshake_close_is_retried_and_reports_standby() -> None:
    paired()
    FakeTv.fail = WebOsTvConnectionError(
        "Connection closed during handshake: CLOSE 1008"
    )
    body = go(webos.status(DEV))
    assert body["webos_state"] == "standby" and len(FakeTv.instances) == 2


@pytest.mark.parametrize(
    "exc", [WebOsTvPairError("Pairing failed"), WebOsTvCommandError("bad")]
)
def test_pair_and_command_errors_are_not_retried(exc: Exception) -> None:
    paired()
    FakeTv.fail = exc
    with pytest.raises(DeviceError, match=type(exc).__name__):
        go(webos.toast(DEV, "hi"))
    assert len(FakeTv.instances) == 1


def test_call_wraps_unexpected_errors() -> None:
    paired()
    FakeTv.fail = ValueError
    with pytest.raises(DeviceError, match="ValueError"):
        go(webos.toast(DEV, "hi"))


@pytest.mark.parametrize(
    "key,sent",
    [
        ("HOME", ("button", "HOME")),
        ("MEDIA_PLAY_PAUSE", ("button", "PAUSE")),
        ("VOLUME_UP", ("volume_up", None)),
        ("VOLUME_DOWN", ("volume_down", None)),
        ("VOLUME_MUTE", ("mute", True)),
        ("SLEEP", ("power_off", None)),
    ],
)
def test_send_key(key: str, sent: tuple[str, Any]) -> None:
    paired()
    result = go(webos.send_key(DEV, key))
    assert result["sent"] == key
    assert ("volume" in result) == key.startswith("VOLUME")
    assert FakeTv.instances[-1].sent == [sent]


def test_send_key_unmapped_and_wakeup_routes_to_wol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paired()
    with pytest.raises(DeviceError, match="unsupported_on_device"):
        go(webos.send_key(DEV, "NOPE"))
    wake = AsyncMock(return_value={"wol_sent": "x"})
    monkeypatch.setattr(webos, "wake", wake)
    assert go(webos.send_key(DEV, "WAKEUP")) == {"wol_sent": "x"}


def test_lists_and_switching() -> None:
    paired()
    assert [a["title"] for a in go(webos.list_apps(DEV))] == ["abc", "Plex"]
    assert go(webos.list_inputs(DEV))[0]["label"] == "Shield"
    assert go(webos.set_input(DEV, "HDMI_2")) == {"input": "HDMI_2"}
    for bad in ("", "HDMI_9"):
        with pytest.raises(DeviceError):
            go(webos.set_input(DEV, bad))
    assert go(webos.launch(DEV, "plex")) == {"launched": "plex"}
    with pytest.raises(DeviceError, match="not in the TV's app list"):
        go(webos.launch(DEV, "ghost"))
    assert go(webos.toast(DEV, " hello ")) == {"toast": "hello"}
    for bad in ("", "x" * 500):
        with pytest.raises(DeviceError):
            go(webos.toast(DEV, bad))


def test_audio_settings_reads_only() -> None:
    paired()
    assert go(webos.audio_settings(DEV)) == {
        "sound_output": "external_arc",
        "simplink": "on",
    }
    assert FakeTv.instances[0].sent == [
        (
            "settings/getSystemSettings",
            {"category": "other", "keys": ["simplinkEnable"]},
        )
    ]


def test_wake_preconditions(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(DeviceError, match="no valid mac"):
        go(webos.wake(DEV))
    dev = {**DEV, "mac": "aa:bb:cc:dd:ee:ff"}
    sites: dict[str, Any] = {}
    monkeypatch.setattr(webos, "load_sites", AsyncMock(side_effect=lambda: sites))
    with pytest.raises(DeviceError, match="no wol_relay"):
        go(webos.wake(dev))
    sites["home"] = {"wol_relay": "wol@relay"}
    monkeypatch.setattr(webos, "WOL_KEY", tmp_path / "missing-key")
    with pytest.raises(DeviceError, match="key missing"):
        go(webos.wake(dev))


def test_wake_runs_ssh_relay(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    key = tmp_path / "key"
    key.write_text("k")
    monkeypatch.setattr(webos, "WOL_KEY", key)
    monkeypatch.setattr(
        webos,
        "load_sites",
        AsyncMock(return_value={"home": {"wol_relay": "wol@relay"}}),
    )
    ssh = AsyncMock(return_value=(0, b"", ""))
    monkeypatch.setattr(webos, "run", ssh)
    dev = {**DEV, "mac": "aa:bb:cc:dd:ee:ff"}
    assert go(webos.wake(dev)) == {"wol_sent": "aa:bb:cc:dd:ee:ff", "via": "wol@relay"}
    assert ssh.await_args.args[-2:] == ("wol", "aa:bb:cc:dd:ee:ff")
    ssh.return_value = (255, b"", "refused")
    with pytest.raises(DeviceError, match="refused"):
        go(webos.wake(dev))


WRAPPERS = [
    ("webos_pair", "do_pair", {"device": "d"}),
    ("send_key", "do_key", {"device": "d", "key": "HOME"}),
    ("list_apps", "do_list_apps", {"device": "d"}),
    ("list_inputs", "do_list_inputs", {"device": "d"}),
    ("set_input", "do_set_input", {"device": "d", "input_id": "i"}),
    ("wake", "do_wake", {"device": "d"}),
    ("power", "do_power", {"device": "d", "state": "on"}),
    ("find_remote", "do_find_remote", {"device": "d"}),
    ("sleep_timer", "do_sleep_timer", {"device": "d"}),
    ("launch_app", "do_launch", {"device": "d", "app": "a"}),
    ("toast", "do_toast", {"device": "d", "message": "m"}),
    ("reboot", "do_reboot", {"device": "d"}),
    ("scan_site", "do_scan", {"site": "s"}),
    ("apply_baseline", "do_baseline", {"device": "d"}),
    ("lockdown", "do_lockdown", {"device": "d"}),
    ("health", "do_health", {"device": "d"}),
]


@pytest.mark.parametrize("wrapper,verb,args", WRAPPERS)
def test_mcp_wrappers_delegate(
    monkeypatch: pytest.MonkeyPatch, wrapper: str, verb: str, args: dict[str, Any]
) -> None:
    action = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(tools, verb, action)
    monkeypatch.setattr(tools, "load_devices", AsyncMock(return_value=[]))
    assert go(getattr(tools, wrapper)(**args)) == {"ok": True}
    action.assert_awaited_once()


def test_health_all_fans_out(monkeypatch: pytest.MonkeyPatch) -> None:
    action = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(tools, "do_health", action)
    devices = [{"name": "a", "ip": "192.0.2.1"}, {"name": "b", "ip": "192.0.2.2"}]
    monkeypatch.setattr(tools, "load_devices", AsyncMock(return_value=devices))
    assert go(tools.health("all")) == {"devices": [{"ok": True}, {"ok": True}]}


def test_local_wol_sends_magic_packet_without_relay_or_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", 0))
    rx.settimeout(2)
    monkeypatch.setattr(webos, "WOL_MODE", "local")
    monkeypatch.setattr(webos, "WOL_BROADCAST", "127.0.0.1")
    monkeypatch.setattr(webos, "WOL_PORT", rx.getsockname()[1])
    monkeypatch.setattr(webos, "load_sites", AsyncMock(return_value={}))
    ssh = AsyncMock(return_value=(0, b"", ""))
    monkeypatch.setattr(webos, "run", ssh)
    dev = {**DEV, "mac": "aa:bb:cc:dd:ee:ff"}
    try:
        assert go(webos.wake(dev)) == {
            "wol_sent": "aa:bb:cc:dd:ee:ff",
            "via": "local",
        }
        packet, _ = rx.recvfrom(512)
    finally:
        rx.close()
    assert packet == b"\xff" * 6 + bytes.fromhex("aabbccddeeff") * 16
    ssh.assert_not_called()


def test_local_wol_still_needs_a_valid_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webos, "WOL_MODE", "local")
    with pytest.raises(DeviceError, match="no valid mac"):
        go(webos.wake(DEV))


def test_relay_mode_is_the_default() -> None:
    assert webos.WOL_MODE == "relay"


def test_wol_via_names_the_path(monkeypatch: pytest.MonkeyPatch) -> None:
    assert webos.wol_via("wol@relay") == "wol@relay"
    monkeypatch.setattr(webos, "WOL_MODE", "local")
    assert webos.wol_via(None) == "local"


@pytest.mark.parametrize("screen_on", [True, False])
def test_toast_for_a_person_needs_the_screen_on(
    monkeypatch: pytest.MonkeyPatch, screen_on: bool
) -> None:
    class Tv(FakeTv):
        def __init__(self, ip: str, key: str | None) -> None:
            super().__init__(ip, key)
            self.tv_state.is_screen_on = screen_on

    monkeypatch.setattr(webos, "WebOsClient", Tv)
    paired()
    if screen_on:
        assert go(webos.toast(DEV, "hi", require_screen=True)) == {"toast": "hi"}
        return
    with pytest.raises(DeviceError, match="^screen_not_on"):
        go(webos.toast(DEV, "hi", require_screen=True))
    assert all(not tv.sent for tv in FakeTv.instances)
    # An agent's requested message keeps its old path.
    assert go(webos.toast(DEV, "hi")) == {"toast": "hi"}


@pytest.mark.parametrize(
    ("fail", "code"),
    [
        (webos.WebOsTvConnectionError(webos.HANDSHAKE_CLOSED), "screen_not_on"),
        (TimeoutError, "no_answer"),
    ],
)
def test_toast_for_a_person_says_when_a_standby_tv_does_not_take_it(
    fail: Any, code: str
) -> None:
    paired()
    FakeTv.fail = fail
    with pytest.raises(DeviceError, match=f"^{code}"):
        go(webos.toast(DEV, "hi", require_screen=True))


def test_toast_for_a_person_gives_up_before_the_panel_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Silent(FakeTv):
        async def connect(self) -> None:
            await asyncio.sleep(5)

    assert webos.PERSON_TOAST_TIMEOUT_S < 25
    monkeypatch.setattr(webos, "PERSON_TOAST_TIMEOUT_S", 0.05)
    monkeypatch.setattr(webos, "WebOsClient", Silent)
    paired()
    with pytest.raises(DeviceError, match="^no_answer"):
        go(webos.toast(DEV, "hi", require_screen=True))
    assert len(FakeTv.instances) == 1


@pytest.mark.parametrize("limit", [0.05, 5])
def test_toast_for_a_person_is_sent_once_and_unconfirmed_when_the_reply_is_lost(
    monkeypatch: pytest.MonkeyPatch, limit: float
) -> None:
    sent: list[str] = []

    class Mute(FakeTv):
        async def send_message(self, message: str) -> None:
            sent.append(message)
            if limit < 1:
                await asyncio.sleep(5)
            raise TimeoutError

    monkeypatch.setattr(webos, "PERSON_TOAST_TIMEOUT_S", limit)
    monkeypatch.setattr(webos, "RETRY_DELAY_S", 0)
    monkeypatch.setattr(webos, "WebOsClient", Mute)
    paired()
    with pytest.raises(DeviceError, match="^unconfirmed"):
        go(webos.toast(DEV, "hi", require_screen=True))
    assert sent == ["hi"]
