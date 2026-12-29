"""One app list per TV: each app once, each with an icon or the letter tile. Mocks only."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

import appcache
import panel
import tools
from inventory import DeviceError

PLEX, TUBE = "com.plexapp.android", "com.google.android.youtube.tv"
SMART, SILO = "org.smarttube.stable", "org.siloserver.silo"
YTTV = "com.google.android.youtube.tvunplugged"
QUICK = [
    {"label": "Plex", "id": [PLEX], "title": ["plex"]},
    {"label": "SmartTube", "id": [SMART]},
    {"label": "Silo", "id": [SILO]},
    {"label": "YouTube TV", "id": [YTTV], "title": ["youtube tv"]},
]
INSTALLED = {
    PLEX: "Plex",
    TUBE: "YouTube",
    SMART: "SmartTube",
    SILO: "Silo",
    YTTV: "YouTube TV",
    "com.example.other": "Other",
}
DEV: dict[str, Any] = {
    "name": "shield-a",
    "type": "shield",
    "ip": "192.0.2.1",
    "site": "home",
    "capabilities": ["sleep_timer"],
}
DEVICES: dict[str, dict[str, Any]] = {}


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(appcache, "CACHE_FILE", tmp_path / "cache.json")
    DEVICES.clear()
    DEVICES["shield-a"] = DEV

    async def get_device(name: str) -> dict[str, Any]:
        if name not in DEVICES:
            raise DeviceError(f"unknown device {name!r}")
        return DEVICES[name]

    async def denied() -> list[str]:
        return ["netflix"]

    async def quick() -> list[dict[str, Any]]:
        return QUICK

    monkeypatch.setattr(tools, "get_device", get_device)
    monkeypatch.setattr(tools, "load_denied_apps", denied)
    monkeypatch.setattr(tools, "load_quick_apps", quick)


def install(apps: dict[str, str]) -> None:
    appcache.put("shield-a", "apps", [{"id": i, "title": t} for i, t in apps.items()])


def buttons() -> list[str]:
    """Package ids of every app button the card draws above the full list."""
    quick = run(tools.do_quick_apps("shield-a"))["apps"]
    favorites = run(tools.do_favorites("shield-a"))["favorites"]
    return [a["id"] for a in quick] + [f["app"] for f in favorites if "app" in f]


def test_each_app_appears_at_most_once() -> None:
    install(INSTALLED)
    assert sorted(buttons()) == sorted([PLEX, SMART, SILO, YTTV, TUBE])


def test_an_app_that_is_not_installed_gets_no_button() -> None:
    install({PLEX: "Plex"})
    assert buttons() == [PLEX]


def test_favorites_keep_only_the_buttons_that_are_not_apps() -> None:
    install(INSTALLED)
    found = run(tools.do_favorites("shield-a"))["favorites"]
    assert [f["kind"] for f in found] == ["sleep"]


def test_a_configured_favorite_app_is_listed_once_under_its_own_label() -> None:
    DEVICES["shield-a"] = {
        **DEV,
        "favorites": [{"kind": "app", "app": PLEX, "label": "Movies"}],
    }
    install(INSTALLED)
    quick = run(tools.do_quick_apps("shield-a"))["apps"]
    assert [a["label"] for a in quick if a["id"] == PLEX] == ["Movies"]
    # Configured favorites replace the built-in defaults, as before.
    assert TUBE not in buttons()


def test_the_smarttube_bridge_is_not_a_second_smarttube_button() -> None:
    install({**INSTALLED, TUBE: "ATV SmartTube Bridge"})
    assert TUBE not in buttons() and SMART in buttons()
    listed = run(
        tools.launchable_apps(
            "shield-a",
            {"apps": [{"id": TUBE, "title": "ATV SmartTube Bridge"}, *_apps(SMART)]},
        )
    )["apps"]
    assert [a["id"] for a in listed] == [SMART]


def test_the_bridge_stays_when_smarttube_is_not_offered() -> None:
    install({TUBE: "ATV SmartTube Bridge", PLEX: "Plex"})
    assert TUBE in buttons()
    install({**INSTALLED, TUBE: "ATV SmartTube Bridge"})
    DEVICES["shield-a"] = {**DEV, "allowed_apps": [TUBE]}
    assert buttons() == [TUBE]


def _apps(*ids: str) -> list[dict[str, str]]:
    return [{"id": i, "title": INSTALLED[i]} for i in ids]


def test_every_listed_app_has_an_icon_url_or_none_for_the_letter_tile() -> None:
    body = panel._with_icons({"apps": _apps(*INSTALLED)})
    icons = {a["id"]: a["icon"] for a in body["apps"]}
    assert icons["com.example.other"] is None
    for app_id in (PLEX, TUBE, SMART, SILO, YTTV):
        url = icons[app_id]
        assert url and url.removeprefix("/static/") in panel.ASSETS


def test_shipped_icons_are_small_square_pngs() -> None:
    files = sorted((panel.STATIC / "apps").glob("*.png"))
    assert len(files) >= 5
    for path in files:
        image = Image.open(path)
        assert image.format == "PNG" and image.width == image.height <= 192, path.name


def test_icon_aliases_point_at_shipped_files() -> None:
    for app_id, source in panel.ICON_ALIASES.items():
        assert (panel.STATIC / "apps" / f"{source}.png").is_file(), app_id


def test_the_panel_routes_attach_icons() -> None:
    install(INSTALLED)
    body = panel._with_icons(run(tools.do_quick_apps("shield-a")))
    assert all(a["icon"] for a in body["apps"])
    assert json.dumps(body)


LG_TUBE, LG_YTTV = "youtube.leanback.v4", "youtube.leanback.ytv.v1"


def test_the_lg_gets_a_youtube_button_with_its_icon() -> None:
    DEVICES["shield-a"] = {**DEV, "type": "webos"}
    install({LG_TUBE: "YouTube", LG_YTTV: "YouTube TV", "hulu": "Hulu"})
    quick = run(tools.do_quick_apps("shield-a"))["apps"]
    assert [a["label"] for a in quick if a["id"] == LG_TUBE] == ["YouTube"]
    assert len([a["id"] for a in quick]) == len({a["id"] for a in quick})
    assert panel._with_icons({"apps": [{"id": LG_TUBE}]})["apps"][0]["icon"]


def test_the_lg_youtube_button_needs_the_app_installed() -> None:
    DEVICES["shield-a"] = {**DEV, "type": "webos"}
    install({LG_YTTV: "YouTube TV"})
    assert LG_TUBE not in buttons()


def full_list(apps: dict[str, str]) -> dict[str, str]:
    named = appcache.friendly_apps([{"id": i, "title": t} for i, t in apps.items()])
    body = run(tools.launchable_apps("shield-a", {"apps": named}))
    return {a["id"]: a["title"] for a in body["apps"]}


@pytest.mark.parametrize(
    ("pkg", "name"),
    [
        ("tv.pluto.android", "Pluto TV"),
        ("tv.twitch.android.app", "Twitch"),
        ("com.amazon.cloud9", "Silk Browser"),
        ("com.amazon.firetv.youtube", "YouTube"),
        ("com.amazon.shoptv.firetv.client", "Amazon Shopping"),
        ("com.amazon.spiderpork", "Amazon Luna"),
        ("com.amazon.tahoe", "Amazon Kids"),
        ("com.esaba.downloader", "Downloader"),
        ("com.mixplorer", "MiXplorer"),
        ("com.peacock.peacockfiretv", "Peacock"),
    ],
)
def test_an_app_with_no_readable_label_shows_its_plain_name(
    pkg: str, name: str
) -> None:
    assert full_list({pkg: pkg}) == {pkg: name}


@pytest.mark.parametrize(
    "pkg",
    [
        "com.amazon.firetv.troubleshooting",
        "com.amazon.ftv.profilepicker",
        "com.amazon.ftv.screensaver",
        "com.amazon.ssm",
        "com.amazon.tv.earlyaccess",
        "com.amazon.tv.ftvambient",
        "com.amazon.tv.launcher",
        "com.android.documentsui",
        "com.nvidia.remotelocator",
        "com.tabdeveloper.tvoverlay",
        "news.androidtv.launchonboot",
    ],
)
def test_system_entries_are_left_out_of_the_full_list(pkg: str) -> None:
    # Hidden by id, so a readable label does not bring the entry back.
    assert full_list({pkg: pkg, PLEX: "Plex"}) == {PLEX: "Plex"}
    assert full_list({pkg: "Some label", PLEX: "Plex"}) == {PLEX: "Plex"}


def test_an_unknown_app_still_shows_under_its_package_id() -> None:
    assert full_list({"com.example.new": "com.example.new"}) == {
        "com.example.new": "com.example.new"
    }
