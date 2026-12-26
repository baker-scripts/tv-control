"""toast under the message policy: senders, requested or not, quiet hours, sleep, history. No device is contacted."""

import asyncio
import inspect
from pathlib import Path
from typing import Any

import pytest

import adbops
import inventory
import messages
import tools
import webos
from inventory import DeviceError

FAMILY = {
    "name": "family-shield",
    "type": "shield",
    "ip": "192.0.2.1",
    "household": "family",
}
GRANDPARENTS = {
    "name": "grandparents-shield",
    "type": "shield",
    "ip": "192.0.2.2",
    "household": "grandparents",
}
LG = {"name": "family-lg", "type": "webos", "ip": "192.0.2.3", "household": "family"}


REAL_TOAST = adbops.toast


def go(coro: Any) -> Any:
    return asyncio.run(coro)


class Rig:
    def __init__(self) -> None:
        self.awake = True
        self.clock: int | None = 12 * 60
        self.sent: list[dict[str, Any]] = []
        self.woke = 0
        self.webos: list[str] = []
        self.confirmed = True


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, policy: dict[str, Any]) -> Rig:
    state = Rig()
    devices = {d["name"]: d for d in (FAMILY, GRANDPARENTS, LG)}

    async def get_device(name: str) -> dict[str, Any]:
        return devices[name]

    async def load_policy() -> dict[str, Any]:
        return policy

    async def toast(dev: dict[str, Any], message: str, **kw: Any) -> dict[str, Any]:
        state.sent.append({"device": dev["name"], "message": message, **kw})
        return {"toast": message, "shown": state.confirmed}

    async def current_screen(dev: dict[str, Any], focus: bool = True) -> dict[str, Any]:
        return {"awake": state.awake}

    async def wake_first(dev: dict[str, Any]) -> bool:
        state.woke += 1
        state.awake = True
        return True

    async def minutes(dev: dict[str, Any]) -> int | None:
        return state.clock

    async def webos_toast(
        dev: dict[str, Any], message: str, **kw: Any
    ) -> dict[str, Any]:
        state.webos.append(message)
        return {"toast": message}

    monkeypatch.setattr(tools, "get_device", get_device)
    monkeypatch.setattr(tools, "load_message_policy", load_policy)
    monkeypatch.setattr(tools, "_wake_first", wake_first)
    monkeypatch.setattr(adbops, "toast", toast)
    monkeypatch.setattr(adbops, "current_screen", current_screen)
    monkeypatch.setattr(adbops, "device_minutes", minutes)
    monkeypatch.setattr(webos, "toast", webos_toast)
    monkeypatch.setattr(messages, "LOG_DIR", tmp_path)
    return state


def test_a_requested_message_uses_the_policy_title_corner_and_length_duration(
    rig: Rig,
) -> None:
    body = go(
        tools.do_toast(
            "family-shield", "Opening Plex now.", "assistant", True, "", "family"
        )
    )
    assert body["shown"] is True
    sent = rig.sent[0]
    assert sent["title"] == "TV Helper" and sent["corner"] == "top_end"
    assert sent["seconds"] == 6 and sent["image"] == ""
    long = " ".join(["word"] * 40)
    go(tools.do_toast("family-shield", long, "assistant", True, "", "family"))
    assert rig.sent[1]["seconds"] == 16


def test_a_requested_message_wakes_a_sleeping_tv_and_shows_at_any_hour(
    rig: Rig,
) -> None:
    rig.awake, rig.clock = False, 23 * 60 + 30
    body = go(
        tools.do_toast("family-shield", "Here you go.", "assistant", True, "", "family")
    )
    assert body["shown"] is True and rig.woke == 1


@pytest.mark.parametrize("sender", ["operator", "assistant"])
@pytest.mark.parametrize("readable", [True, False])
def test_a_requested_message_never_wakes_a_tv_while_its_paired_box_is_in_use(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, sender: str, readable: bool
) -> None:
    box = {"name": "box", "type": "shield", "ip": "192.0.2.9"}
    busy = {"value": True}

    async def load_devices() -> list[dict[str, Any]]:
        return [{**box, "paired_tv": "family-shield"}]

    async def device_busy(dev: dict[str, Any]) -> bool:
        if not readable:
            raise DeviceError("adb state is 'offline', not device")
        return busy["value"]

    monkeypatch.setattr(tools, "load_devices", load_devices)
    monkeypatch.setattr(tools, "device_busy", device_busy)

    def send() -> Any:
        return go(tools.toast("family-shield", "Hi.", sender, True, household="family"))

    rig.awake = False
    body = send()
    assert body["shown"] is False and body["dropped"] == "paired_in_use"
    assert "box" in body["error"] and "requested=true" not in body["next_step"]
    assert not rig.woke and not rig.sent
    assert messages.history("family-shield")[0]["shown"] is False
    # An awake TV needs no wake, so the message shows as before.
    rig.awake = True
    assert send()["shown"] is True
    if readable:
        rig.awake, busy["value"] = False, False
        rig.woke = 0
        assert send()["shown"] is True and rig.woke == 1


def test_an_unrequested_message_to_a_sleeping_tv_is_dropped_and_not_shown(
    rig: Rig,
) -> None:
    rig.awake = False
    body = go(
        tools.do_toast(
            "family-shield",
            "Your movie is ready.",
            "assistant",
            False,
            "media_ready",
            "family",
        )
    )
    assert body["shown"] is False and body["dropped"] == "asleep"
    assert "not_shown" in body["error"]
    assert rig.sent == [] and rig.woke == 0


def test_an_unrequested_message_in_quiet_hours_is_dropped(rig: Rig) -> None:
    rig.clock = 22 * 60
    body = go(
        tools.do_toast(
            "family-shield",
            "Reply waiting.",
            "assistant",
            False,
            "reply_waiting",
            "family",
        )
    )
    assert body["dropped"] == "quiet_hours" and body["shown"] is False
    rig.clock = 7 * 60
    assert go(
        tools.do_toast(
            "family-shield",
            "Reply waiting.",
            "assistant",
            False,
            "reply_waiting",
            "family",
        )
    )["shown"]


def test_an_unrequested_message_with_an_unreadable_clock_is_dropped(rig: Rig) -> None:
    rig.clock = None
    body = go(tools.do_toast("family-shield", "Hello.", "operator"))
    assert body["dropped"] == "quiet_hours"


def test_operator_push_is_the_default_for_the_operator_and_reaches_any_tv(
    rig: Rig,
) -> None:
    body = go(tools.do_toast("grandparents-shield", "Dinner at six."))
    assert body["shown"] is True
    assert messages.history("grandparents-shield")[0]["kind"] == "operator_push"


def test_assistant_to_another_household_is_refused_and_nothing_is_sent(
    rig: Rig,
) -> None:
    body = go(
        tools.do_toast("grandparents-shield", "Hello.", "assistant", True, "", "family")
    )
    assert body["error"].startswith("wrong_household")
    assert rig.sent == [] and rig.woke == 0
    row = messages.history("grandparents-shield")[0]
    assert row["shown"] is False and row["sender"] == "assistant"


def test_assistant_unrequested_kind_outside_the_list_is_refused(rig: Rig) -> None:
    body = go(
        tools.do_toast(
            "family-shield", "Weather.", "assistant", False, "weather", "family"
        )
    )
    assert body["error"].startswith("not_allowed") and rig.sent == []


def test_a_message_the_tv_did_not_confirm_is_never_reported_shown(rig: Rig) -> None:
    rig.confirmed = False
    body = go(
        tools.do_toast("family-shield", "Hello.", "assistant", True, "", "family")
    )
    assert body.get("shown") is not True
    assert messages.history("family-shield")[0]["shown"] is False


def test_a_device_error_is_returned_and_recorded_as_not_shown(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(dev: dict[str, Any], message: str, **kw: Any) -> dict[str, Any]:
        raise DeviceError("not_shown: TvOverlay answered HTTP 500")

    monkeypatch.setattr(adbops, "toast", fail)
    body = go(
        tools.do_toast("family-shield", "Hello.", "assistant", True, "", "family")
    )
    assert "not_shown" in body["error"]
    assert messages.history("family-shield")[0]["shown"] is False


def test_a_poster_image_is_passed_to_tvoverlay_and_bad_images_are_refused(
    rig: Rig,
) -> None:
    poster = "https://img.example/poster.jpg"
    go(
        tools.do_toast(
            "family-shield",
            "Your movie is ready.",
            "assistant",
            False,
            "media_ready",
            "family",
            poster,
        )
    )
    assert rig.sent[0]["image"] == poster
    body = go(
        tools.do_toast(
            "family-shield", "x", "operator", False, "", "", "data:image/png;base64,AA"
        )
    )
    assert body["error"].startswith("not_allowed") and len(rig.sent) == 1


def test_history_records_time_text_sender_kind_and_the_panel_user(rig: Rig) -> None:
    go(tools.do_toast("family-shield", "Hello there.", actor="pat"))
    row = messages.history("family-shield")[0]
    assert row["text"] == "Hello there." and row["sender"] == "pat"
    assert row["kind"] == "operator_push" and row["shown"] is True and row["time"] > 0


def test_webos_shows_a_requested_message_unconfirmed_and_drops_an_unrequested_one(
    rig: Rig,
) -> None:
    body = go(tools.do_toast("family-lg", "Hello.", "assistant", True, "", "family"))
    assert rig.webos == ["Hello."] and "shown" not in body
    assert messages.history("family-lg")[0]["shown"] is False
    body = go(tools.do_toast("family-lg", "Hello.", "operator"))
    assert body["dropped"] == "unsupported" and body["shown"] is False
    assert rig.webos == ["Hello."]


def test_the_toast_tool_is_allowed_over_playback(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(device: str, force: bool) -> dict[str, Any]:
        raise AssertionError("toast must not refuse for in_use")

    monkeypatch.setattr(tools, "in_use_refusal", never)
    body = go(
        tools.toast(
            "family-shield",
            "Hello.",
            sender="assistant",
            requested=True,
            household="family",
        )
    )
    assert body["shown"] is True


def person(device: str, text: str = "Dinner.") -> Any:
    return go(tools.do_toast(device, text, actor="pat", person=True))


@pytest.mark.parametrize("clock", [23 * 60, 3 * 60, None, 12 * 60])
def test_a_person_is_shown_at_any_hour(rig: Rig, clock: int | None) -> None:
    rig.clock = clock
    assert person("family-shield")["shown"] is True
    assert rig.sent[0]["message"] == "Dinner." and rig.woke == 0
    assert messages.history("family-shield")[0]["sender"] == "pat"


def test_only_a_person_is_shown_when_the_policy_lists_no_operator_push(
    rig: Rig, policy: dict[str, Any]
) -> None:
    policy["unrequested_kinds"] = ["media_ready"]
    agent = go(tools.do_toast("family-shield", "x", kind="operator_push"))
    assert agent["error"].startswith("not_allowed") and rig.sent == []
    assert person("family-shield")["shown"] is True


def test_a_person_waits_only_briefly_for_a_busy_tv(
    monkeypatch: pytest.MonkeyPatch, rig: Rig
) -> None:
    monkeypatch.setattr(tools, "PERSON_LOCK_WAIT_S", 0.05)

    async def both() -> Any:
        async with inventory.device_lock("family-shield"):
            return await asyncio.wait_for(
                tools.do_toast("family-shield", "x", person=True), 2
            )

    assert "busy" in go(both())["error"] and rig.sent == []


def test_a_person_gets_every_answer_before_the_panel_gives_up() -> None:
    android = adbops.PERSON_READY_TIMEOUT_S + 5 + adbops.OVERLAY_SETTLE_S
    assert tools.PERSON_LOCK_WAIT_S + webos.PERSON_TOAST_TIMEOUT_S < 25
    assert tools.PERSON_LOCK_WAIT_S + android < 25


def test_a_person_is_told_when_an_android_tv_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, rig: Rig
) -> None:
    async def silent(dev: dict[str, Any]) -> str:
        await asyncio.sleep(5)
        return "serial"

    monkeypatch.setattr(adbops, "toast", REAL_TOAST)
    monkeypatch.setattr(adbops, "require_device", silent)
    monkeypatch.setattr(adbops, "PERSON_READY_TIMEOUT_S", 0.05)
    assert person("family-shield")["error"].startswith("no_answer")
    assert messages.history("family-shield")[0]["shown"] is False


def test_a_person_is_shown_on_an_lg_tv(rig: Rig) -> None:
    body = person("family-lg")
    assert rig.webos == ["Dinner."] and "dropped" not in body


def test_a_person_is_shown_while_the_paired_box_plays(
    monkeypatch: pytest.MonkeyPatch, rig: Rig
) -> None:
    async def busy(_: str) -> str:
        return "box"

    monkeypatch.setattr(tools, "_busy_feeder", busy)
    assert person("family-shield")["shown"] is True and rig.woke == 0


@pytest.mark.parametrize("wakefulness", ["Asleep", "Dozing", "Dreaming"])
def test_a_person_never_wakes_a_sleeping_tv_and_is_told_so(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, wakefulness: str
) -> None:
    async def require_device(dev: dict[str, Any]) -> str:
        return "serial"

    async def read(serial: str, command: str) -> str:
        if command.startswith("pm path"):
            return "package:/data/app/overlay.apk"
        if command.startswith("appops"):
            return "SYSTEM_ALERT_WINDOW: allow"
        assert "mWakefulness" in command, command
        return f"  mWakefulness={wakefulness}"

    def never(*_: Any, **__: Any) -> int:
        raise AssertionError("nothing may be sent to a sleeping TV")

    monkeypatch.setattr(adbops, "toast", REAL_TOAST)
    monkeypatch.setattr(adbops, "require_device", require_device)
    monkeypatch.setattr(adbops, "read", read)
    monkeypatch.setattr(adbops, "overlay_http_post", never)
    rig.awake = False
    body = person("family-shield")
    assert body["error"].startswith("screen_not_on")
    assert body["next_step"] == "Turn the TV on, then send the message again."
    assert rig.woke == 0
    assert messages.history("family-shield")[0]["shown"] is False


@pytest.mark.parametrize("sender", ["operator", "assistant"])
def test_an_agent_message_keeps_quiet_hours_sleep_and_lg_checks(
    rig: Rig, sender: str
) -> None:
    def agent(device: str) -> Any:
        return go(
            tools.do_toast(
                device, "x", sender, False, "media_ready", "family", actor="pat"
            )
        )

    rig.clock = 23 * 60
    assert agent("family-shield")["dropped"] == "quiet_hours"
    rig.clock, rig.awake = 12 * 60, False
    assert agent("family-shield")["dropped"] == "asleep"
    assert agent("family-lg")["dropped"] == "unsupported"
    assert rig.sent == [] and rig.webos == [] and rig.woke == 0


def test_the_mcp_toast_tool_is_never_a_person(rig: Rig) -> None:
    assert go(tools.toast("family-lg", "x"))["dropped"] == "unsupported"
    assert "person" not in inspect.signature(tools.toast).parameters
