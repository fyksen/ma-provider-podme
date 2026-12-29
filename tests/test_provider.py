"""
Tests of the provider, loaded by a real server and run against the live PodMe API.

The live test signs in with the account in PODME_EMAIL, PODME_PASSWORD and (optionally)
PODME_REGION, so it only runs where those are set. Each run signs in once: Schibsted
throttles repeated logins, so wait a minute before running it again.
"""

import os
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import TYPE_CHECKING, cast

import aiohttp
import pytest
from music_assistant_models.enums import FlowStepType, MediaType, ProviderTier, StreamType
from music_assistant_models.errors import MediaNotFoundError

from music_assistant.mass import MusicAssistant
from tests import DOMAIN

if TYPE_CHECKING:
    # at runtime the server holds the provider under music_assistant.providers.podme;
    # for the annotations the repository package gives mypy the real class
    from podme import PodMeProvider

EMAIL = os.environ.get("PODME_EMAIL", "")
PASSWORD = os.environ.get("PODME_PASSWORD", "")
REGION = os.environ.get("PODME_REGION", "NO")

no_account = pytest.mark.skipif(
    not EMAIL or not PASSWORD, reason="no PodMe account in the environment"
)


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


@no_account
async def test_live_podme(mass: MusicAssistant) -> None:
    """Sign in through the setup flow, then drive library, browse, search and playback."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.type == FlowStepType.FORM
    step = await mass.config.submit_setup_flow(
        step.flow_id, {"email": EMAIL, "password": PASSWORD, "region": REGION}
    )
    assert step.type == FlowStepType.FINISH, f"setup failed: {step.errors}"
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    # loaded by the server already; the import is only for the narrow type
    from music_assistant.providers.podme import PodMeProvider  # noqa: PLC0415 - after the boot

    assert isinstance(provider, PodMeProvider)
    podme = cast("PodMeProvider", provider)

    # the account's own podcasts, marked as the MA library
    library = [podcast async for podcast in podme.get_library_podcasts()]
    assert library
    assert all(podcast.metadata.images for podcast in library)
    assert all(mapping.in_library for podcast in library for mapping in podcast.provider_mappings)

    # browse by PodMe's own categories
    root = await podme.browse(f"{podme.instance_id}://")
    assert root
    category_items = await podme.browse(f"{podme.instance_id}://{root[0].item_id}")
    assert category_items

    # search finds podcasts by name, and ignores other media types
    result = await podme.search("krim", [MediaType.PODCAST], limit=8)
    assert result.podcasts
    empty = await podme.search("krim", [MediaType.TRACK], limit=5)
    assert not empty.podcasts

    # the first followed podcast resolves with episodes, newest first
    await _exercise(podme, library[0].item_id)

    # a video episode arrives as encrypted HLS and takes the custom audio-stream path;
    # papaya publishes those, so exercise that path when the account follows it
    if any(podcast.item_id == "papaya" for podcast in library):
        await _exercise_video(podme)

    # a missing podcast surfaces as MediaNotFoundError, not a dead provider
    with pytest.raises(MediaNotFoundError):
        await podme.get_podcast("definitely-not-a-real-podcast-xyz")


async def _exercise(podme: PodMeProvider, slug: str) -> None:
    """Resolve a podcast and stream its newest episode."""
    podcast = await podme.get_podcast(slug)
    assert podcast.name
    assert podcast.uri

    episodes = [episode async for episode in podme.get_podcast_episodes(slug)]
    assert episodes
    assert all(episode.podcast is not None for episode in episodes)
    assert all((episode.duration or 0) > 0 for episode in episodes)
    positions = sorted(episode.position for episode in episodes)
    assert positions == list(range(1, len(episodes) + 1))

    newest = episodes[0]
    one = await podme.get_podcast_episode(newest.item_id)
    assert one.item_id == newest.item_id

    details = await podme.get_stream_details(newest.item_id, MediaType.PODCAST_EPISODE)
    assert isinstance(details.path, str)
    assert details.path.startswith("https://")
    assert (details.duration or 0) > 0
    assert details.can_seek
    assert details.allow_seek

    # the resume point of the episode about to play is read live from PodMe
    fully_played, resume_ms, stamp = await podme.get_resume_position(
        newest.item_id, MediaType.PODCAST_EPISODE
    )
    assert isinstance(fully_played, bool)
    assert resume_ms >= 0
    assert stamp is None or isinstance(stamp, datetime)

    if details.stream_type == StreamType.CUSTOM:
        # a video episode: the provider itself yields the decrypted fMP4 audio
        blob = b"".join([chunk async for chunk in _first_chunks(podme.get_audio_stream(details))])
        assert b"ftyp" in blob[:64]
    else:
        async with (
            aiohttp.ClientSession() as session,
            session.get(details.path, headers={"Range": "bytes=0-4095"}) as response,
        ):
            body = await response.read()
            assert response.status in (200, 206)
            assert body[:3] in (b"ID3", b"\xff\xfb", b"\xff\xf3") or b"ftyp" in body[:64]


async def _exercise_video(podme: PodMeProvider) -> None:
    """Stream a papaya episode: encrypted HLS video, decrypted to fMP4 audio, seekable."""
    episodes = [episode async for episode in podme.get_podcast_episodes("papaya")]
    assert episodes
    details = await podme.get_stream_details(episodes[0].item_id, MediaType.PODCAST_EPISODE)
    assert details.stream_type == StreamType.CUSTOM
    assert (details.duration or 0) > 0

    blob = b"".join([chunk async for chunk in _first_chunks(podme.get_audio_stream(details), 11)])
    assert b"ftyp" in blob[:64]

    # seek a minute in: the stream starts from a later segment
    seeked = b"".join(
        [
            chunk
            async for chunk in _first_chunks(podme.get_audio_stream(details, seek_position=60), 11)
        ]
    )
    assert seeked


async def _first_chunks(stream: AsyncGenerator[bytes], count: int = 6) -> AsyncGenerator[bytes]:
    """Yield the first chunks of an audio stream, then close it."""
    yielded = 0
    try:
        async for chunk in stream:
            yield chunk
            yielded += 1
            if yielded >= count:
                break
    finally:
        await stream.aclose()
