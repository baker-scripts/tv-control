"""open_app, go_home, and play_title with a fake screen: no device is contacted."""

import asyncio
from typing import Any

import pytest

import adbops
import plexnow
import tools
from inventory import DeviceError

SHIELD = {"name": "shield-a", "type": "shield", "ip": "192.0.2.1", "port": 5555}
FIRE = {"name": "fire-a", "type": "firestick", "ip": "192.0.2.3", "port": 5555}
LG = {"name": "lg-a", "type": "webos", "ip": "192.0.2.2"}
PLEX = "com.plexapp.android"
SILO = "org.siloserver.silo"
SILO_ID = "movie-tmdb-123"
DREAM = "com.neilturner.aerialviews"
MID = "a" * 40


def go(coro: Any) -> Any:
    return asyncio.run(coro)


class Screen:
    """Fake device: launches and VIEW intents change the package in front after `lag` reads."""

    def __init__(self, front: str = tools.SHIELD_HOME_APP, lag: int = 1) -> None:
        self.front = front
        self.pending: str | None = None
        self.lag = lag
        self.state = "none"
        self.play_after_view = "playing"
        self.title = "The Matrix"
        self.title_after_view: str | None = None
        self.calls: list[str] = []
        # Screensaver: while dreaming the dream app stays in front and launches wait behind it.
        self.awake = True
        self.wakes = True

    async def current_screen(
        self, dev: dict[str, Any], focus: bool = True
    ) -> dict[str, Any]:
        self.calls.append("screen")
        if self.pending and self.awake:
            self.lag -= 1
            if self.lag <= 0:
                self.front, self.pending = self.pending, None
        front = self.front if self.awake else DREAM
        sessions = [{"package": front, "state": self.state, "title": self.title}]
        return {
            "package": front,
            "awake": self.awake,
            "wakefulness": "Awake" if self.awake else "Dreaming",
            "sessions": sessions,
            "playing": self.state == "playing",
        }

    async def send_key(self, dev: dict[str, Any], key: str) -> dict[str, Any]:
        self.calls.append(f"key {key}")
        if key == "WAKEUP" and self.wakes:
            self.awake = True
        return {"sent": key}

    async def launch(self, dev: dict[str, Any], pkg: str) -> dict[str, Any]:
        self.calls.append(f"launch {pkg}")
        self.pending = pkg
        return {"launched": pkg, "via": "monkey"}

    async def view(self, dev: dict[str, Any], uri: str, pkg: str) -> dict[str, Any]:
        self.calls.append(f"view {uri} {pkg}")
        self.pending = pkg
        self.state = self.play_after_view
        self.title = self.title_after_view or self.title
        return {"started": uri}


@pytest.fixture
def screen(monkeypatch: pytest.MonkeyPatch) -> Screen:
    fake = Screen()
    devices = {d["name"]: d for d in (SHIELD, FIRE, LG)}

    async def get_device(name: str) -> dict[str, Any]:
        if name not in devices:
            raise DeviceError(f"unknown device {name!r}")
        return devices[name]

    async def denied() -> list[str]:
        return ["netflix"]

    async def screen_fn(dev: dict[str, Any], focus: bool = True) -> dict[str, Any]:
        return await fake.current_screen(dev, focus)

    monkeypatch.setattr(tools, "get_device", get_device)
    monkeypatch.setattr(tools, "load_denied_apps", denied)
    monkeypatch.setattr(adbops, "current_screen", screen_fn)
    monkeypatch.setattr(adbops, "launch", fake.launch)
    monkeypatch.setattr(adbops, "view_uri", fake.view)
    monkeypatch.setattr(adbops, "send_key", fake.send_key)
    monkeypatch.setattr(tools, "CONFIRM_POLL_S", 0)
    monkeypatch.setattr(tools, "_opened", {})
    return fake


def test_open_app_confirms_the_app_is_in_front(screen: Screen) -> None:
    body = go(tools.do_open_app("shield-a", PLEX))
    assert body["confirmed"] is True and body["package"] == PLEX
    assert tools._opened["shield-a"][0] == PLEX
    assert f"launch {PLEX}" in screen.calls
    assert "key WAKEUP" not in screen.calls


def test_open_app_wakes_a_dreaming_device_before_the_launch(screen: Screen) -> None:
    screen.awake = False
    body = go(tools.do_open_app("shield-a", PLEX))
    assert body["confirmed"] is True and body["package"] == PLEX
    assert screen.calls.index("key WAKEUP") < screen.calls.index(f"launch {PLEX}")


def test_confirm_wait_is_longer_after_a_wake(
    screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "CONFIRM_TIMEOUT_S", 0)
    monkeypatch.setattr(tools, "WOKE_CONFIRM_TIMEOUT_S", 5)
    screen.awake = False
    screen.lag = 3
    assert go(tools.do_open_app("shield-a", PLEX))["confirmed"] is True


def test_device_that_stays_asleep_reports_not_awake(
    screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "WAKE_TIMEOUT_S", 0)
    screen.awake = False
    screen.wakes = False
    body = go(tools.do_open_app("shield-a", PLEX))
    assert "not_awake" in body["error"]
    assert f"launch {PLEX}" not in screen.calls


@pytest.mark.parametrize(
    "call",
    [
        lambda: tools.do_go_home("shield-a"),
        lambda: tools.do_play_title("shield-a", MID, "1"),
        lambda: tools.do_navigate("shield-a", "DPAD_DOWN", tools.SHIELD_HOME_APP),
    ],
)
def test_navigation_verbs_wake_a_dreaming_device_first(
    screen: Screen, call: Any
) -> None:
    screen.awake = False
    body = go(call())
    assert "error" not in body, body
    assert screen.calls[1] == "key WAKEUP"


def test_open_app_errors_when_the_app_never_comes_to_front(
    screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "CONFIRM_TIMEOUT_S", 0)
    screen.lag = 99
    body = go(tools.do_open_app("shield-a", PLEX))
    assert "not_confirmed" in body["error"] and tools.SHIELD_HOME_APP in body["error"]


def test_open_app_refuses_netflix_before_any_device_call(screen: Screen) -> None:
    body = go(tools.do_open_app("shield-a", "com.netflix.ninja"))
    assert "denylist" in body["error"] and screen.calls == []


def test_open_app_is_android_only(screen: Screen) -> None:
    assert "unsupported" in go(tools.do_open_app("lg-a", "plex"))["error"]


def test_go_home_opens_projectivy_and_confirms(screen: Screen) -> None:
    screen.front = PLEX
    body = go(tools.do_go_home("shield-a"))
    assert body["confirmed"] is True and body["package"] == tools.SHIELD_HOME_APP


def test_play_title_builds_the_deep_link_and_waits_for_playback(screen: Screen) -> None:
    body = go(tools.do_play_title("shield-a", MID, "12345"))
    uri = f"plex://server://{MID}/com.plexapp.plugins.library/library/metadata/12345?autoPlay=1"
    assert screen.calls[:3] == ["screen", "screen", f"view {uri} {PLEX}"]
    assert body["playing"] is True and body["title"] == "The Matrix"


@pytest.mark.parametrize(
    "content_id",
    [
        SILO_ID,
        "episode-imdb-tt123-0-1",
        "local-" + "ab" * 14,
        "123456789012345678",
        "aabbccdd-eeff-1234-5678-aabbccddeeff",
    ],
)
def test_play_silo_title_on_firestick(screen: Screen, content_id: str) -> None:
    body = go(tools.play_silo_title("fire-a", content_id, force=True))
    uri = f"silo://play/{content_id}"
    assert f"view {uri} {SILO}" in screen.calls
    assert body["playing"] is True and body["title"] == "The Matrix"


@pytest.mark.parametrize(
    "content_id",
    [
        "",
        "movie-tmdb-123\n",
        "movie-tmdb-123?x=1",
        "movie-tmdb-123%2F",
        "../123",
        "a;id",
    ],
)
def test_play_silo_title_validates_id(screen: Screen, content_id: str) -> None:
    body = go(tools.do_play_silo_title("fire-a", content_id))
    assert "content_id" in body["error"] and screen.calls == []


@pytest.mark.parametrize("old_state", ["playing", "paused"])
def test_play_silo_title_refuses_stale_playback(
    screen: Screen, monkeypatch: pytest.MonkeyPatch, old_state: str
) -> None:
    monkeypatch.setattr(tools, "PLAY_TIMEOUT_S", 0)
    screen.front, screen.state = SILO, old_state
    body = go(tools.do_play_silo_title("fire-a", SILO_ID))
    assert "not_playing" in body["error"]


def test_play_silo_title_confirms_a_change_from_an_older_title(screen: Screen) -> None:
    screen.front, screen.state = SILO, "paused"
    screen.title_after_view = "Heat"
    body = go(tools.do_play_silo_title("fire-a", SILO_ID))
    assert body["playing"] is True and body["title"] == "Heat"


def test_play_silo_title_force_keeps_app_policy(
    screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def denied() -> list[str]:
        return [SILO]

    monkeypatch.setattr(tools, "load_denied_apps", denied)
    body = go(tools.play_silo_title("fire-a", SILO_ID, force=True))
    assert "denylist" in body["error"] and screen.calls == []


def test_play_silo_title_waits_for_silo_not_plex(
    screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "PLAY_TIMEOUT_S", 0)
    screen.front, screen.state, screen.lag = PLEX, "playing", 2
    body = go(tools.do_play_silo_title("fire-a", SILO_ID))
    assert "not_playing" in body["error"]


@pytest.mark.parametrize("device", ["shield-a", "fire-a"])
def test_play_title_carries_a_view_offset_in_the_deep_link(
    screen: Screen, device: str
) -> None:
    body = go(tools.do_play_title(device, MID, "12345", view_offset_ms=1825000))
    uri = (
        f"plex://server://{MID}/com.plexapp.plugins.library/library/metadata/12345"
        "?viewOffset=1825000&autoPlay=1"
    )
    assert screen.calls[:3] == ["screen", "screen", f"view {uri} {PLEX}"]
    assert body["playing"] is True


@pytest.mark.parametrize("offset", [-1, 24 * 3600 * 1000 + 1, 1.5, "1000", True])
def test_play_title_refuses_a_bad_view_offset(screen: Screen, offset: Any) -> None:
    body = go(tools.do_play_title("shield-a", MID, "12345", view_offset_ms=offset))
    assert "view_offset_ms" in body["error"] and screen.calls == []


def test_play_title_errors_when_playback_never_starts(
    screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tools, "PLAY_TIMEOUT_S", 0)
    screen.play_after_view = "paused"
    body = go(tools.do_play_title("shield-a", MID, "12345"))
    assert "not_playing" in body["error"]


@pytest.mark.parametrize(
    ("mid", "key"),
    [("bad'id", "1"), (MID, "12a"), ("", "1"), (MID, ""), (MID + "/x", "1")],
)
def test_play_title_validates_ids(screen: Screen, mid: str, key: str) -> None:
    body = go(tools.do_play_title("shield-a", mid, key))
    assert "error" in body and screen.calls == []


@pytest.mark.parametrize(
    "call",
    [
        lambda: tools.open_app("shield-a", PLEX),
        lambda: tools.go_home("shield-a"),
        lambda: tools.play_title("shield-a", MID, "1"),
        lambda: tools.play_silo_title("fire-a", SILO_ID),
    ],
)
def test_navigation_tools_keep_the_in_use_refusal(
    monkeypatch: pytest.MonkeyPatch, screen: Screen, call: Any
) -> None:
    async def busy(
        device: str, force: bool, paired: bool = False
    ) -> dict[str, Any] | None:
        return None if force else {"device": device, "error": "in_use: watching"}

    monkeypatch.setattr(tools, "in_use_refusal", busy)
    assert "in_use" in go(call())["error"]
    assert screen.calls == []


def test_view_uri_quotes_the_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def fake_run(*argv: str, **_: Any) -> tuple[int, bytes, str]:
        calls.append(" ".join(argv))
        return 0, b"device" if "get-state" in argv else b"Starting: Intent", ""

    monkeypatch.setattr(adbops, "run", fake_run)
    monkeypatch.setattr(adbops, "_active", {})
    monkeypatch.setattr(adbops, "_ready", {})
    go(adbops.view_uri(SHIELD, "plex://a?b=1", PLEX))
    assert calls[-1].endswith(
        "shell am start -a android.intent.action.VIEW -d 'plex://a?b=1' -p com.plexapp.android"
    )
    with pytest.raises(DeviceError, match="invalid deep link"):
        go(adbops.view_uri(SHIELD, "plex://a';reboot", PLEX))


def _plex_already(screen: Screen, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    """Plex in front with an older title, and no Plex server session to identify it."""

    async def nothing(names: list[str | None]) -> None:
        return None

    async def names(dev: dict[str, Any]) -> list[str | None]:
        return ["shield-a"]

    monkeypatch.setattr(plexnow, "session_for_device", nothing)
    monkeypatch.setattr(tools, "plex_names", names)
    monkeypatch.setattr(tools, "PLAY_TIMEOUT_S", 0)
    screen.front, screen.state = PLEX, state


@pytest.mark.parametrize("state", ["buffering", "connecting", "skipping_to_next"])
def test_play_title_rejects_a_title_that_is_still_loading(
    screen: Screen, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    monkeypatch.setattr(tools, "PLAY_TIMEOUT_S", 0)
    screen.play_after_view = state
    assert "not_playing" in go(tools.do_play_title("shield-a", MID, "1"))["error"]


@pytest.mark.parametrize("state", ["playing", "paused"])
def test_play_title_rejects_an_older_show_that_stays_on(
    screen: Screen, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    _plex_already(screen, monkeypatch, state)
    body = go(tools.do_play_title("shield-a", MID, "1"))
    assert "not_playing" in body["error"] and "The Matrix" in body["error"]


def test_play_title_confirms_a_change_from_an_older_show(
    screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plex_already(screen, monkeypatch, "playing")
    screen.title_after_view = "Heat"
    body = go(tools.do_play_title("shield-a", MID, "1"))
    assert body["playing"] is True and body["title"] == "Heat"


def test_play_title_confirms_the_same_title_by_the_server_rating_key(
    screen: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plex_already(screen, monkeypatch, "paused")

    async def same(names: list[str | None]) -> dict[str, Any]:
        return {"rating_key": "1", "state": "playing"}

    monkeypatch.setattr(plexnow, "session_for_device", same)
    assert go(tools.do_play_title("shield-a", MID, "1"))["playing"] is True


@pytest.mark.parametrize(
    ("state", "playing"), [("playing", True), ("buffering", False)]
)
def test_what_is_on_rejects_loading_as_playing(
    monkeypatch: pytest.MonkeyPatch, state: str, playing: bool
) -> None:
    async def current(dev: dict[str, Any], focus: bool = True) -> dict[str, Any]:
        sessions = [{"package": PLEX, "state": state, "title": "Heat"}]
        return {"package": PLEX, "awake": True, "sessions": sessions}

    monkeypatch.setattr(adbops, "current_screen", current)
    assert go(adbops.what_is_on(SHIELD))["playing"] is playing
