"""Browser test: a phone page shows each app once, with its icon. No device is contacted.

Run with `pytest -m e2e --no-cov`. Set APPS_SHOT=<file.png> to save the page.
"""

import os
import socket
import threading
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import uvicorn
from playwright.sync_api import sync_playwright
from starlette.applications import Starlette
from starlette.middleware import Middleware

import appcache
import panel

pytestmark = pytest.mark.e2e

HEADERS = {
    "x-authentik-username": "tester",
    "x-authentik-groups": "tv-admin",
    "x-tv-proxy-key": "e2e-proxy-key",
}
DEVICE = {
    "name": "shield-a",
    "type": "shield",
    "site": "home",
    "ip": "192.0.2.1",
    "capabilities": ["sleep_timer"],
}
INSTALLED = {
    "com.plexapp.android": "Plex",
    "com.google.android.youtube.tv": "YouTube",
    "org.smarttube.stable": "SmartTube",
    "org.siloserver.silo": "Silo",
    "com.google.android.youtube.tvunplugged": "YouTube TV",
    "com.spotify.tv.android": "Spotify",
    "com.example.noicon": "Zebra Player",
}


@pytest.fixture
def server(tmp_path: Path) -> Iterator[str]:
    mp = pytest.MonkeyPatch()
    mp.setattr(appcache, "CACHE_FILE", tmp_path / "cache.json")
    appcache.put(
        "shield-a", "apps", [{"id": i, "title": t} for i, t in INSTALLED.items()]
    )
    mp.setattr(panel, "PROXY_KEY", "e2e-proxy-key")
    mp.setattr(panel, "load_devices", AsyncMock(return_value=[DEVICE]))
    mp.setattr(panel.tools, "get_device", AsyncMock(return_value=DEVICE))
    mp.setattr(panel.tools, "load_denied_apps", AsyncMock(return_value=["netflix"]))
    quick = [
        {"label": "Plex", "id": ["com.plexapp.android"]},
        {"label": "SmartTube", "id": ["org.smarttube.stable"]},
        {"label": "Silo", "id": ["org.siloserver.silo"]},
        {"label": "YouTube TV", "id": ["com.google.android.youtube.tvunplugged"]},
    ]
    mp.setattr(panel.tools, "load_quick_apps", AsyncMock(return_value=quick))
    listed = {
        "apps": [{"id": i, "title": t} for i, t in INSTALLED.items()],
        "age_s": 0,
    }
    mp.setattr(panel.tools, "do_list_apps", AsyncMock(return_value=listed))
    ok: Any = AsyncMock(return_value={"adb_state": "device"})
    for verb in ("do_status", "do_list_inputs", "do_sleep_timer", "do_what_is_on"):
        mp.setattr(panel.tools, verb, ok)
    mp.setattr(panel.tools, "do_preview", AsyncMock(return_value=(b"", "off", 0)))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    web = Starlette(routes=panel.ROUTES, middleware=[Middleware(panel.SecurityHeaders)])
    srv = uvicorn.Server(
        uvicorn.Config(web, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    thread.join(5)
    mp.undo()


def test_each_app_is_drawn_once_with_an_icon(server: str) -> None:
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(
            viewport={"width": 390, "height": 844},
            device_scale_factor=2,
            color_scheme="dark",
            extra_http_headers=HEADERS,
        )
        page = context.new_page()
        page.goto(server + "/#device=shield-a")
        card = page.locator('.device[data-dev="shield-a"]')
        card.locator(".app-list button").first.wait_for(state="attached")
        card.locator(".favorites button").first.wait_for()
        card.locator("details.tools > summary").click()
        card.locator("details.tools summary", has_text="More apps").click()
        page.wait_for_timeout(1000)
        names = card.locator(
            ".quick button, .favorites button, .app-list button"
        ).all_inner_texts()
        counts = Counter(
            n.split("\n")[-1].strip() for n in names
        )  # drop the tile letter
        assert {n: c for n, c in counts.items() if c > 1} == {}
        assert {*INSTALLED.values(), "Sleep 30 min"} <= set(counts)
        for name in ("Plex", "YouTube", "SmartTube", "Silo", "YouTube TV"):
            button = card.locator(".quick").get_by_role("button", name=name, exact=True)
            assert button.count() == 1
            assert button.locator("img").evaluate("i => i.naturalWidth") > 0
        unknown = card.locator(".app-list").get_by_role("button", name="Zebra Player")
        assert unknown.count() == 1
        assert unknown.locator("img").count() == 0
        assert unknown.locator(".app-tile").inner_text() == "Z"
        shot = os.environ.get("APPS_SHOT")
        if shot:
            page.evaluate("document.querySelector('#snackbar').hidden=true")
            card.locator(".quick-label").scroll_into_view_if_needed()
            page.screenshot(path=shot, full_page=True)
            card.locator(".extras").screenshot(path=shot.replace(".png", "-apps.png"))
        context.close()
        browser.close()
