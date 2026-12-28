"""App policy and name resolution: every rule with neutral fixtures, no device call."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

import adbops
import appcache
import apppolicy
import inventory
import tools
import webos
from inventory import DeviceError

SHIELD = {"name": "shield-a", "type": "shield", "ip": "192.0.2.1"}
LOCKED = {
    "name": "shield-locked",
    "type": "shield",
    "ip": "192.0.2.5",
    "allowed_apps": ["com.plexapp.android", "org.smarttube.stable"],
}
TV = {"name": "tv-a", "type": "webos", "ip": "192.0.2.2"}
FEEDER = {"name": "shield-b", "type": "shield", "ip": "192.0.2.3", "paired_tv": "tv-a"}
FIRE = {"name": "fire-a", "type": "firetv", "ip": "192.0.2.4"}
DEVICES = {d["name"]: d for d in (SHIELD, LOCKED, TV, FEEDER, FIRE)}

APPS = [
    {"id": "com.plexapp.android", "title": "Plex"},
    {"id": "org.example.plexdl", "title": "Plex Downloader"},
    {"id": "org.smarttube.stable", "title": "SmartTube"},
    {"id": "com.google.android.youtube.tv", "title": "YouTube"},
    {"id": "com.google.android.youtube.tvunplugged", "title": "YouTube TV"},
    {"id": "com.netflix.ninja", "title": "TV"},
    {"id": "org.example.player", "title": "Netflix!"},
    {"id": "org.example.store", "title": "Play Store"},
    {"id": "com.android.vending", "title": "Shop"},
]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def inventory_mock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    monkeypatch.setattr(appcache, "CACHE_FILE", tmp_path / "cache.json")
    for name in ("shield-a", "shield-locked"):
        appcache.put(name, "apps", APPS)
    appcache.put("tv-a", "apps", [{"id": "com.webos.app.hdmi1", "title": "HDMI 1"}])
    launched: list[str] = []

    async def get_device(name: str) -> dict[str, Any]:
        if name not in DEVICES:
            raise DeviceError(f"unknown device {name!r}; call list_devices")
        return DEVICES[name]

    async def load_devices() -> list[dict[str, Any]]:
        return list(DEVICES.values())

    async def denied() -> list[str]:
        return ["netflix"]

    async def fake_launch(dev: dict[str, Any], pkg: str) -> dict[str, Any]:
        launched.append(pkg)
        return {"launched": pkg}

    async def no_device(*_: Any, **__: Any) -> Any:
        raise AssertionError("a test reached a real device call")

    monkeypatch.setattr(tools, "get_device", get_device)
    monkeypatch.setattr(tools, "load_devices", load_devices)
    monkeypatch.setattr(tools, "load_denied_apps", denied)
    monkeypatch.setattr(adbops, "launch", fake_launch)
    monkeypatch.setattr(webos, "launch", fake_launch)
    for name in ("send_key", "send_key_fast", "set_input", "set_input_key"):
        monkeypatch.setattr(adbops, name, no_device)
    monkeypatch.setattr(webos, "set_input", no_device)
    return launched


def test_normalize_casefolds_and_drops_punctuation() -> None:
    assert apppolicy.normalize("  Disney+ ") == "disney"
    assert apppolicy.normalize("YouTube-TV!") == "youtube tv"


@pytest.mark.parametrize(
    "app", ["com.netflix.ninja", "org.example.player", "Netflix", "netflix!"]
)
def test_netflix_caught_by_id_and_by_label(app: str, inventory_mock: list[str]) -> None:
    body = run(tools.do_launch("shield-a", app))
    assert "denylist" in body["error"]
    assert inventory_mock == []


@pytest.mark.parametrize(
    "app", ["com.android.vending", "Play Store", "org.example.store"]
)
def test_protected_target_refused_by_id_and_label(
    app: str, inventory_mock: list[str]
) -> None:
    body = run(tools.do_launch("shield-a", app))
    assert body["error"].startswith("protected_target")
    assert inventory_mock == []


def test_force_never_skips_the_app_policy(inventory_mock: list[str]) -> None:
    for app in ("com.netflix.ninja", "com.android.vending", "com.amazon.venezia"):
        assert "error" in run(tools.launch_app("shield-a", app, force=True))
    assert inventory_mock == []


def test_allow_list_device_refuses_an_installed_unlisted_app(
    inventory_mock: list[str],
) -> None:
    for app in ("YouTube", "com.google.android.youtube.tv"):
        body = run(tools.do_launch("shield-locked", app))
        assert body["error"].startswith("allowlist")
    assert inventory_mock == []
    assert run(tools.do_launch("shield-locked", "plex"))["launched"] == (
        "com.plexapp.android"
    )


def test_allow_list_does_not_need_the_app_in_the_cached_list(
    inventory_mock: list[str],
) -> None:
    # list_apps (query-activities) omits disabled and hidden packages; the id is checked itself.
    appcache.put("shield-locked", "apps", [])
    assert (
        "allowlist" in run(tools.do_launch("shield-locked", "org.example.x"))["error"]
    )
    assert run(tools.do_launch("shield-locked", "org.smarttube.stable"))["launched"]


STOCK = "com.google.android.tvlauncher"


def _allow(monkeypatch: pytest.MonkeyPatch, *ids: str) -> None:
    monkeypatch.setitem(DEVICES, "shield-a", {**SHIELD, "allowed_apps": list(ids)})


@pytest.mark.parametrize("verb", [tools.do_launch, tools.do_open_app])
def test_stock_launcher_refused_when_the_home_app_it_opens_is_denied(
    verb: Any, monkeypatch: pytest.MonkeyPatch, inventory_mock: list[str]
) -> None:
    async def no_wake(_: Any) -> bool:
        raise AssertionError("the policy must refuse before the wake")

    monkeypatch.setattr(tools, "_wake_first", no_wake)
    _allow(monkeypatch, STOCK)
    body = run(verb("shield-a", STOCK))
    assert body["error"].startswith("allowlist")
    assert tools.SHIELD_HOME_APP in body["error"]
    assert inventory_mock == []


def test_action_plan_refused_when_the_home_app_is_on_the_denylist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def denied() -> list[str]:
        return ["projengmenu"]

    monkeypatch.setattr(tools, "load_denied_apps", denied)
    with pytest.raises(apppolicy.AppRefusal, match="denylist"):
        run(tools._plan(SHIELD, "open_app", STOCK, False))


def test_stock_launcher_opens_an_allowed_home_app(
    monkeypatch: pytest.MonkeyPatch, inventory_mock: list[str]
) -> None:
    _allow(monkeypatch, STOCK, tools.SHIELD_HOME_APP)
    assert run(tools.do_launch("shield-a", STOCK))["launched"] == tools.SHIELD_HOME_APP
    assert inventory_mock == [tools.SHIELD_HOME_APP]


def test_denied_stock_launcher_refused_even_when_the_home_app_is_allowed(
    monkeypatch: pytest.MonkeyPatch, inventory_mock: list[str]
) -> None:
    _allow(monkeypatch, tools.SHIELD_HOME_APP)
    body = run(tools.do_launch("shield-a", STOCK))
    assert body["error"].startswith("allowlist") and STOCK in body["error"]
    assert inventory_mock == []


@pytest.mark.parametrize("raw", [[], None, "com.plexapp.android"])
def test_empty_or_malformed_allow_list_opens_nothing(raw: Any) -> None:
    dev = {"name": "x", "allowed_apps": raw}
    assert apppolicy.refusal(dev, "com.plexapp.android", ["Plex"], []) is not None


def test_ambiguous_name_is_refused_with_candidates(inventory_mock: list[str]) -> None:
    body = run(tools.do_launch("shield-a", "you"))
    assert body["error"].startswith("ambiguous_app")
    ids = {c["id"] for c in body["candidates"]}
    assert ids == {
        "com.google.android.youtube.tv",
        "com.google.android.youtube.tvunplugged",
    }
    assert inventory_mock == []


def test_unknown_name_is_refused_with_candidates() -> None:
    body = run(tools.do_launch("shield-a", "no such app"))
    assert body["error"].startswith("unknown_app")
    assert body["candidates"]


def test_look_alike_label_is_not_matched_by_prefix_on_an_allow_list_device(
    inventory_mock: list[str],
) -> None:
    body = run(tools.do_launch("shield-locked", "plex d"))
    assert body["error"].startswith("unknown_app")
    assert {c["id"] for c in body["candidates"]} <= set(LOCKED["allowed_apps"])
    assert inventory_mock == []


def test_exact_label_shared_with_a_look_alike_prefers_the_allowed_app(
    inventory_mock: list[str],
) -> None:
    appcache.put(
        "shield-locked",
        "apps",
        [*APPS, {"id": "org.example.fake", "title": "Plex"}],
    )
    assert run(tools.do_launch("shield-locked", "Plex"))["launched"] == (
        "com.plexapp.android"
    )
    appcache.put(
        "shield-a", "apps", [*APPS, {"id": "org.example.fake", "title": "Plex"}]
    )
    assert run(tools.do_launch("shield-a", "Plex"))["error"].startswith("ambiguous_app")


def test_unique_prefix_and_package_id_resolve(inventory_mock: list[str]) -> None:
    run(tools.do_launch("shield-a", "smart"))
    run(tools.do_launch("shield-a", "org.example.notcached"))
    assert inventory_mock == ["org.smarttube.stable", "org.example.notcached"]


def test_alias_resolves_to_the_installed_id(
    monkeypatch: pytest.MonkeyPatch, inventory_mock: list[str]
) -> None:
    async def aliases() -> dict[str, Any]:
        return {
            "YouTube TV!": [
                "youtube.leanback.ytv.v1",
                "com.google.android.youtube.tvunplugged",
            ],
            "tube": "org.smarttube.stable",
        }

    monkeypatch.setattr(tools, "load_app_aliases", aliases)
    run(tools.do_launch("shield-a", "youtube tv"))
    run(tools.do_launch("shield-a", "Tube"))
    assert inventory_mock == [
        "com.google.android.youtube.tvunplugged",
        "org.smarttube.stable",
    ]


def test_panel_and_quick_apps_show_only_what_the_policy_opens() -> None:
    body = run(tools.launchable_apps("shield-locked", {"apps": APPS}))
    assert [a["id"] for a in body["apps"]] == [
        "com.plexapp.android",
        "org.smarttube.stable",
    ]
    open_ids = {
        a["id"] for a in run(tools.launchable_apps("shield-a", {"apps": APPS}))["apps"]
    }
    assert not open_ids & {
        "com.netflix.ninja",
        "org.example.player",
        "org.example.store",
        "com.android.vending",
    }


def test_quick_apps_drop_apps_off_the_allow_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def quick() -> list[dict[str, Any]]:
        return [
            {"label": "Plex", "id": ["com.plexapp.android"]},
            {"label": "YouTube", "id": ["com.google.android.youtube.tv"]},
        ]

    monkeypatch.setattr(tools, "load_quick_apps", quick)
    labels = [a["label"] for a in run(tools.do_quick_apps("shield-locked"))["apps"]]
    # SmartTube comes from the built-in defaults; YouTube is off the allow list.
    assert labels == ["Plex", "SmartTube"]


def _feeder_state(monkeypatch: pytest.MonkeyPatch, focus: str, state: str) -> None:
    async def fake_require(dev: dict[str, Any]) -> str:
        return dev["name"]

    async def fake_read(serial: str, command: str) -> str:
        if serial != "shield-b":
            raise DeviceError("adb state is 'offline', not device")
        if "mWakefulness" in command:
            return "mWakefulness=Awake"
        if "media_session" in command:
            return f"PlaybackState {{state={state},"
        return focus

    async def tv_idle(dev: dict[str, Any]) -> list[str]:
        return []

    monkeypatch.setattr(adbops, "require_device", fake_require)
    monkeypatch.setattr(adbops, "read", fake_read)
    monkeypatch.setattr(webos, "play_states", tv_idle)


@pytest.mark.parametrize(
    ("focus", "state"),
    [
        (tools.SHIELD_HOME_APP, "3"),
        ("mCurrentFocus=Window{1 u0 org.smarttube.stable/A}", "2"),
    ],
)
def test_input_switch_and_launch_on_a_tv_refused_while_its_feeder_is_in_use(
    monkeypatch: pytest.MonkeyPatch, inventory_mock: list[str], focus: str, state: str
) -> None:
    _feeder_state(monkeypatch, focus, state)
    for coro in (
        tools.set_input("tv-a", "HDMI_1"),
        tools.launch_app("tv-a", "com.webos.app.hdmi1"),
    ):
        body = run(coro)
        assert body["error"].startswith("in_use") and "shield-b" in body["error"]
    assert inventory_mock == []


def test_feeder_on_its_home_screen_does_not_block_the_tv(
    monkeypatch: pytest.MonkeyPatch, inventory_mock: list[str]
) -> None:
    _feeder_state(monkeypatch, tools.SHIELD_HOME_APP, "1")
    assert run(tools.launch_app("tv-a", "com.webos.app.hdmi1"))["launched"]
    _feeder_state(monkeypatch, tools.SHIELD_HOME_APP, "3")
    assert run(tools.launch_app("tv-a", "com.webos.app.hdmi1", force=True))["launched"]


def test_an_unreadable_feeder_blocks_an_input_switch(
    monkeypatch: pytest.MonkeyPatch, inventory_mock: list[str]
) -> None:
    async def offline(dev: dict[str, Any]) -> str:
        raise DeviceError("adb state is 'offline', not device")

    async def tv_idle(dev: dict[str, Any]) -> list[str]:
        return []

    monkeypatch.setattr(adbops, "require_device", offline)
    monkeypatch.setattr(webos, "play_states", tv_idle)
    body = run(tools.set_input("tv-a", "HDMI_1"))
    assert body["error"].startswith("in_use") and "shield-b" in body["error"]


# Every agent verb that powers a TV or presses a key on it, with the do_* function it runs.
POWER_AND_KEY_VERBS = [
    ("do_power", lambda **kw: tools.power("tv-a", "off", **kw)),
    ("do_power", lambda **kw: tools.power("tv-a", "on", **kw)),
    ("do_wake", lambda **kw: tools.wake("tv-a", **kw)),
    ("do_reboot", lambda **kw: tools.reboot("tv-a", **kw)),
    ("do_sleep_timer", lambda **kw: tools.sleep_timer("tv-a", 15, **kw)),
    ("do_key", lambda **kw: tools.send_key("tv-a", "VOLUME_UP", **kw)),
    ("do_navigate", lambda **kw: tools.navigate("tv-a", "BACK", "org.x", **kw)),
    ("do_text", lambda **kw: tools.send_text("tv-a", "hello", **kw)),
    ("do_go_home", lambda **kw: tools.go_home("tv-a", **kw)),
    # narrate wakes a sleeping TV before it shows a line.
    ("do_narrate", lambda **kw: tools.narrate("tv-a", "hello", **kw)),
    ("do_power", lambda **kw: tools.tv_action("tv-a", "sleep", **kw)),
    ("do_wake", lambda **kw: tools.tv_action("tv-a", "wake", **kw)),
    ("do_key", lambda **kw: tools.tv_action("tv-a", "volume", "up", **kw)),
]


def _spy(monkeypatch: pytest.MonkeyPatch, name: str) -> list[tuple[Any, ...]]:
    ran: list[tuple[Any, ...]] = []

    async def do(*args: Any, **_: Any) -> dict[str, Any]:
        ran.append(args)
        return {"ok": True}

    monkeypatch.setitem(TV, "capabilities", ["power", "wake"])
    monkeypatch.setattr(tools, name, do)
    return ran


@pytest.mark.parametrize(("do", "call"), POWER_AND_KEY_VERBS)
def test_power_and_keys_on_a_tv_refused_while_its_feeder_plays(
    monkeypatch: pytest.MonkeyPatch, do: str, call: Any
) -> None:
    _feeder_state(monkeypatch, tools.SHIELD_HOME_APP, "3")
    ran = _spy(monkeypatch, do)
    body = run(call())
    assert body["error"] == "in_use: shield-b on this TV may be in use"
    assert "shield-b feeds this TV" in body["cause"]
    assert ran == []
    assert "error" not in run(call(force=True))
    assert len(ran) == 1


@pytest.mark.parametrize(("do", "call"), POWER_AND_KEY_VERBS)
def test_power_and_keys_on_a_tv_pass_while_its_feeder_is_idle(
    monkeypatch: pytest.MonkeyPatch, do: str, call: Any
) -> None:
    _feeder_state(monkeypatch, tools.SHIELD_HOME_APP, "1")
    ran = _spy(monkeypatch, do)
    assert "error" not in run(call())
    assert len(ran) == 1


@pytest.mark.parametrize(("do", "call"), POWER_AND_KEY_VERBS)
def test_power_and_keys_on_a_tv_refused_while_its_feeder_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, do: str, call: Any
) -> None:
    _feeder_state(monkeypatch, tools.SHIELD_HOME_APP, "1")

    async def offline(dev: dict[str, Any]) -> str:
        raise DeviceError("adb state is 'offline', not device")

    monkeypatch.setattr(adbops, "require_device", offline)
    ran = _spy(monkeypatch, do)
    body = run(call())
    assert body["error"].startswith("in_use") and "shield-b" in body["error"]
    assert ran == []


def test_narrate_refuses_to_wake_a_sleeping_tv_while_its_feeder_plays(
    monkeypatch: pytest.MonkeyPatch, policy: dict[str, Any], tmp_path: Path
) -> None:
    _feeder_state(monkeypatch, tools.SHIELD_HOME_APP, "3")
    monkeypatch.setitem(FEEDER, "paired_tv", "fire-a")
    feeder_read = adbops.read

    async def read(serial: str, command: str) -> str:
        if serial == "fire-a":
            return "mWakefulness=Asleep"
        return await feeder_read(serial, command)

    woke: list[str] = []

    async def wake_first(dev: dict[str, Any]) -> None:
        woke.append(dev["name"])
        raise DeviceError("stop after the wake")

    async def load_policy() -> dict[str, Any]:
        return policy

    monkeypatch.setattr(adbops, "read", read)
    monkeypatch.setattr(tools, "_wake_first", wake_first)
    monkeypatch.setattr(tools.messages, "LOG_DIR", tmp_path / "messages")
    monkeypatch.setattr(tools, "load_message_policy", load_policy)
    body = run(tools.narrate("fire-a", "hello"))
    assert "in_use: shield-b" in body["error"]
    assert not woke
    run(tools.narrate("fire-a", "hello", force=True))
    assert woke == ["fire-a"]


def test_an_off_tv_wakes_with_force_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _feeder_state(monkeypatch, tools.SHIELD_HOME_APP, "3")

    async def off(dev: dict[str, Any]) -> list[str]:
        raise DeviceError("no route to host")

    monkeypatch.setattr(webos, "play_states", off)
    ran = _spy(monkeypatch, "do_wake")
    assert run(tools.wake("tv-a"))["error"].startswith("in_use")
    assert ran == []
    assert run(tools.wake("tv-a", force=True)) == {"ok": True}
    assert ran == [("tv-a",)]


def test_sleep_timer_read_and_cancel_pass_while_the_feeder_plays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _feeder_state(monkeypatch, tools.SHIELD_HOME_APP, "3")
    ran = _spy(monkeypatch, "do_sleep_timer")
    for minutes in (-1, 0):
        assert "error" not in run(tools.sleep_timer("tv-a", minutes))
    assert ran == [("tv-a", None), ("tv-a", 0)]


def test_webos_paused_media_counts_as_in_use(monkeypatch: pytest.MonkeyPatch) -> None:
    states = {"value": ["paused"]}

    async def play_states(dev: dict[str, Any]) -> list[str]:
        return states["value"]

    monkeypatch.setattr(webos, "play_states", play_states)
    assert "in_use" in run(tools.in_use_refusal("tv-a", False))["error"]
    states["value"] = [""]
    assert "in_use" in run(tools.in_use_refusal("tv-a", False))["error"]
    for idle in (["unloaded"], []):
        states["value"] = idle
        assert run(tools.in_use_refusal("tv-a", False)) is None


def test_fire_os_paused_in_an_app_counts_as_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = {"focus": "mCurrentFocus=Window{1 u0 org.example.app/Main}"}

    async def fake_require(dev: dict[str, Any]) -> str:
        return "s"

    async def fake_read(serial: str, command: str) -> str:
        if "mWakefulness" in command:
            return "mWakefulness=Awake"
        if "media_session" in command:
            return "PlaybackState {state=2,"
        return reads["focus"]

    monkeypatch.setattr(adbops, "require_device", fake_require)
    monkeypatch.setattr(adbops, "read", fake_read)
    assert "in_use" in run(tools.in_use_refusal("fire-a", False))["error"]
    for idle in (tools.FIRE_LAUNCHER, adbops.PASSTHROUGH_PKG):
        reads["focus"] = f"mCurrentFocus=Window{{1 u0 {idle}/Main}}"
        assert run(tools.in_use_refusal("fire-a", False)) is None


def test_webos_play_states_without_a_pairing_key_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(webos, "WEBOS_KEYS_FILE", tmp_path / "none.json")
    with pytest.raises(DeviceError):
        run(webos.play_states(TV))


@pytest.mark.parametrize(
    ("failure", "idle"),
    [
        (TimeoutError(), False),
        (OSError("unreachable"), False),
        (ConnectionError(webos.HANDSHAKE_CLOSED), True),
    ],
)
def test_webos_unreadable_is_in_use_and_standby_is_idle(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, idle: bool
) -> None:
    def client(*_: Any) -> Any:
        raise failure

    monkeypatch.setattr(webos, "read_keys", lambda: {"tv-a": "k"})
    monkeypatch.setattr(webos, "client", client)
    refusal = run(tools.in_use_refusal("tv-a", False))
    assert refusal is None if idle else "in_use" in refusal["error"]


OLD_FILE = """\
devices:
  - name: box-a
    site: home
    ip: 192.0.2.30
    type: shield
denied_apps: [netflix]
quick_apps:
  - label: Plex
    id: [com.plexapp.android]
"""
NEW_FILE = (
    OLD_FILE.replace(
        "    type: shield\n",
        "    type: shield\n    allowed_apps: [com.plexapp.android]\n    future_key: 1\n",
    )
    + "app_aliases:\n  films: com.plexapp.android\nfuture_block: {a: 1}\n"
)


@pytest.mark.parametrize(
    ("text", "aliases"), [(OLD_FILE, {}), (NEW_FILE, {"films": "com.plexapp.android"})]
)
def test_old_and_newer_devices_files_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str, aliases: dict[str, Any]
) -> None:
    path = tmp_path / "devices.yml"
    path.write_text(text)
    monkeypatch.setattr(inventory, "DEVICES_FILE", path)
    dev = run(inventory.get_device("box-a"))
    assert run(inventory.load_app_aliases()) == aliases
    assert run(inventory.load_denied_apps()) == ["netflix"]
    allowed = apppolicy.allow_list(dev)
    assert (
        allowed is None
        if text == OLD_FILE
        else allowed == frozenset({"com.plexapp.android"})
    )
