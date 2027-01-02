"""Handoff validation uses synthetic sessions and catalog rows only."""

import urllib.request
from collections.abc import Callable
from typing import Any

import pytest

import adbops
import silohandoff as h


def session(**changes: Any) -> dict[str, Any]:
    return {
        "player": "Box",
        "user": "viewer",
        "state": "playing",
        "media_type": "movie",
        "file": "/media/example.mkv",
        "view_offset": "600000",
        "duration": "3600000",
        **changes,
    }


def test_unique_session() -> None:
    assert (
        h.select_session([session()], ["Box"], "viewer")["file"] == "/media/example.mkv"
    )


@pytest.mark.parametrize(
    "sessions",
    [
        [],
        [session(), session()],
        [session(user="other")],
        [session(view_offset="bad")],
        [session(state="stopped")],
        [session(media_type="track")],
    ],
)
def test_refuse_unsafe_session(sessions: list[dict[str, Any]]) -> None:
    with pytest.raises(h.HandoffError):
        h.select_session(sessions, ["Box"], "viewer")


def test_exact_file_unique() -> None:
    row = {
        "content_id": "movie-tmdb-123",
        "versions": [{"file_path": "/media/example.mkv"}],
    }
    assert h.match_file([row], "/media/example.mkv") == "movie-tmdb-123"
    with pytest.raises(h.HandoffError):
        h.match_file(
            [row, {**row, "content_id": "movie-tmdb-456"}], "/media/example.mkv"
        )
    with pytest.raises(h.HandoffError):
        h.match_file([row], "/media/Example.mkv")


def test_missing_player_never_matches_null_alias() -> None:
    with pytest.raises(h.HandoffError):
        h.select_session([session(player=None)], [None, ""], "viewer")


def test_progress_compensates_rewind_and_sends_integer_ms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def api(method: str, path: str, **kwargs: Any) -> Any:
        calls.append((method, path, kwargs))
        if method == "POST":
            return {
                "items": [{"status": "success", "media_item_id": "movie-tmdb-123"}],
                "summary": {"failed": 0},
            }
        return {"items": [{"media_item_id": "movie-tmdb-123", "position_seconds": 607}]}

    monkeypatch.setattr(h, "api", api)
    asyncio.run(h.save_position("movie-tmdb-123", session(), 7))
    item = calls[0][2]["body"]["items"][0]
    assert item["position_ms"] == 607000
    assert type(item["position_ms"]) is int
    assert type(item["duration_ms"]) is int


def test_provider_lookup_never_scans_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    calls: list[tuple[str, str, dict[str, Any]]] = []
    row = {
        "content_id": "movie-tmdb-123",
        "versions": [{"file_path": "/media/example.mkv"}],
    }

    async def api(method: str, path: str, **kwargs: Any) -> Any:
        calls.append((method, path, kwargs))
        return {"items": [row], "unmatched": []}

    monkeypatch.setattr(h, "api", api)
    found = asyncio.run(
        h.catalog_match(
            "/media/example.mkv", {"media_type": "movie", "guids": ["tmdb://123"]}
        )
    )
    assert found == row
    assert calls == [
        (
            "POST",
            "/api/v2/admin/catalog/items/lookup",
            {
                "catalog": True,
                "body": {
                    "items": [{"tmdb_id": "123", "type": "movie"}],
                    "include_file_paths": True,
                },
            },
        )
    ]


def test_redirect_refused() -> None:
    with pytest.raises(h.HandoffError, match="redirect"):
        h.NoRedirect().redirect_request(
            None, None, 302, "Found", {}, "https://example.invalid"
        )


@pytest.mark.parametrize(
    "failure",
    ["gate", "source_changed", "wrong_title", "wrong_position", "progress", "success"],
)
@pytest.mark.parametrize("device_type", ["shield", "firestick"])
def test_handoff_failure_never_claims_playing(
    monkeypatch: pytest.MonkeyPatch, failure: str, device_type: str
) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    import plexnow
    import tools

    dev = {"name": "box-a", "type": device_type}
    monkeypatch.setenv("SILO_HANDOFF_DEVICES", "box-a")
    monkeypatch.setenv("TAUTULLI_USERNAME", "viewer")
    monkeypatch.setattr(tools, "get_device", AsyncMock(return_value=dev))
    monkeypatch.setattr(tools, "plex_names", AsyncMock(return_value=["Box"]))
    source = session(session_key="1", rating_key="12")
    sessions = iter(
        [
            [source],
            [
                {
                    **source,
                    **({"session_key": "2"} if failure == "source_changed" else {}),
                }
            ],
            [source],
        ]
    )
    monkeypatch.setattr(plexnow, "_fetch_sessions", lambda: next(sessions))
    monkeypatch.setattr(plexnow, "_fetch_metadata", lambda _: {})
    monkeypatch.setattr(
        h,
        "catalog_match",
        AsyncMock(return_value={"content_id": "movie-tmdb-123", "title": "Example"}),
    )
    save = AsyncMock(
        side_effect=h.HandoffError("progress refused")
        if failure == "progress"
        else None
    )
    monkeypatch.setattr(h, "save_position", save)
    gate = AsyncMock(return_value={"error": "in_use"} if failure == "gate" else None)
    monkeypatch.setattr(tools, "write_gate", gate)
    monkeypatch.setattr(
        adbops,
        "current_screen",
        AsyncMock(return_value={"package": tools.PLEX_PKG}),
    )
    launch = AsyncMock()
    monkeypatch.setattr(adbops, "view_uri", launch)

    async def wait(
        dev: dict[str, Any], predicate: Callable[[dict[str, Any]], bool], timeout: float
    ) -> tuple[bool, dict[str, Any]]:
        state: dict[str, Any] = {
            "package": "org.siloserver.silo",
            "sessions": [
                {
                    "package": "org.siloserver.silo",
                    "state": "playing",
                    "title": "Other" if failure == "wrong_title" else "Example",
                    "position_ms": 0 if failure == "wrong_position" else 600000,
                }
            ],
        }
        return predicate(state), state

    monkeypatch.setattr(tools, "_wait_screen", wait)
    result = asyncio.run(tools.handoff_to_silo("box-a", force=True))
    if failure == "success":
        assert result["playing"] is True
        assert result["difference_seconds"] == 0
        assert gate.await_count == 3
        assert save.await_args is not None
        assert save.await_args.args[2] == 7
        return
    assert "error" in result and not result.get("playing")
    if failure in {"gate", "source_changed", "progress"}:
        launch.assert_not_called()


def test_episode_uses_one_season_and_exact_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    calls: list[tuple[str, str, dict[str, Any]]] = []
    episode = {
        "content_id": "123456",
        "type": "episode",
        "title": "Example",
        "versions": [{"file_path": "/media/example.mkv"}],
    }

    async def api(method: str, path: str, **kwargs: Any) -> Any:
        calls.append((method, path, kwargs))
        if method == "GET":
            return {
                "items": [
                    {"content_id": "123456", "season_number": 1, "episode_number": 2}
                ]
            }
        if kwargs["body"]["items"] == [{"content_id": "123456"}]:
            return {"items": [episode]}
        assert kwargs["body"]["items"] == [{"tvdb_id": "42"}]
        return {"items": [{"content_id": "series-tvdb-42", "type": "series"}]}

    monkeypatch.setattr(h, "api", api)
    found = asyncio.run(
        h.catalog_match(
            "/media/example.mkv",
            {
                "media_type": "episode",
                "guids": ["tvdb://777"],
                "grandparent_guids": ["tvdb://42"],
                "parent_media_index": "1",
                "media_index": "2",
            },
        )
    )
    assert found == episode
    assert calls[1] == (
        "GET",
        "/api/v2/catalog/series/series-tvdb-42/seasons/1/episodes",
        {"read": True},
    )


def test_aliases_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SILO_HANDOFF_DEVICES", "box-a")
    monkeypatch.setenv("SILO_PLEX_PLAYERS", '{"box-a":"Bedroom Box"}')
    assert h.player_names("box-a", ["Box"]) == ["Box", "Bedroom Box"]
    for value in ("invalid", "[]", '{"box-a":null}', '{"other":"Box"}'):
        monkeypatch.setenv("SILO_PLEX_PLAYERS", value)
        with pytest.raises(h.HandoffError):
            h.player_names("box-a", ["Box"])


def test_request_routes_keys_without_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    calls: list[Any] = []

    class Response(io.BytesIO):
        status = 200

    class Opener:
        def open(self, request: Any, timeout: int) -> Response:
            calls.append(request)
            return Response(b'{"items":[]}')

    def opener(handler: Any) -> Opener:
        assert isinstance(handler, h.NoRedirect)
        return Opener()

    monkeypatch.setenv("SILO_URL", "https://example.invalid")
    monkeypatch.setenv("SILO_PROFILE_ID", "profile-a")
    monkeypatch.setenv("SILO_API_KEY", "watch-test")
    monkeypatch.setenv("SILO_READ_KEY", "read-test")
    monkeypatch.setenv("SILO_CATALOG_KEY", "catalog-test")
    monkeypatch.setattr(urllib.request, "build_opener", opener)
    h.request("GET", "/api/v2/progress")
    h.request("GET", "/api/v2/catalog", read=True)
    h.request(
        "POST", "/api/v2/admin/catalog/items/lookup", catalog=True, body={"items": []}
    )
    assert [r.get_header("Authorization") for r in calls] == [
        "Bearer watch-test",
        "Bearer read-test",
        "Bearer catalog-test",
    ]
    assert all(r.get_header("X-profile-id") == "profile-a" for r in calls)
    assert all("test" not in r.full_url for r in calls)
