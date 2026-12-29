"""Unit tests of the PodMe API layer: pure parsing and the shapes of write requests."""

import json
import time
from collections.abc import AsyncGenerator
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import podme.api
from music_assistant.helpers.throttle_retry import ThrottlerManager
from podme.api import (
    PodMeApi,
    display_name_of_user,
    episode_completed,
    parse_playinfo_timestamp,
)

# a stored session valid for the length of a test, so no request touches Schibsted
FUTURE = int(time.time()) + 3600
STORED_SESSION = json.dumps(
    {
        "scope": "openid offline_access",
        "token_type": "Bearer",
        "access_token": "token-1",
        "refresh_token": "refresh-1",
        "expires_in": 3600,
        "id_token": "token-2",
        "expiration_time": FUTURE,
    }
)


@pytest.fixture
async def session() -> AsyncGenerator[aiohttp.ClientSession]:
    """Give the tests an aiohttp session, closed with the test."""
    async with aiohttp.ClientSession() as client:
        yield client


class FakePodMe:
    """A stand-in for api.podme.com that records the write requests it serves."""

    def __init__(self) -> None:
        """Serve nothing but the write endpoints, recording what arrives."""
        self.requests: list[tuple[str, str]] = []
        self.bodies: list[dict[str, Any]] = []
        self.server = TestServer(web.Application())
        self.server.app.router.add_patch("/mobile/api/v2/episodes/{eid}/{mark}", self._write)
        self.server.app.router.add_post("/mobile/api/v3/episodes/player-update", self._write)

    async def _write(self, request: web.Request) -> web.Response:
        """Record the request and answer as PodMe accepts one."""
        self.requests.append((request.method, request.path))
        if request.can_read_body:
            self.bodies.append(await request.json())
        return web.Response(status=200)

    def url(self) -> str:
        """Return the base url to point PodMeApi at."""
        return str(self.server.make_url("/")).rstrip("/")


# --- pure parsers ------------------------------------------------------------


def _user(**fields: Any) -> dict[str, Any]:
    """Return a v2/user payload with the given fields."""
    return dict(fields)


def test_display_name_prefers_the_full_name() -> None:
    """The account's own name wins over the fallbacks."""
    user = _user(fullName="Tea Fyksen", email="tea@example.com", username="teaf")
    assert display_name_of_user(user) == "Tea Fyksen"


def test_display_name_falls_back_through_the_candidates() -> None:
    """Each known field is tried in turn, the e-mail's local part last."""
    assert display_name_of_user(_user(displayName="Tea")) == "Tea"
    assert display_name_of_user(_user(name="Tea")) == "Tea"
    assert display_name_of_user(_user(username="teaf")) == "teaf"
    assert display_name_of_user(_user(email="tea@example.com")) == "tea"


def test_display_name_skips_empty_and_unreadable_values() -> None:
    """A blank or non-string field is passed over, not returned."""
    assert (
        display_name_of_user(_user(fullName="  ", username=None, email="t e@example.com")) == "t e"
    )
    assert display_name_of_user(_user(fullName=42, email="not-an-email")) is None
    assert display_name_of_user({}) is None


def test_episode_completed_reads_the_finished_flag() -> None:
    """The finished flag is hasCompleted; hasPlayed only stands in when it is absent."""
    assert episode_completed({"hasCompleted": True, "hasPlayed": False}) is True
    assert episode_completed({"hasCompleted": False, "hasPlayed": False}) is False
    assert episode_completed({"hasCompleted": None, "hasPlayed": True}) is True
    assert episode_completed({"hasPlayed": True}) is True
    assert episode_completed({}) is False


def test_parse_playinfo_timestamp_skips_the_never_placeholder() -> None:
    """The .NET default date PodMe sends is no timestamp; a real one parses."""
    assert parse_playinfo_timestamp("0001-01-01T00:00:00+00:00") is None
    assert parse_playinfo_timestamp("2026-12-25T15:35:15+00:00") is not None
    assert parse_playinfo_timestamp(None) is None
    assert parse_playinfo_timestamp("") is None
    assert parse_playinfo_timestamp("not a date") is None


# --- write request shapes ----------------------------------------------------


async def _api(session: aiohttp.ClientSession) -> PodMeApi:
    """Return a PodMeApi with a stored session that needs no login."""
    return PodMeApi(
        session,
        email="u@example.com",
        password="pw",  # noqa: S106 - a dummy, never sent anywhere
        region="NO",
        throttler=ThrottlerManager(rate_limit=5, period=1),
        credentials=STORED_SESSION,
    )


async def test_mark_played_hits_the_completed_endpoints(
    session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finished episode is reported to the endpoints PodMe answers."""
    fake = FakePodMe()
    await fake.server.start_server()
    try:
        monkeypatch.setattr(podme.api, "API_BASE", fake.url())
        api = await _api(session)

        assert await api.mark_played(42, played=True) is True
        assert await api.mark_played(42, played=False) is True

        assert fake.requests == [
            ("PATCH", "/mobile/api/v2/episodes/42/completed"),
            ("PATCH", "/mobile/api/v2/episodes/42/uncompleted"),
        ]
    finally:
        await fake.server.close()


async def test_report_progress_sends_the_player_update(
    session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listening position goes to the player-update call PodMe's own app makes."""
    fake = FakePodMe()
    await fake.server.start_server()
    try:
        monkeypatch.setattr(podme.api, "API_BASE", fake.url())
        api = await _api(session)

        assert await api.report_progress(42, 95, playing=True) is True
        assert await api.report_progress(43, -5, playing=False) is True

        assert fake.requests == [
            ("POST", "/mobile/api/v3/episodes/player-update"),
            ("POST", "/mobile/api/v3/episodes/player-update"),
        ]
        assert fake.bodies == [
            {"episodeId": 42, "currentSpotSec": 95, "playMode": None, "playAction": 0},
            {"episodeId": 43, "currentSpotSec": 0, "playMode": None, "playAction": 1},
        ]
    finally:
        await fake.server.close()
