"""LG webOS TVs through aiowebostv. Client keys live in WEBOS_KEYS_FILE, never in git."""

import asyncio
import contextlib
import json
import os
import re
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, cast

import aiohttp
from aiowebostv import WebOsClient, WebOsTvConnectionError
from aiowebostv.exceptions import WebOsTvCommandError, WebOsTvRegistrationError

import inputs
from inventory import DeviceError, load_sites, run

WEBOS_KEYS_FILE = Path(os.environ.get("WEBOS_KEYS_FILE", "/config/webos-keys.json"))
WOL_KEY = Path(os.environ.get("WOL_KEY_FILE", "/config/wol-ssh/id_ed25519"))
# WOL_MODE=local sends the magic packet from this container (host network or a broadcast-capable
# network) instead of through the site's ssh wol_relay.
WOL_MODE = os.environ.get("WOL_MODE", "relay").strip().lower()
WOL_BROADCAST = os.environ.get("WOL_BROADCAST", "255.255.255.255")
WOL_PORT = int(os.environ.get("WOL_PORT", "9"))
WEBOS_TIMEOUT_S = 15
WEBOS_PAIR_TIMEOUT_S = 60
WOL_TIMEOUT_S = 20
RETRY_DELAY_S = 1.0
# aiowebostv 2 wraps every connect failure in WebOsTvConnectionError, which is not an OSError.
RETRYABLE = (TimeoutError, OSError, aiohttp.ClientError, WebOsTvConnectionError)
# A TV in standby closes the handshake; aiowebostv 2 words it "Connection closed during handshake".
HANDSHAKE_CLOSED = "Connection closed during handshake"
STANDBY_MARK = "handshake closed by the TV"
MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
TOAST_MAX_CHARS = 200
# The panel page gives up on a reply after 25 s. This plus tools.PERSON_LOCK_WAIT_S stays under that.
PERSON_TOAST_TIMEOUT_S = 18

# Allowlisted key name -> pointer-socket button name (aiowebostv.buttons.BUTTONS).
BUTTONS = {
    "HOME": "HOME",
    "BACK": "BACK",
    "DPAD_UP": "UP",
    "DPAD_DOWN": "DOWN",
    "DPAD_LEFT": "LEFT",
    "DPAD_RIGHT": "RIGHT",
    "DPAD_CENTER": "ENTER",
    "MEDIA_PLAY": "PLAY",
    "MEDIA_PAUSE": "PAUSE",
    "MEDIA_STOP": "STOP",
    "MEDIA_FAST_FORWARD": "FASTFORWARD",
    "MEDIA_REWIND": "REWIND",
}


def read_keys() -> dict[str, str]:
    try:
        data: dict[str, str] = json.loads(WEBOS_KEYS_FILE.read_text())
        return data
    except FileNotFoundError:
        return {}


def is_paired(name: str) -> bool:
    return bool(read_keys().get(name))


def write_key(name: str, key: str) -> None:
    keys = {**read_keys(), name: key}
    tmp = WEBOS_KEYS_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(keys, fh, indent=2)
    tmp.replace(WEBOS_KEYS_FILE)


@contextlib.asynccontextmanager
async def client(
    dev: dict[str, Any], key: str | None, timeout: float = WEBOS_TIMEOUT_S
) -> AsyncIterator[WebOsClient]:
    tv = WebOsClient(dev["ip"], key)
    try:
        async with asyncio.timeout(timeout):
            await tv.connect()
        yield tv
    finally:
        await tv.disconnect()


async def call[T](dev: dict[str, Any], fn: Callable[[WebOsClient], Awaitable[T]]) -> T:
    """Connect with the stored client key, run fn, and retry once on a timeout or socket error.

    A fresh WebOsClient per attempt re-registers with the stored key, so a stale socket (TV
    standby, container recreate) cannot poison the retry. fn is bounded by WEBOS_TIMEOUT_S too.
    """
    key = read_keys().get(dev["name"])
    if not key:
        raise DeviceError("pairing pending: call webos_pair and press Allow on the TV")
    for attempt in (1, 2):
        try:
            async with client(dev, key) as tv:
                async with asyncio.timeout(WEBOS_TIMEOUT_S):
                    return await fn(tv)
        except DeviceError:
            raise
        except RETRYABLE as exc:
            if attempt == 2:
                mark = (
                    STANDBY_MARK if HANDSHAKE_CLOSED in str(exc) else type(exc).__name__
                )
                raise DeviceError(
                    f"webOS call timed out after one reconnect ({mark})"
                ) from None
            await asyncio.sleep(RETRY_DELAY_S)
        except Exception as exc:  # noqa: BLE001 - aiowebostv raises aiohttp, pairing, and command errors
            raise DeviceError(f"webOS call failed: {type(exc).__name__}") from None
    raise AssertionError("unreachable")


# com.webos.media/getForegroundAppInfo playState values that prove nobody is watching
# (aiowebostv get_media_foreground_app); any other value counts as in use.
IDLE_PLAY_STATES = frozenset({"unloaded"})
PLAY_STATE_TIMEOUT_S = 5


async def play_states(dev: dict[str, Any]) -> list[str]:
    """playState of each media pipeline in front; [] when there is none or the TV is in standby.

    One bounded attempt, no reconnect: the in-use check runs before every agent command and an
    off TV must not stall it. Raises DeviceError when the state cannot be read.
    """
    key = read_keys().get(dev["name"])
    if not key:
        raise DeviceError("pairing pending: call webos_pair and press Allow on the TV")
    try:
        async with asyncio.timeout(PLAY_STATE_TIMEOUT_S):
            async with client(dev, key, PLAY_STATE_TIMEOUT_S) as tv:
                info = await tv.get_media_foreground_app()
    except Exception as exc:  # noqa: BLE001 - aiowebostv raises aiohttp, pairing, and command errors
        if HANDSHAKE_CLOSED in str(exc):
            return []
        raise DeviceError(
            f"webOS play state unreadable: {type(exc).__name__}"
        ) from None
    return [str(entry.get("playState", "")) for entry in info]


async def shown(dev: dict[str, Any]) -> tuple[str, list[dict[str, Any]]] | None:
    """(front app id, inputs) of a TV that is on; None when it is off or cannot be reached.

    One bounded attempt, like play_states. Raises DeviceError when an on TV cannot be read.
    """
    key = read_keys().get(dev["name"])
    if not key:
        raise DeviceError("pairing pending: call webos_pair and press Allow on the TV")
    connected = False
    try:
        async with asyncio.timeout(PLAY_STATE_TIMEOUT_S):
            async with client(dev, key, PLAY_STATE_TIMEOUT_S) as tv:
                connected = True
                if not tv.tv_state.is_on:
                    return None
                found = inputs.from_webos(
                    cast(list[dict[str, Any]], await tv.get_inputs() or [])
                )
                return str(tv.tv_state.current_app_id or ""), found
    except Exception as exc:  # noqa: BLE001 - aiowebostv raises aiohttp, pairing, and command errors
        # A TV that rejects registration or a request answered, so it is on. So did one that
        # ran out our own time limit: aiowebostv raises WebOsTvConnectionError for a silent host.
        answered = isinstance(
            exc, (TimeoutError, WebOsTvRegistrationError)
        ) or isinstance(exc.__cause__, WebOsTvCommandError)
        if not connected and not answered and isinstance(exc, RETRYABLE):
            return None
        raise DeviceError(f"webOS screen unreadable: {type(exc).__name__}") from None


async def status(dev: dict[str, Any]) -> dict[str, Any]:
    if not is_paired(dev["name"]):
        return {
            "webos_state": "not_paired",
            "hint": "pairing pending: call webos_pair once; press Allow on the TV",
        }

    async def read(tv: WebOsClient) -> dict[str, Any]:
        st = tv.tv_state
        inputs = cast(list[dict[str, Any]], await tv.get_inputs() or [])
        current_input = next(
            (i["id"] for i in inputs if i.get("appId") == st.current_app_id),
            None,
        )
        input_ids = {i["id"] for i in inputs}
        return {
            "webos_state": "connected",
            "is_on": st.is_on,
            "is_screen_on": st.is_screen_on,
            "power_state": st.power_state.get("state"),
            "current_app": st.current_app_id,
            "current_input": current_input,
            "input_errors": {
                key: f"Unknown configured input {key}"
                for key in dev.get("inputs", {})
                if key not in input_ids
            },
            "volume": st.volume,
            "muted": st.muted,
        }

    try:
        return await call(dev, read)
    except DeviceError as exc:
        state = "standby" if STANDBY_MARK in str(exc) else "unreachable"
        return {"webos_state": state, "detail": str(exc)}


async def pair(dev: dict[str, Any]) -> dict[str, Any]:
    try:
        async with client(dev, None, WEBOS_PAIR_TIMEOUT_S) as tv:
            write_key(dev["name"], str(tv.client_key))
    except Exception as exc:  # noqa: BLE001 - aiowebostv raises aiohttp, pairing, and command errors
        raise DeviceError(f"pairing failed: {type(exc).__name__}") from None
    return {"paired": True}


def wol_via(relay: str | None) -> str | None:
    """Wake path label for status: the relay in relay mode, "local" in local mode."""
    return "local" if WOL_MODE == "local" else relay


def _send_magic_packet(mac: str) -> None:
    packet = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (WOL_BROADCAST, WOL_PORT))


async def wake(dev: dict[str, Any]) -> dict[str, Any]:
    """Send a magic packet from the site's WoL relay; a packet from the server does not cross a routed link."""
    mac = str(dev.get("mac") or "")
    if not MAC_RE.match(mac):
        raise DeviceError(
            f"{dev['name']} has no valid mac in devices.yml",
            cause="WoL needs the TV's MAC address.",
            next_step="Add mac: to the device in devices.yml.",
        )
    if WOL_MODE == "local":
        try:
            _send_magic_packet(mac)
        except OSError as exc:
            raise DeviceError(
                f"local WoL failed: {exc}",
                cause="The container could not send a broadcast packet.",
                next_step="Run the container on the host network, or set WOL_BROADCAST to the LAN broadcast address.",
            ) from None
        return {"wol_sent": mac, "via": "local"}
    relay = ((await load_sites()).get(str(dev.get("site"))) or {}).get("wol_relay")
    if not relay:
        raise DeviceError(
            f"no wol_relay for site {dev.get('site')!r} in devices.yml",
            cause="No LAN host is configured to send WoL for this site.",
            next_step="Set sites.<site>.wol_relay (user@host) in devices.yml.",
        )
    if not WOL_KEY.exists():
        raise DeviceError(
            f"WoL relay key missing at {WOL_KEY}",
            cause="The container has no SSH key for the WoL relay yet.",
            next_step=f"Install the forced-command key at {WOL_KEY} and its authorized_keys entry on {relay}.",
        )
    rc, _, err = await run(
        "ssh",
        "-i",
        str(WOL_KEY),
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        f"UserKnownHostsFile={WOL_KEY.parent / 'known_hosts'}",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=8",
        relay,
        "wol",
        mac,
        timeout=WOL_TIMEOUT_S,
    )
    if rc != 0:
        raise DeviceError(
            f"WoL relay {relay} failed: {err[:200]}",
            cause="The WoL relay host rejected or did not answer the SSH request.",
            next_step="Check the relay host is up and the key's authorized_keys entry exists.",
        )
    return {"wol_sent": mac, "via": relay}


VOLUME_KEYS = frozenset({"VOLUME_UP", "VOLUME_DOWN", "VOLUME_MUTE"})


async def send_key(dev: dict[str, Any], key: str) -> dict[str, Any]:
    if key == "WAKEUP":
        return await wake(dev)

    async def press(tv: WebOsClient) -> None:
        if key in BUTTONS:
            await tv.button(BUTTONS[key])
        elif key == "MEDIA_PLAY_PAUSE":
            await tv.button("PAUSE" if tv.tv_state.media_state else "PLAY")
        elif key == "VOLUME_UP":
            await tv.volume_up()
        elif key == "VOLUME_DOWN":
            await tv.volume_down()
        elif key == "VOLUME_MUTE":
            await tv.set_mute(not tv.tv_state.muted)
        elif key == "SLEEP":
            await tv.power_off()
        else:
            raise DeviceError(f"unsupported_on_device: {key} has no webOS mapping")

    volume: dict[str, Any] = {}

    async def press_and_read(tv: WebOsClient) -> None:
        await press(tv)
        if key in VOLUME_KEYS:
            volume["volume"] = await tv.get_volume()
            volume["muted"] = await tv.get_muted()

    await call(dev, press_and_read)
    return {"sent": key, **volume}


async def list_apps(dev: dict[str, Any]) -> list[dict[str, str]]:
    async def read(tv: WebOsClient) -> dict[str, Any]:
        return dict(tv.tv_state.apps or {})

    apps = await call(dev, read)
    return sorted(
        (
            {"id": app_id, "title": str(app.get("title", app_id))}
            for app_id, app in apps.items()
        ),
        key=lambda a: a["title"].lower(),
    )


async def list_inputs(dev: dict[str, Any]) -> list[dict[str, Any]]:
    """The TV's external inputs (ssap tv/getExternalInputList), named by label, port, and CEC device."""

    async def read(tv: WebOsClient) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], await tv.get_inputs() or [])

    return inputs.from_webos(await call(dev, read))


async def audio_settings(dev: dict[str, Any]) -> dict[str, Any]:
    """Read-only: sound output (ssap com.webos.service.apiadapter/audio/getSoundOutput) and SimpLink.

    SimpLink is category "other", key simplinkEnable, read through settings/getSystemSettings.
    The ssap allowlist refuses simplinkAutoPowerOn and multi-key reads that include it.
    """

    async def read(tv: WebOsClient) -> dict[str, Any]:
        res = await tv.request(
            "settings/getSystemSettings",
            {"category": "other", "keys": ["simplinkEnable"]},
        )
        return {
            "sound_output": await tv.get_sound_output(),
            "simplink": (res.get("settings") or {}).get("simplinkEnable"),
        }

    return await call(dev, read)


async def set_input(dev: dict[str, Any], input_id: str) -> dict[str, Any]:
    """Switch to an explicit input. There is no default: the id must be in list_inputs."""
    if not input_id:
        raise DeviceError("set_input needs an explicit input id; call list_inputs")
    valid = {i["id"] for i in await list_inputs(dev)}
    if input_id not in valid:
        raise DeviceError(f"{input_id!r} is not an input on this TV; call list_inputs")

    async def switch(tv: WebOsClient) -> None:
        await tv.set_input(input_id)

    await call(dev, switch)
    return {"input": input_id}


async def launch(dev: dict[str, Any], app_id: str) -> dict[str, Any]:
    async def go(tv: WebOsClient) -> None:
        if app_id not in (tv.tv_state.apps or {}):
            raise DeviceError(f"{app_id!r} is not in the TV's app list; call list_apps")
        await tv.launch_app(app_id)

    await call(dev, go)
    return {"launched": app_id}


async def toast(
    dev: dict[str, Any], message: str, require_screen: bool = False
) -> dict[str, Any]:
    """Show a message.

    require_screen=True sends it at most once, and raises screen_not_on or no_answer when it was not
    sent, or unconfirmed when it was sent and the TV did not reply.
    """
    text = message.strip()
    if not text or len(text) > TOAST_MAX_CHARS:
        raise DeviceError(f"toast needs 1-{TOAST_MAX_CHARS} characters")
    unconfirmed = DeviceError("unconfirmed: message sent, no reply from the TV")
    sent = False

    async def show(tv: WebOsClient) -> None:
        nonlocal sent
        if require_screen:
            if sent:
                raise unconfirmed
            if not tv.tv_state.is_screen_on:
                raise DeviceError("screen_not_on: the TV's screen is off")
            sent = True
        await tv.send_message(text)

    if not require_screen:
        await call(dev, show)
        return {"toast": text}
    try:
        async with asyncio.timeout(PERSON_TOAST_TIMEOUT_S):
            await call(dev, show)
    except TimeoutError:
        if sent:
            raise unconfirmed from None
        raise DeviceError(
            f"no_answer: nothing from the TV in {PERSON_TOAST_TIMEOUT_S} s"
        ) from None
    except DeviceError as exc:
        if sent and "timed out" in str(exc):
            raise unconfirmed from None
        if STANDBY_MARK in str(exc):
            raise DeviceError("screen_not_on: the TV is in standby") from None
        if "timed out" in str(exc):
            raise DeviceError(f"no_answer: {exc}") from None
        raise
    return {"toast": text}
