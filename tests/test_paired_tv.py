"""A Shield command also looks at the TV the Shield feeds: fixtures only, no device call."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from aiowebostv import WebOsTvConnectionError
from aiowebostv.exceptions import (
    WebOsTvCommandError,
    WebOsTvPairError,
    WebOsTvRegistrationError,
)

import adbops
import tools
import webos
from inventory import DeviceError

BOX = {"name": "box-a", "type": "shield", "ip": "192.0.2.1", "paired_tv": "lg-a"}
LONE = {"name": "box-b", "type": "shield", "ip": "192.0.2.2"}
LG = {"name": "lg-a", "type": "webos", "ip": "192.0.2.3"}
FIRE_BOX = {**BOX, "name": "box-c", "paired_tv": "fire-a"}
FIRE = {"name": "fire-a", "type": "firetv", "ip": "192.0.2.4"}
DEVICES = {d["name"]: d for d in (BOX, LONE, LG, FIRE_BOX, FIRE)}

HOME = "com.webos.app.home"
INPUTS = [
    {
        "id": "HDMI_2",
        "label": "HDMI2",
        "port": 2,
        "appId": "com.webos.app.hdmi2",
        "subList": [{"osdName": "SHIELD"}],
    },
    {
        "id": "HDMI_4",
        "label": "Game Console",
        "port": 4,
        "appId": "com.webos.app.hdmi4",
    },
]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def idle_boxes(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Every Shield is asleep; tests change reads to set the Fire TV."""
    reads: dict[str, str] = {
        "power": "mWakefulness=Awake",
        "focus": f"mCurrentFocus=Window{{1 u0 {tools.FIRE_LAUNCHER}/Main}}",
        "media": "have 0 sessions",
        "hdmi": "SHIELD",
        "state": "device",
        "box": "mWakefulness=Asleep",
    }

    async def get(name: str) -> dict[str, Any]:
        return DEVICES[name]

    async def load() -> list[dict[str, Any]]:
        return list(DEVICES.values())

    async def ready(dev: dict[str, Any], fresh: bool = False) -> tuple[str, str]:
        return dev["name"], reads["state"] if dev["name"] == "fire-a" else "device"

    async def read(serial: str, command: str) -> str:
        if serial != "fire-a":
            return reads["box"]
        if "mWakefulness" in command:
            return reads["power"]
        if "media_session" in command:
            return reads["media"]
        if "hdmi_control" in command:
            return (
                "mActiveRoutingPath: 0x1000\n"
                f"display_name: {reads['hdmi']} power_status: 0 physical_address: 0x1000"
            )
        return reads["focus"]

    monkeypatch.setattr(tools, "_tv_off", {}, raising=False)
    monkeypatch.setattr(tools, "get_device", get)
    monkeypatch.setattr(tools, "load_devices", load)
    monkeypatch.setattr(adbops, "adb_ready", ready)
    monkeypatch.setattr(adbops, "read", read)
    return reads


def lg(
    monkeypatch: pytest.MonkeyPatch,
    app: str = HOME,
    is_on: bool = True,
    connect: Exception | None = None,
    read: Exception | None = None,
) -> list[str]:
    calls: list[str] = []

    class Tv:
        tv_state = SimpleNamespace(is_on=is_on, current_app_id=app)

        def __init__(self, ip: str, key: str) -> None:
            pass

        async def connect(self) -> None:
            calls.append("connect")
            if connect:
                raise connect

        async def disconnect(self) -> None:
            return None

        async def get_inputs(self) -> list[dict[str, Any]]:
            if read:
                raise read
            return INPUTS

        async def get_media_foreground_app(self) -> list[dict[str, str]]:
            return []

    monkeypatch.setattr(webos, "read_keys", lambda: {"lg-a": "k"})
    monkeypatch.setattr(webos, "WebOsClient", Tv)
    return calls


def refusal(device: str = "box-a", force: bool = False) -> dict[str, Any] | None:
    return run(tools.in_use_refusal(device, force, paired=True))  # type: ignore[no-any-return]


def refused(device: str = "box-a") -> bool:
    body = refusal(device)
    return body is not None and body["error"].startswith("in_use")


@pytest.mark.parametrize(
    "off",
    [
        {"connect": WebOsTvConnectionError("no route")},
        {"is_on": False, "app": "com.webos.app.hdmi4"},
    ],
)
def test_an_off_tv_is_not_in_use(
    monkeypatch: pytest.MonkeyPatch, off: dict[str, Any]
) -> None:
    lg(monkeypatch, **off)
    assert refusal() is None


@pytest.mark.parametrize("app", ["com.webos.app.hdmi2", HOME])
def test_tv_on_the_shield_input_or_home_is_not_in_use(
    monkeypatch: pytest.MonkeyPatch, app: str
) -> None:
    lg(monkeypatch, app=app)
    assert refusal() is None


@pytest.mark.parametrize(
    "app", ["com.webos.app.hdmi4", "com.webos.app.livetv", "netflix", ""]
)
def test_tv_showing_something_else_is_in_use(
    monkeypatch: pytest.MonkeyPatch, app: str
) -> None:
    lg(monkeypatch, app=app)
    assert refused()


@pytest.mark.parametrize(
    "broken",
    [
        {"read": WebOsTvConnectionError("dropped")},
        {"connect": WebOsTvPairError("rejected")},
        {"connect": TimeoutError()},
    ],
)
def test_an_on_tv_that_cannot_be_read_is_in_use(
    monkeypatch: pytest.MonkeyPatch, broken: dict[str, Any]
) -> None:
    lg(monkeypatch, **broken)
    assert refused()


def test_no_paired_tv_reads_no_tv(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = lg(monkeypatch, app="netflix")
    assert refusal("box-b") is None
    assert calls == []


def test_force_skips_the_tv_read(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = lg(monkeypatch, app="netflix")
    assert refusal(force=True) is None
    assert calls == []


def test_each_direction_reads_the_other_device_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = lg(monkeypatch, app="com.webos.app.hdmi4")
    assert refused("box-a")
    assert calls == ["connect"]
    assert run(tools.in_use_refusal("lg-a", False, paired=True)) is None
    assert calls == ["connect", "connect"]


@pytest.mark.parametrize(
    ("change", "watched"),
    [
        ({"state": "offline"}, False),
        ({"power": "mWakefulness=Asleep"}, False),
        ({}, False),
        ({"focus": f" {adbops.PASSTHROUGH_PKG}/Main"}, False),
        ({"focus": f" {adbops.PASSTHROUGH_PKG}/Main", "hdmi": "Console"}, True),
        ({"focus": f" {adbops.PASSTHROUGH_PKG}/Main", "hdmi": ""}, True),
        ({"focus": " org.example.app/Main"}, True),
        ({"state": "unauthorized"}, True),
    ],
)
def test_fire_tv_paired_with_a_shield(
    idle_boxes: dict[str, str], change: dict[str, str], watched: bool
) -> None:
    idle_boxes.update(change)
    assert refused("box-c") is watched


@pytest.mark.parametrize("app", ["com.webos.app.hdmi4", "com.webos.app.hdmi2"])
def test_a_message_never_wakes_a_shield_under_another_input(
    monkeypatch: pytest.MonkeyPatch, app: str
) -> None:
    lg(monkeypatch, app=app)
    wake = tools._refuse_wake_while_paired_in_use(BOX)
    if app.endswith("hdmi2"):
        run(wake)
        return
    with pytest.raises(DeviceError, match="paired_in_use"):
        run(wake)


def _rejected() -> Exception:
    """What connect() raises when an on TV refuses a request made while connecting."""
    exc = WebOsTvConnectionError("subscribe failed")
    exc.__cause__ = WebOsTvCommandError("rejected")
    return exc


@pytest.mark.parametrize("error", [WebOsTvRegistrationError("try again"), _rejected()])
def test_an_on_tv_that_refuses_the_connection_is_in_use(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    lg(monkeypatch, connect=error)
    assert refused()


def test_an_input_that_is_not_named_shield_is_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lg(monkeypatch, app="com.webos.app.hdmi2")
    monkeypatch.setitem(INPUTS[0], "subList", [{"osdName": "Soundbar"}])
    assert refused()


@pytest.mark.parametrize(
    ("hangs", "watched"), [("connect", False), ("read", True), ("raises", False)]
)
def test_the_fire_tv_read_is_bounded(
    monkeypatch: pytest.MonkeyPatch, hangs: str, watched: bool
) -> None:
    monkeypatch.setattr(webos, "PLAY_STATE_TIMEOUT_S", 0.05)
    ready, read = adbops.adb_ready, adbops.read

    async def slow_ready(dev: dict[str, Any], fresh: bool = False) -> tuple[str, str]:
        if dev["name"] == "fire-a" and hangs == "connect":
            await asyncio.sleep(5)
        if dev["name"] == "fire-a" and hangs == "raises":
            raise DeviceError("no route to host")
        return await ready(dev, fresh)

    async def slow_read(serial: str, command: str) -> str:
        if serial == "fire-a" and hangs == "read":
            await asyncio.sleep(5)
        return await read(serial, command)

    monkeypatch.setattr(adbops, "adb_ready", slow_ready)
    monkeypatch.setattr(adbops, "read", slow_read)
    assert refused("box-c") is watched


def test_the_dropped_message_names_the_watched_tv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lg(monkeypatch, app="com.webos.app.hdmi4")
    with pytest.raises(DeviceError, match="device is asleep and lg-a, paired with it"):
        run(tools._refuse_wake_while_paired_in_use(BOX))


AWAKE = "mWakefulness=Awake"
BOOTING: list[dict[str, Any]] = [
    {"connect": WebOsTvRegistrationError("booting")},
    {"connect": TimeoutError()},
    {"app": ""},
]


def watched(dev: dict[str, Any] = BOX) -> bool:
    return run(tools._watched_tv(dev)) is not None


def woken_from_off(monkeypatch: pytest.MonkeyPatch, reads: dict[str, str]) -> None:
    """A check reads the LG off, then the box is woken."""
    lg(monkeypatch, is_on=False)
    assert not watched()
    reads["box"] = AWAKE


@pytest.mark.parametrize("state", BOOTING)
def test_the_tv_our_wake_turned_on_may_boot(
    monkeypatch: pytest.MonkeyPatch,
    idle_boxes: dict[str, str],
    state: dict[str, Any],
) -> None:
    woken_from_off(monkeypatch, idle_boxes)
    lg(monkeypatch, **state)
    assert not watched()


def test_another_input_refuses_inside_the_grace_and_ends_it(
    monkeypatch: pytest.MonkeyPatch, idle_boxes: dict[str, str]
) -> None:
    woken_from_off(monkeypatch, idle_boxes)
    lg(monkeypatch, app="com.webos.app.hdmi4")
    assert watched()
    lg(monkeypatch, app="")
    assert watched()


@pytest.mark.parametrize("spoil", ["asleep", "late", "person"])
def test_no_grace_without_a_recent_wake(
    monkeypatch: pytest.MonkeyPatch, idle_boxes: dict[str, str], spoil: str
) -> None:
    woken_from_off(monkeypatch, idle_boxes)
    if spoil == "asleep":
        idle_boxes["box"] = "mWakefulness=Asleep"
    elif spoil == "late":
        monkeypatch.setattr(tools, "TV_BOOT_GRACE_S", 0.0)
    else:
        tools.forget_opened("box-a")
    lg(monkeypatch, app="")
    assert watched()


def test_a_fire_tv_may_boot_after_our_wake(idle_boxes: dict[str, str]) -> None:
    idle_boxes["power"] = "mWakefulness=Asleep"
    assert not watched(FIRE_BOX)
    idle_boxes.update(box=AWAKE, state="authorizing")
    assert not watched(FIRE_BOX)


@pytest.mark.parametrize(("device", "refuses"), [("box-a", True), ("box-b", False)])
def test_find_remote_checks_the_tv_it_would_wake(
    monkeypatch: pytest.MonkeyPatch, device: str, refuses: bool
) -> None:
    calls = lg(monkeypatch, app="com.webos.app.hdmi4")

    async def buzz(name: str) -> dict[str, Any]:
        return {"launched": name}

    monkeypatch.setattr(tools, "do_find_remote", buzz)
    body = run(tools.find_remote(device))
    assert ("error" in body) is refuses
    assert calls == (["connect"] if refuses else [])


def test_a_message_to_an_awake_shield_reads_no_tv(
    monkeypatch: pytest.MonkeyPatch, idle_boxes: dict[str, str]
) -> None:
    calls = lg(monkeypatch, app="com.webos.app.hdmi4")
    idle_boxes["box"] = AWAKE
    run(tools._refuse_wake_while_paired_in_use(BOX))
    assert calls == []


def test_an_off_read_of_an_awake_shield_starts_no_grace(
    monkeypatch: pytest.MonkeyPatch, idle_boxes: dict[str, str]
) -> None:
    idle_boxes["box"] = AWAKE
    lg(monkeypatch, is_on=False)
    assert not watched()
    lg(monkeypatch, app="")
    assert watched()


@pytest.mark.parametrize("when", ["off read", "boot read"])
def test_a_shield_that_drops_off_adb_is_in_use(
    monkeypatch: pytest.MonkeyPatch, idle_boxes: dict[str, str], when: str
) -> None:
    async def gone(dev: dict[str, Any]) -> str:
        raise DeviceError("adb state is 'offline', not device")

    async def idle(dev: dict[str, Any]) -> bool:
        return False  # the in-use check read the box just before it dropped

    monkeypatch.setattr(tools, "device_busy", idle)
    if when == "boot read":
        woken_from_off(monkeypatch, idle_boxes)
        lg(monkeypatch, app="")
    else:
        lg(monkeypatch, is_on=False)
    monkeypatch.setattr(adbops, "require_device", gone)
    assert refused()
    assert tools._tv_off.keys() == ({"box-a"} if when == "boot read" else set())
