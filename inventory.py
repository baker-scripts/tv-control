"""devices.yml inventory, the subprocess runner, and per-device locks."""

import asyncio
import contextlib
import difflib
import json
import os
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

DEVICES_FILE = Path(os.environ.get("DEVICES_FILE", "/scripts/devices.yml"))
# Set TV_SITE to load only that site's devices (one instance per site); empty loads all.
TV_SITE = os.environ.get("TV_SITE", "").strip()
DEFAULT_TIMEOUT_S = 20
# A caller waits this long for a device another action holds, then gets "busy".
LOCK_WAIT_S = 30

_locks: dict[str, asyncio.Lock] = {}


# (substring of the lowercased message, cause, next step); first match wins.
ERROR_HINTS = (
    (
        "screen_not_on",
        "The TV's screen is off or showing the screen saver.",
        "Turn the TV on, then send the message again.",
    ),
    (
        "no_answer",
        "The TV did not answer in time; it may be asleep or off.",
        "Turn the TV on, then send the message again.",
    ),
    (
        "unconfirmed",
        "The message was sent, but the TV did not reply.",
        "Look at the TV before you send it again.",
    ),
    (
        "unauthorized",
        "The device has not trusted this ADB key.",
        "On the TV, tick 'Always allow from this computer' and press Allow, then retry.",
    ),
    (
        "allowlist",
        "This TV has an allowed_apps list in devices.yml and the app is not on it.",
        "Pick an app on the list (list_apps shows them), or add its package id to allowed_apps.",
    ),
    (
        "protected_target",
        "Automation never opens an app store, Settings, or an account sign-in screen.",
        "Ask someone at the TV to open it with the remote.",
    ),
    (
        "ambiguous_app",
        "More than one app on this TV matches that name.",
        "Pick one from candidates and pass its id.",
    ),
    (
        "unknown_app",
        "No app on this TV matches that name.",
        "Pick one from candidates, call list_apps, or add an app_aliases entry in devices.yml.",
    ),
    (
        "denylist",
        "The app is on the tv-control denylist (denied_apps in devices.yml).",
        "Pick a different app; the denylist is edited in devices.yml.",
    ),
    (
        "pending",
        "The device is marked status: pending in devices.yml or its webOS pairing is unfinished.",
        "Finish enrolment (set its ip and drop status: pending), or for webOS call webos_pair and press Allow on the TV.",
    ),
    (
        "unsupported_on_device",
        "The device type or capabilities do not support this verb.",
        "Check capabilities in devices.yml, or use a verb the device supports.",
    ),
    (
        "busy",
        "Another action holds this device.",
        "Wait about 30 s and retry.",
    ),
    (
        "unknown device",
        "No device with that name is in devices.yml.",
        "Call list_devices for valid names.",
    ),
    (
        "timed out",
        "The device did not answer in time.",
        "Check the TV is on and on the network, retry once, then run health for it.",
    ),
    (
        "timeout",
        "The device did not answer in time.",
        "Check the TV is on and on the network, retry once, then run health for it.",
    ),
    (
        "offline",
        "The device did not answer over ADB on any address listed after 'tried'.",
        "Check it is powered and on the network. The LAN route (site subnet router), tailnet_ip, and tailnet_fqdn from devices.yml are tried in turn; if all fail, check the site's router and that Tailscale is connected on the device.",
    ),
)
DEFAULT_HINT = (
    "The command failed on the device.",
    "Run device_status for the device, then retry.",
)


class DeviceError(Exception):
    """A device lookup or command failed; the message is safe to return.

    cause and next_step default from ERROR_HINTS by message text.
    """

    def __init__(
        self, message: str, cause: str | None = None, next_step: str | None = None
    ) -> None:
        super().__init__(message)
        low = message.lower()
        hint = next((h for h in ERROR_HINTS if h[0] in low), (None, *DEFAULT_HINT))
        self.cause = cause or hint[1]
        self.next_step = next_step or hint[2]

    def body(self) -> dict[str, str]:
        return {"error": str(self), "cause": self.cause, "next_step": self.next_step}


async def run(
    *argv: str, timeout: float = DEFAULT_TIMEOUT_S, merge_stderr: bool = False
) -> tuple[int, bytes, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, b"", f"timeout after {timeout:.0f} s"
    return proc.returncode or 0, out, (err or b"").decode(errors="replace").strip()


async def _yq(expr: str) -> Any:
    rc, out, err = await run("yq", "-o=json", expr, str(DEVICES_FILE), timeout=10)
    if rc != 0:
        raise DeviceError(f"cannot parse {DEVICES_FILE}: {err}")
    return json.loads(out)


async def load_devices() -> list[dict[str, Any]]:
    devices: list[dict[str, Any]] = await _yq(".devices") or []
    if TV_SITE:
        devices = [d for d in devices if d.get("site") == TV_SITE]
    return devices


async def load_sites() -> dict[str, dict[str, Any]]:
    sites: dict[str, dict[str, Any]] = await _yq(".sites // {}") or {}
    if TV_SITE:
        sites = {k: v for k, v in sites.items() if k == TV_SITE}
    return sites


def is_active(dev: dict[str, Any]) -> bool:
    return bool(dev.get("ip")) and dev.get("status") != "pending"


async def load_denied_apps() -> list[str]:
    return [str(x).lower() for x in await _yq(".denied_apps // []") or []]


async def load_quick_apps() -> list[dict[str, Any]]:
    return await _yq(".quick_apps // []") or []


async def load_app_aliases() -> dict[str, Any]:
    """Top-level app_aliases (spoken name -> package id or list of ids); optional, default empty."""
    aliases = await _yq(".app_aliases // {}")
    return aliases if isinstance(aliases, dict) else {}


async def load_message_policy() -> dict[str, Any]:
    policy = await _yq(".messages")
    if not isinstance(policy, dict) or not policy:
        raise DeviceError(f"no messages: policy block in {DEVICES_FILE}")
    return policy


def require_capability(dev: dict[str, Any], cap: str) -> None:
    if cap not in (dev.get("capabilities") or []):
        raise DeviceError(
            f"unsupported_on_device: {dev['name']} has no {cap!r} capability in devices.yml"
        )


def _words(text: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9]+", text.lower()) if w}


def unknown_device_message(name: str, devices: list[dict[str, Any]]) -> str:
    """The error text for a name that is not in devices.yml: near matches, then every active name."""
    active = [str(d.get("name")) for d in devices if is_active(d) and d.get("name")]
    asked = _words(name)
    near = [
        str(d["name"])
        for d in devices
        if is_active(d)
        and asked
        and asked <= _words(f"{d.get('name', '')} {d.get('label', '')}")
    ] or difflib.get_close_matches(name.lower(), active, n=3, cutoff=0.8)
    hint = f"did you mean {', '.join(near)}? " if near else ""
    return f"unknown device {name!r}; {hint}valid: {', '.join(active)}"


async def get_device(name: str) -> dict[str, Any]:
    devices = await load_devices()
    for dev in devices:
        if dev.get("name") == name:
            if dev.get("status") == "pending":
                raise DeviceError(f"{name} is status: pending in devices.yml")
            if not dev.get("ip"):
                raise DeviceError(f"{name} has no ip in devices.yml yet (pending)")
            return dev
    raise DeviceError(unknown_device_message(name, devices))


@contextlib.asynccontextmanager
async def device_lock(name: str, wait_s: float = LOCK_WAIT_S) -> AsyncIterator[None]:
    """Serialize every action on one device (or one site scan)."""
    lock = _locks.setdefault(name, asyncio.Lock())
    try:
        async with asyncio.timeout(wait_s):
            await lock.acquire()
    except TimeoutError:
        raise DeviceError(f"{name} is busy with another action; retry later") from None
    try:
        yield
    finally:
        lock.release()
