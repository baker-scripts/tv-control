"""Strict Plex-to-Silo matching and credential-safe API transport."""

import asyncio
import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, cast

from inventory import DeviceError


class HandoffError(DeviceError):
    """A handoff cannot safely continue."""


def number(value: Any) -> float:
    try:
        result = float(value)
    except ValueError, TypeError:
        raise HandoffError("invalid playback position") from None
    if not math.isfinite(result) or result < 0:
        raise HandoffError("invalid playback position")
    return result


def select_session(
    sessions: list[dict[str, Any]],
    names: list[str | None],
    username: str,
    machine_id: str | None = None,
) -> dict[str, Any]:
    # Match the inventory's aliases exactly, avoiding normalized name collisions.
    wanted = {name for name in names if isinstance(name, str) and name.strip()}
    candidates = [
        s
        for s in sessions
        if (
            s.get("machine_id") == machine_id
            if machine_id
            else s.get("player") in wanted
        )
    ]
    if len(candidates) != 1:
        raise HandoffError("exactly one Plex session must match this device")
    session = candidates[0]
    if not username or session.get("user") != username:
        raise HandoffError("Plex session belongs to another user")
    if session.get("state") not in {"playing", "paused"}:
        raise HandoffError("Plex session is not playing or paused")
    if session.get("media_type") not in {"movie", "episode"} or not session.get("file"):
        raise HandoffError("Plex session has no supported video file")
    position, duration = (
        number(session.get("view_offset")),
        number(session.get("duration")),
    )
    if duration <= 0 or position >= duration:
        raise HandoffError("Plex session position is outside its duration")
    return session


def match_file(items: list[dict[str, Any]], path: str) -> str:
    matches = {
        str(item["content_id"])
        for item in items
        if any(version.get("file_path") == path for version in item.get("versions", []))
    }
    if len(matches) != 1:
        raise HandoffError("exact file path must match one Silo content ID")
    result = matches.pop()
    if not re.fullmatch(r"[A-Za-z0-9_:-]{1,160}", result):
        raise HandoffError("invalid Silo content ID")
    return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise HandoffError("Silo API redirect refused")


def request(
    method: str,
    path: str,
    *,
    catalog: bool = False,
    read: bool = False,
    body: dict[str, Any] | None = None,
) -> Any:
    base = os.environ.get("SILO_URL", "").rstrip("/")
    key = os.environ.get(
        "SILO_CATALOG_KEY" if catalog else "SILO_READ_KEY" if read else "SILO_API_KEY",
        "",
    )
    profile = os.environ.get("SILO_PROFILE_ID", "")
    parsed = urllib.parse.urlsplit(base)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or not key
        or not profile
        or not path.startswith("/api/v2/")
    ):
        raise HandoffError("Silo handoff API is not configured")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "X-Profile-ID": profile,
    }
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(NoRedirect()).open(
            req, timeout=10
        ) as response:
            if response.status != 200:
                raise HandoffError("Silo API returned an unexpected status")
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise HandoffError("Silo response exceeded read limit")
        return json.loads(raw) if raw else None
    except urllib.error.URLError, OSError, ValueError:
        raise HandoffError("Silo API request failed") from None


async def api(
    method: str,
    path: str,
    *,
    catalog: bool = False,
    read: bool = False,
    body: dict[str, Any] | None = None,
) -> Any:
    return await asyncio.to_thread(
        request, method, path, catalog=catalog, read=read, body=body
    )


def player_names(device: str, names: list[str | None]) -> list[str | None]:
    try:
        aliases = json.loads(os.environ.get("SILO_PLEX_PLAYERS", "{}"))
    except ValueError:
        raise HandoffError("SILO_PLEX_PLAYERS must be a JSON object") from None
    if not isinstance(aliases, dict) or any(
        not isinstance(k, str)
        or not k.strip()
        or not isinstance(v, str)
        or not v.strip()
        for k, v in aliases.items()
    ):
        raise HandoffError("SILO_PLEX_PLAYERS must map device names to player names")
    if any(
        key not in os.environ.get("SILO_HANDOFF_DEVICES", "").split(",")
        for key in aliases
    ):
        raise HandoffError(
            "SILO_PLEX_PLAYERS contains a device outside the handoff allowlist"
        )
    return [*names, aliases.get(device)]


async def catalog_match(path: str, metadata: dict[str, Any]) -> dict[str, Any]:
    episode = metadata.get("media_type") == "episode"
    refs = []
    for guid in metadata.get("grandparent_guids" if episode else "guids", []):
        if not isinstance(guid, str):
            continue
        match = re.fullmatch(r"(imdb|tvdb|tmdb)://(tt[0-9]+|[0-9]+)", guid)
        if not match:
            continue
        provider, identifier = match.groups()
        ref = {provider + "_id": identifier}
        if provider == "tmdb":
            ref["type"] = "series" if episode else "movie"
        refs.append(ref)
    if not refs:
        raise HandoffError("Plex metadata has no supported provider IDs")
    reply = await api(
        "POST",
        "/api/v2/admin/catalog/items/lookup",
        catalog=True,
        body={"items": refs[:200], "include_file_paths": True},
    )
    items = cast(list[dict[str, Any]], reply["items"])
    if episode:
        if len(items) != 1 or items[0].get("type") != "series":
            raise HandoffError("episode series must match one Silo series")
        season = str(metadata.get("parent_media_index", ""))
        number = str(metadata.get("media_index", ""))
        if not re.fullmatch(r"[0-9]{1,5}", season) or not re.fullmatch(
            r"[0-9]{1,5}", number
        ):
            raise HandoffError("Plex season and episode numbers are required")
        series = urllib.parse.quote(str(items[0]["content_id"]), safe="")
        episodes = await api(
            "GET",
            f"/api/v2/catalog/series/{series}/seasons/{season}/episodes",
            read=True,
        )
        candidates = [
            row
            for row in episodes["items"]
            if str(row.get("season_number")) == season
            and str(row.get("episode_number")) == number
        ]
        if len(candidates) != 1:
            raise HandoffError("episode number must match one Silo episode")
        reply = await api(
            "POST",
            "/api/v2/admin/catalog/items/lookup",
            catalog=True,
            body={
                "items": [{"content_id": candidates[0]["content_id"]}],
                "include_file_paths": True,
            },
        )
        items = cast(list[dict[str, Any]], reply["items"])
    content_id = match_file(items, path)
    return next(item for item in items if item["content_id"] == content_id)


async def save_position(
    content_id: str, session: dict[str, Any], rewind: float
) -> float:
    position = int(number(session["view_offset"]))
    position += int(rewind * 1000) if position >= 30000 else 0
    if position >= number(session["duration"]):
        raise HandoffError("resume compensation exceeds the video duration")
    reply = await api(
        "POST",
        "/api/v2/sync/progress",
        body={
            "items": [
                {
                    "media_item_id": content_id,
                    "position_ms": position,
                    "duration_ms": int(number(session["duration"])),
                    "force_overwrite": True,
                }
            ]
        },
    )
    if (
        reply.get("summary", {}).get("failed") != 0
        or len(reply.get("items", [])) != 1
        or reply["items"][0].get("status") != "success"
        or reply["items"][0].get("media_item_id") != content_id
    ):
        raise HandoffError("Silo did not acknowledge the progress write")
    progress = (await api("GET", "/api/v2/progress?limit=200"))["items"]
    found = [row for row in progress if row.get("media_item_id") == content_id]
    if (
        len(found) != 1
        or abs(number(found[0].get("position_seconds")) - position / 1000) > 1
    ):
        raise HandoffError("Silo saved progress was not confirmed")
    return position / 1000
