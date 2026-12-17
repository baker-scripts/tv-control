"""Per-session play state in device_status, and unknown-device suggestions: no device is contacted."""

import asyncio
from typing import Any

import pytest
from test_adbops import SHIELD, ok
from test_adbops import install as install_adb

import adbops
import inventory
from inventory import DeviceError

# The grep in adbops.SESSIONS_READ keeps these lines from `dumpsys media_session`.
BEDROOM_SESSIONS = (
    "      package=org.smarttube.stable\n"
    "      active=true\n"
    "      state=PlaybackState {state=3, position=9921, buffered position=0, "
    "speed=1.0, updated=1234567, actions=823, custom actions=[], active item id=-1, error=null}\n"
    "      metadata: size=3, description=Sample Clip, Sample Channel, null\n"
    "      package=com.plexapp.android\n"
    "      active=true\n"
    "      state=PlaybackState {state=2, position=60000, buffered position=0, "
    "speed=0.0, updated=1200000, actions=823, custom actions=[], active item id=-1, error=null}\n"
    "      metadata: size=9, description=Sample Film, 1999, null\n"
    "      package=org.siloserver.silo\n"
    "      active=false\n"
    "      state=PlaybackState {state=1, position=0, buffered position=0, "
    "speed=0.0, updated=1100000, error=null}\n"
    "      metadata: null\n"
)
WINDOW = (
    "  mCurrentFocus=Window{85a u0 org.smarttube.stable/"
    "com.liskovsoft.smartyoutubetv2.tv.ui.main.MainActivity}\n"
)


def go(coro: Any) -> Any:
    return asyncio.run(coro)


def status_script(
    sessions: str = BEDROOM_SESSIONS,
) -> dict[str, tuple[int, bytes, str]]:
    return {
        "get-state": ok("device"),
        "mCurrentFocus": ok(WINDOW),
        "versionName": ok("    versionName=30.1\n"),
        "dumpsys media_session": ok(sessions),
    }


def test_parse_sessions_reads_position_and_speed() -> None:
    first, second, third = adbops.parse_sessions(BEDROOM_SESSIONS)
    assert (first["state"], first["position_ms"], first["speed"]) == (
        "playing",
        9921,
        1.0,
    )
    assert (second["state"], second["position_ms"]) == ("paused", 60000)
    assert (third["state"], third["position_ms"]) == ("stopped", 0)


def test_parse_sessions_without_position_reports_none() -> None:
    (only,) = adbops.parse_sessions(
        "      package=a.b\n      state=PlaybackState {state=3, error=null}\n"
    )
    assert only["state"] == "playing"
    assert only["position_ms"] is None and only["speed"] is None


def test_status_lists_every_session_with_the_foreground_one_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_adb(monkeypatch, status_script())
    body = go(adbops.status(SHIELD))
    assert body["playback"] == "playing"
    by_pkg = {s["package"]: s for s in body["sessions"]}
    assert set(by_pkg) == {
        "org.smarttube.stable",
        "com.plexapp.android",
        "org.siloserver.silo",
    }
    tube = by_pkg["org.smarttube.stable"]
    assert tube["foreground"] is True
    assert (tube["state"], tube["position_ms"], tube["title"]) == (
        "playing",
        9921,
        "Sample Clip",
    )
    assert by_pkg["com.plexapp.android"]["state"] == "paused"
    assert by_pkg["com.plexapp.android"]["foreground"] is False
    assert by_pkg["org.siloserver.silo"]["state"] == "stopped"
    assert [s["package"] for s in body["sessions"] if s["foreground"]] == [
        "org.smarttube.stable"
    ]


def test_status_marks_nothing_foreground_when_the_playing_app_is_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = status_script() | {"mCurrentFocus": ok("mCurrentFocus=null\n")}
    install_adb(monkeypatch, script)
    body = go(adbops.status(SHIELD))
    assert not any(s["foreground"] for s in body["sessions"])
    assert body["playback"] == "playing"


def test_status_with_no_sessions_is_idle_and_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_adb(monkeypatch, status_script(sessions=""))
    body = go(adbops.status(SHIELD))
    assert body["playback"] == "idle" and body["sessions"] == []


def test_status_paused_foreground_is_not_reported_playing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paused = BEDROOM_SESSIONS.replace("state=3", "state=2")
    install_adb(monkeypatch, status_script(sessions=paused))
    body = go(adbops.status(SHIELD))
    assert body["playback"] == "paused"
    tube = next(s for s in body["sessions"] if s["foreground"])
    assert tube["state"] == "paused"


DEVICES = [
    {
        "name": "guest-bedroom-shield",
        "label": "Guest Bedroom Shield",
        "ip": "192.0.2.10",
    },
    {"name": "guest-bedroom-tv", "label": "Guest Bedroom TV", "ip": "192.0.2.11"},
    {"name": "study-shield", "ip": "192.0.2.12"},
    {"name": "pending-box", "ip": "", "status": "pending"},
]


@pytest.fixture
def inventory_of(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load() -> list[dict[str, Any]]:
        return DEVICES

    monkeypatch.setattr(inventory, "load_devices", load)


@pytest.mark.usefixtures("inventory_of")
def test_unknown_device_error_suggests_and_lists_names() -> None:
    with pytest.raises(DeviceError) as err:
        go(inventory.get_device("bedroom"))
    message = str(err.value)
    assert "unknown device 'bedroom'" in message
    assert "did you mean guest-bedroom-shield, guest-bedroom-tv" in message
    assert "valid: guest-bedroom-shield, guest-bedroom-tv, study-shield" in message
    assert "pending-box" not in message


@pytest.mark.usefixtures("inventory_of")
def test_unknown_device_with_no_match_still_lists_valid_names() -> None:
    with pytest.raises(DeviceError) as err:
        go(inventory.get_device("garage"))
    message = str(err.value)
    assert "did you mean" not in message
    assert "valid: guest-bedroom-shield" in message


@pytest.mark.usefixtures("inventory_of")
def test_a_typo_suggests_the_close_name() -> None:
    with pytest.raises(DeviceError, match="did you mean study-shield"):
        go(inventory.get_device("studdy-shield"))


@pytest.mark.usefixtures("inventory_of")
def test_an_alias_never_resolves_to_a_device() -> None:
    """Suggesting is not resolving: a near name must not reach a device or its lock."""
    for name in ("bedroom", "GUEST-BEDROOM-SHIELD", "guest-bedroom"):
        with pytest.raises(DeviceError, match="unknown device"):
            go(inventory.get_device(name))
    assert go(inventory.get_device("guest-bedroom-shield"))["ip"] == "192.0.2.10"


def test_unknown_device_error_body_keeps_the_hint() -> None:
    body = DeviceError("unknown device 'x'; valid: a, b").body()
    assert "devices.yml" in body["cause"] and "list_devices" in body["next_step"]
