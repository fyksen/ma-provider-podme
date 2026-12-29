"""
PodMe podcast provider for Music Assistant.

PodMe is a Nordic podcast service whose premium catalogue needs a paid subscription.
Sign in with your own account and your followed podcasts, the catalogue and playback
all become available in Music Assistant.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar, override

import aiohttp
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.config_entries import (
    ConfigActionResult,
    ConfigEntry,
    ProviderError,
)
from music_assistant_models.enums import (
    ConfigEntryType,
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import (
    ActionUnavailable,
    InvalidDataError,
    LoginFailed,
    MediaNotFoundError,
    UnplayableMediaError,
)
from music_assistant_models.media_items import (
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    Podcast,
    PodcastEpisode,
    ProviderMapping,
    SearchResults,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.aiohttp_client import create_clientsession
from music_assistant.helpers.podcast_parsers import rank_episodes_by_date
from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.models.music_provider import MusicProvider

from .api import (
    PodMeApi,
    PodMeApiError,
    PodMeAuthError,
    PodMeNotFoundError,
    PodMeSubscriptionRequiredError,
    display_name_of_user,
    episode_completed,
    image_urls,
    parse_length,
    parse_playinfo_timestamp,
)
from .hls import iter_hls_audio

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Sequence

    from aiohttp import ClientSession
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

_T = TypeVar("_T")

CONF_EMAIL = "email"
CONF_PASSWORD = "password"  # noqa: S105 - a config key name, not a password
CONF_REGION = "region"
CONF_MAX_EPISODES = "max_episodes"
# stored Schibsted session, so a restart resumes instead of logging in again
CONF_CREDENTIALS = "credentials"
# the account's name, collected at sign-in so instances can be told apart
CONF_DISPLAY_NAME = "display_name"
CONF_SIGNED_IN_AS = "signed_in_as"
CONF_CHECK_LOGIN = "check_login"

# a bare slug: the tasks controller resolves it under the background_task group
CHECK_LOGIN_TASK_ID = "check_podme_login"
CHECK_LOGIN_INTERVAL_HOURS = 6

# the message account calls fail fast with once the sign-in is known to be rejected
SIGNIN_EXPIRED_MESSAGE = "The PodMe sign-in is no longer accepted"

CACHE_CATEGORIES = 3600 * 24
CACHE_PODCAST = 3600 * 6
# an episode listing carries the account's progress with it, so it is re-read
# at Music Assistant's own listing pace rather than held for hours
CACHE_EPISODES = 15 * 60
CACHE_SEARCH = 3600 * 12

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
    ProviderFeature.SEARCH,
    ProviderFeature.LIBRARY_PODCASTS,
    # PodMe's "bookmarks" are its followed-podcast list, which maps onto the MA library
    ProviderFeature.LIBRARY_PODCASTS_EDIT,
}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return PodMeProvider(mass, manifest, config, SUPPORTED_FEATURES)


class PodMeProvider(MusicProvider):
    """Podcast provider for PodMe."""

    api: PodMeApi
    http_session: ClientSession
    throttler: ThrottlerManager

    @property
    def is_streaming_provider(self) -> bool:
        """Return True if the provider is a streaming provider."""
        return True

    @property
    def max_concurrent_streams(self) -> None:
        """Allow unlimited concurrent upstream source streams."""
        return None

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """
        Return Config entries to setup this provider.

        The account details are deliberately absent: config entries are resolved from an
        existing provider instance, so they cannot be collected when the provider is first
        added. They live in setup_flow.py and are read back with get_setup_value. The
        settings surface shows whose account the instance holds instead.
        """
        display_name = str(self.get_setup_value(CONF_DISPLAY_NAME) or "")
        return (
            ConfigEntry(
                key=CONF_SIGNED_IN_AS,
                type=ConfigEntryType.LABEL,
                translation_params=[display_name],
                hidden=not display_name,
            ),
            ConfigEntry(
                key=CONF_CHECK_LOGIN,
                type=ConfigEntryType.ACTION,
                action=CONF_CHECK_LOGIN,
                required=False,
            ),
            ConfigEntry(
                key=CONF_MAX_EPISODES,
                type=ConfigEntryType.INTEGER,
                required=False,
                default_value=0,
            ),
            ConfigEntry(
                key=CONF_CREDENTIALS,
                type=ConfigEntryType.STRING,
                required=False,
                hidden=True,
                default_value=None,
            ),
        )

    async def handle_config_action(
        self, action: str
    ) -> tuple[ConfigEntry, ...] | ConfigActionResult | None:
        """
        Check the PodMe sign-in on demand when the check-login button is pressed.

        :param action: The action id of the pressed button.
        :raises InvalidDataError: When PodMe no longer accepts the sign-in.
        :raises ActionUnavailable: When PodMe cannot be reached to check it.
        """
        if action != CONF_CHECK_LOGIN:
            return await super().handle_config_action(action)
        try:
            await self.api.get_user()
        except PodMeAuthError as err:
            self._mark_signin_expired(err)
            raise InvalidDataError(
                f"{SIGNIN_EXPIRED_MESSAGE}: {err}",
                translation_key="signin_expired",
                translation_owner=self.translation_owner,
            ) from err
        except PodMeApiError as err:
            raise ActionUnavailable(
                f"PodMe could not be reached to check the sign-in: {err}"
            ) from err
        self._clear_signin_expired()
        return ConfigActionResult(
            message="The PodMe sign-in is valid; your podcasts and progress are syncing.",
            translation_key="check_login_valid",
        )

    @override
    async def handle_async_init(self) -> None:
        """Handle async initialization of the provider."""
        self.max_episodes = int(str(self.config.get_value(CONF_MAX_EPISODES) or 0))
        stored = self.config.get_value(CONF_CREDENTIALS)
        # collected by the setup flow, not by the (instance-resolved) config entries
        email = str(self.get_setup_value(CONF_EMAIL) or "")
        password = str(self.get_setup_value(CONF_PASSWORD) or "")
        if not email or not password:
            raise LoginFailed("No PodMe account configured; re-run the provider setup")
        self._signin_expired = False
        # episode id -> the progress a play report sent, served to the listings
        # until they have re-read it from PodMe
        self._reported_progress: dict[int, dict[str, Any]] = {}
        self._reported_progress_at: dict[int, float] = {}
        # podcast id -> when its episode listing was last fetched from PodMe
        self._episodes_fetched_at: dict[int, float] = {}
        # a session of the instance's own: Schibsted's login flow sets cookies, and on
        # the server's shared session the jar would carry one account's cookies into
        # the next account's requests
        self.http_session = create_clientsession(self.mass, cookie_jar=aiohttp.CookieJar())
        # PodMe publishes no limit; Schibsted throttles repeated *logins*, which happen
        # once per session, so the data requests take the ard_audiothek pace of 5/s
        self.throttler = ThrottlerManager(rate_limit=5, period=1)
        self.api = PodMeApi(
            self.http_session,
            email=email,
            password=password,
            region=str(self.get_setup_value(CONF_REGION) or "NO"),
            throttler=self.throttler,
            credentials=str(stored) if stored else None,
            on_credentials=self._store_credentials,
        )
        # slug -> numeric id; the episode endpoints are keyed by id, the rest by slug
        self._podcast_ids: dict[str, int] = {}
        try:
            user = await self.api.get_user()
        except PodMeAuthError as err:
            await self.http_session.close()
            raise LoginFailed(f"Could not sign in to PodMe: {err}") from err
        except Exception:
            # the load failed before the provider was registered, so nothing will
            # close the session on its behalf
            await self.http_session.close()
            raise
        # the account's name tells the household's instances apart, and proves whose
        # session this is: trust it over whatever an earlier run stored. PodMe's
        # account API carries no name of its own, so the e-mail's local part stands in
        name = display_name_of_user(user) or email.partition("@")[0]
        if str(self.get_setup_value(CONF_DISPLAY_NAME) or "") != (name or ""):
            self._update_setup_data(CONF_DISPLAY_NAME, name)
        # a sign-in error an earlier run recorded must not keep flagging a
        # session that just proved valid
        stale = self.config.last_error
        if stale is not None and stale.error_code == LoginFailed.error_code:
            self.mass.config.update_provider_last_error(self.instance_id, None)
        self.mass.tasks.register_scheduled_task(
            task_id=f"{CHECK_LOGIN_TASK_ID}_{self.instance_id}",
            name="Check PodMe login",
            handler=self._check_podme_login,
            schedule=TaskSchedule.hourly(every=CHECK_LOGIN_INTERVAL_HOURS),
            translation_key=CHECK_LOGIN_TASK_ID,
            translation_owner=self.translation_owner,
        )

    @override
    async def unload(self, is_removed: bool = False) -> None:
        """Stop the scheduled login check and close the instance's private HTTP session."""
        self.mass.tasks.unregister_scheduled_task(
            f"{CHECK_LOGIN_TASK_ID}_{self.instance_id}",
            clear_persisted_state=is_removed,
        )
        await self.http_session.close()

    @property
    def instance_name_postfix(self) -> str | None:
        """Return the account's name, to tell the instances apart."""
        return str(self.get_setup_value(CONF_DISPLAY_NAME) or "") or None

    async def loaded_in_mass(self) -> None:
        """Call after the provider has been loaded."""
        try:
            if not await self.api.has_access():
                self.logger.warning(
                    "This PodMe account has no active subscription. Free podcasts will play, "
                    "but premium episodes will be skipped until a subscription is active."
                )
        except PodMeApiError as err:
            self.logger.debug("Could not check subscription status: %s", err)

    async def _store_credentials(self, credentials: str) -> None:
        """Persist the Schibsted session so restarts do not re-run the OAuth flow."""
        self.mass.config.set_raw_provider_config_value(
            self.instance_id, CONF_CREDENTIALS, credentials, encrypted=True
        )

    # --- account guard ------------------------------------------------------

    async def _account(self, call: Awaitable[_T]) -> _T:
        """
        Await a PodMe account call, flagging the provider when the sign-in is rejected.

        :param call: The account API call to await; it is closed unstarted when the
            sign-in is already known to be rejected.
        :raises LoginFailed: When the sign-in is known or found to be rejected.
        """
        if self._signin_expired:
            # PodMe already rejected the sign-in: fail fast instead of calling again
            close = getattr(call, "close", None)
            if close is not None:
                close()
            raise LoginFailed(SIGNIN_EXPIRED_MESSAGE)
        try:
            return await call
        except PodMeAuthError as err:
            self._mark_signin_expired(err)
            raise LoginFailed(SIGNIN_EXPIRED_MESSAGE) from err

    def _mark_signin_expired(self, err: PodMeAuthError) -> None:
        """
        Record that PodMe rejected the sign-in, so the UI asks for the account again.

        The provider stays loaded - the catalogue and playback of anything already
        resolved keep working - while the account sync waits for a fresh setup.

        :param err: The rejection PodMe or Schibsted reported.
        """
        if self._signin_expired:
            # already flagged; rewriting the same error every call would only be noise
            return
        self._signin_expired = True
        self.logger.error("%s: %s", SIGNIN_EXPIRED_MESSAGE, err)
        self.mass.config.update_provider_last_error(
            self.instance_id,
            ProviderError(
                error_code=LoginFailed.error_code,
                message=f"{SIGNIN_EXPIRED_MESSAGE}. Re-run the provider setup with the "
                "account's details to restore it.",
                translation_key="signin_expired",
                translation_owner=self.translation_owner,
            ),
        )

    def _clear_signin_expired(self) -> None:
        """Drop the expired-sign-in flag and the provider error that came with it."""
        if not self._signin_expired:
            return
        self._signin_expired = False
        self.mass.config.update_provider_last_error(self.instance_id, None)

    # --- sign-in health ------------------------------------------------------

    async def _check_podme_login(self) -> None:
        """Check the PodMe sign-in on a schedule, flagging the provider when it is rejected."""
        try:
            await self.api.get_user()
        except PodMeAuthError as err:
            self._mark_signin_expired(err)
        except PodMeApiError as err:
            # PodMe being unreachable says nothing about the credentials
            self.logger.warning("Could not check the PodMe sign-in: %s", err)
        else:
            self._clear_signin_expired()

    # --- search -------------------------------------------------------------

    @use_cache(CACHE_SEARCH)
    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 10
    ) -> SearchResults:
        """Perform search on musicprovider."""
        if MediaType.PODCAST not in media_types:
            return SearchResults()
        hits = await self._account(self.api.search_podcasts(search_query, limit=max(limit, 1)))
        return SearchResults(podcasts=[self._parse_podcast(hit) for hit in hits])

    # --- library ------------------------------------------------------------

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        """Retrieve the podcasts the account follows on PodMe."""
        followed = await self._account(self.api.get_followed_podcasts())
        for item in followed:
            yield self._parse_podcast(item, in_library=True)

    async def library_add(self, item: MediaItemType) -> bool:
        """Follow a podcast on PodMe."""
        if item.media_type != MediaType.PODCAST:
            return False
        podcast_id = await self._resolve_id(item.item_id)
        return await self._account(self.api.follow_podcast(podcast_id, follow=True))

    async def library_remove(self, prov_item_id: str, media_type: MediaType) -> bool:
        """Unfollow a podcast on PodMe."""
        if media_type != MediaType.PODCAST:
            return False
        podcast_id = await self._resolve_id(prov_item_id)
        return await self._account(self.api.follow_podcast(podcast_id, follow=False))

    # --- podcasts and episodes ----------------------------------------------

    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        """Get full podcast details by id."""
        return self._parse_podcast(await self._get_podcast_raw(prov_podcast_id))

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        """Get all PodcastEpisodes for given podcast id."""
        for episode in await self._get_episodes(prov_podcast_id):
            yield episode

    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        """Get (full) podcast episode details by id."""
        slug, episode_id = self._split_episode_id(prov_episode_id)
        for episode in await self._get_episodes(slug):
            if episode.item_id == prov_episode_id:
                return episode
        raise MediaNotFoundError(f"Episode not found: {episode_id}")

    async def _get_episodes(self, slug: str) -> list[PodcastEpisode]:
        """Return every episode of a podcast as MA items."""
        raw_podcast = await self._get_podcast_raw(slug)
        podcast = self._parse_podcast(raw_podcast)
        mapping = ItemMapping.from_item(podcast)
        raw_episodes = await self._get_episodes_raw(int(raw_podcast["id"]))
        # PodMe lists newest first; MA numbers episodes oldest to newest
        positions = rank_episodes_by_date([ep.get("dateAdded") for ep in raw_episodes])
        episodes = [
            self._parse_episode(slug, raw, position, mapping)
            for position, raw in zip(positions, raw_episodes, strict=True)
        ]
        # the account's listening progress marks the episodes as PodMe's own apps
        # show them; a play report's values serve until the listing that re-read
        # them from PodMe has folded the report into its own answer
        self._prune_reported_progress(int(raw_podcast["id"]), raw_episodes)
        for episode, raw in zip(episodes, raw_episodes, strict=True):
            if (entry := self._reported_progress.get(int(raw["id"]))) is not None:
                self._apply_progress_fields(episode, entry)
        return episodes

    async def _resolve_id(self, slug: str) -> int:
        """Return the numeric podcast id for a slug."""
        if slug not in self._podcast_ids:
            await self._get_podcast_raw(slug)
        return self._podcast_ids[slug]

    # --- streaming ----------------------------------------------------------

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Get streamdetails for a podcast episode."""
        _, episode_id = self._split_episode_id(item_id)
        try:
            episode = await self._account(self.api.get_episode(int(episode_id)))
            stream_url = await self.api.get_stream_url(episode)
        except PodMeNotFoundError as err:
            raise MediaNotFoundError(f"Episode not found: {episode_id}") from err
        except PodMeSubscriptionRequiredError as err:
            raise UnplayableMediaError(str(err)) from err
        except PodMeApiError as err:
            raise UnplayableMediaError(f"PodMe could not serve this episode: {err}") from err
        # PodMe signs its CDN urls, so the extension is followed by a query string that
        # would otherwise hide it from try_parse
        bare_url = stream_url.split("?", 1)[0]
        is_hls = bare_url.endswith(".m3u8")
        if is_hls:
            # a video episode: every url field points at an AES-128 encrypted HLS
            # master playlist whose variants are video. Music Assistant's generic
            # HLS handling picks the highest-bandwidth (video) variant and hands
            # the child playlist to a separate ffmpeg process, which the PodMe CDN
            # rejects - so the provider streams the decrypted audio itself instead,
            # through get_audio_stream.
            stream_type = StreamType.CUSTOM
            content_type = ContentType.M4A
        else:
            stream_type = StreamType.HTTP
            content_type = ContentType.try_parse(bare_url)
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=AudioFormat(content_type=content_type),
            media_type=MediaType.PODCAST_EPISODE,
            stream_type=stream_type,
            path=stream_url,
            # video episodes report their audio length as audioLength
            duration=parse_length(episode.get("length") or episode.get("audioLength")),
            can_seek=True,
            allow_seek=True,
        )

    async def get_audio_stream(
        self, streamdetails: StreamDetails, seek_position: int = 0
    ) -> AsyncGenerator[bytes]:
        """
        Return the (decrypted) audio stream for a PodMe video episode.

        Called by Music Assistant for episodes whose stream details carry
        StreamType.CUSTOM: PodMe serves those as AES-128 encrypted HLS video
        streams, and the audio track is extracted and yielded here as
        fragmented MP4 bytes, starting at seek_position.

        :param streamdetails: The stream details of the episode to stream.
        :param seek_position: The position to start streaming from, in seconds.
        """
        try:
            _, episode_id = self._split_episode_id(streamdetails.item_id)
            episode = await self.api.get_episode(int(episode_id))
            # a fresh url: the signed CDN urls expire, and an episode that was
            # audio when queued may have been re-published as video since
            stream_url = await self.api.get_stream_url(episode)
        except PodMeApiError as err:
            raise UnplayableMediaError(f"PodMe could not serve this episode: {err}") from err
        if not stream_url.split("?", 1)[0].endswith(".m3u8"):
            # not a video episode after all: proxy the plain audio url
            async with self.api.session.get(stream_url) as response:
                response.raise_for_status()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    yield chunk
            return
        self.logger.debug("streaming HLS audio for episode %s from %ss", episode_id, seek_position)
        async for chunk in iter_hls_audio(
            self.api.session, stream_url, seek_position=seek_position
        ):
            yield chunk

    async def get_resume_position(
        self, item_id: str, media_type: MediaType
    ) -> tuple[bool, int, datetime | None]:
        """
        Return the PodMe resume point for a podcast episode.

        :param item_id: The provider item id of the episode.
        :param media_type: The media type, which must be a podcast episode.
        """
        if media_type != MediaType.PODCAST_EPISODE:
            return (False, 0, None)

        _, episode_id = self._split_episode_id(item_id)
        try:
            episode = await self._account(self.api.get_episode(int(episode_id)))
        except LoginFailed:
            # the provider is flagged for a fresh sign-in; there is no progress to read
            return (False, 0, None)
        except PodMeNotFoundError:
            return (False, 0, None)
        except PodMeApiError as err:
            self.logger.warning("Could not read PodMe progress for %s: %s", item_id, err)
            return (False, 0, None)

        try:
            position = int(episode.get("currentSpotSec") or 0) * 1000
        except TypeError, ValueError:
            position = 0
        return (
            episode_completed(episode),
            position,
            parse_playinfo_timestamp(episode.get("playInfoUpdatedAt")),
        )

    @override
    async def on_played(
        self,
        media_type: MediaType,
        prov_item_id: str,
        fully_played: bool,
        position: int,
        media_item: MediaItemType,
        is_playing: bool = False,
    ) -> None:
        """
        Report playback progress back to PodMe so it follows the account.

        :param media_type: The media type of the played item.
        :param prov_item_id: The provider item id of the episode.
        :param fully_played: Whether the episode was played to the end.
        :param position: The last known position, in seconds.
        :param media_item: The full media item details.
        :param is_playing: Whether the episode is still playing.
        """
        if media_type != MediaType.PODCAST_EPISODE or not isinstance(media_item, PodcastEpisode):
            return
        # Music Assistant reports an explicit "mark as unplayed" action this way;
        # PodMe has no equivalent to reset to, so leave the history alone.
        if position == 0 and not fully_played and not is_playing:
            return

        _, episode_id = self._split_episode_id(prov_item_id)
        if fully_played and (duration := int(media_item.duration or 0)) > 0:
            position = max(position, duration)

        try:
            if fully_played:
                accepted = await self._account(self.api.mark_played(int(episode_id), played=True))
            else:
                accepted = await self._account(
                    self.api.report_progress(int(episode_id), position, playing=is_playing)
                )
        except LoginFailed:
            # _account already flagged the provider; reporting playback is best-effort
            return
        except (PodMeApiError, ValueError) as err:
            self.logger.debug("Could not report playback to PodMe: %s", err)
            return
        if not accepted:
            self.logger.warning("PodMe did not accept the playback report for %s", prov_item_id)
            return
        # the report serves the episode listings at once, until they have re-read
        # it from PodMe
        self._reported_progress[int(episode_id)] = {
            "hasCompleted": fully_played,
            "currentSpotSec": 0 if fully_played else position,
            "playInfoUpdatedAt": datetime.now(UTC).isoformat(),
        }
        self._reported_progress_at[int(episode_id)] = time.monotonic()

    # --- browse -------------------------------------------------------------

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """Browse this provider's items."""
        subpath = path.split("://", 1)[1] if "://" in path else ""
        parts = [part for part in subpath.split("/") if part]
        categories = await self._get_categories()
        if not parts:
            return [
                BrowseFolder(
                    item_id=str(category.get("key")),
                    provider=self.instance_id,
                    path=f"{self.instance_id}://{category.get('key')}",
                    name=str(category.get("name") or category.get("key")),
                )
                for category in categories
                if category.get("key")
            ]
        key = parts[0]
        if not any(str(category.get("key")) == key for category in categories):
            raise MediaNotFoundError(f"Unknown browse path: {path}")
        podcasts = await self.api.get_category_podcasts(key, limit=200)
        return [self._parse_podcast(item) for item in podcasts]

    # --- cached api calls ---------------------------------------------------

    @use_cache(CACHE_CATEGORIES)
    async def _get_categories(self) -> list[dict[str, Any]]:
        return await self._account(self.api.get_categories())

    @use_cache(CACHE_PODCAST)
    async def _get_podcast_raw_cached(self, slug: str) -> dict[str, Any]:
        try:
            return await self.api.get_podcast(slug)
        except PodMeNotFoundError as err:
            raise MediaNotFoundError(f"Podcast not found: {slug}") from err

    async def _get_podcast_raw(self, slug: str) -> dict[str, Any]:
        """Return a podcast payload, remembering its numeric id."""
        data = await self._get_podcast_raw_cached(slug)
        if (podcast_id := data.get("id")) is not None:
            self._podcast_ids[slug] = int(podcast_id)
        return data

    @use_cache(CACHE_EPISODES)
    async def _get_episodes_raw(self, podcast_id: int) -> list[dict[str, Any]]:
        """Return the podcast's episodes, capped at max_episodes when it is set."""
        limit = self.max_episodes if self.max_episodes > 0 else None
        episodes = await self._account(self.api.get_episodes(podcast_id, limit=limit))
        # the body only runs on a cache miss, so this stamps a genuinely fresh
        # answer - the account's progress included
        self._episodes_fetched_at[podcast_id] = time.monotonic()
        return episodes

    def _prune_reported_progress(self, podcast_id: int, raw_episodes: list[dict[str, Any]]) -> None:
        """
        Drop play-report overrides that a fresh listing has overtaken.

        :param podcast_id: The numeric id of the podcast the listing belongs to.
        :param raw_episodes: The episode payloads the listing was built from.
        """
        fetched = self._episodes_fetched_at.get(podcast_id, 0.0)
        for raw in raw_episodes:
            episode_id = int(raw["id"])
            if self._reported_progress_at.get(episode_id, 0.0) < fetched:
                self._reported_progress.pop(episode_id, None)
                self._reported_progress_at.pop(episode_id, None)

    @staticmethod
    def _apply_progress_fields(episode: PodcastEpisode, item: dict[str, Any]) -> None:
        """
        Mark an episode with the account's progress fields of a PodMe payload.

        :param episode: The episode to mark.
        :param item: A PodMe episode payload, or a play report's stand-in for one.
        """
        episode.fully_played = episode_completed(item)
        if (spot := item.get("currentSpotSec")) is not None:
            try:
                episode.resume_position_ms = int(spot) * 1000
            except TypeError, ValueError:
                episode.resume_position_ms = None
        episode.resume_position_timestamp = parse_playinfo_timestamp(item.get("playInfoUpdatedAt"))

    # --- parsers ------------------------------------------------------------

    @staticmethod
    def _split_episode_id(item_id: str) -> tuple[str, str]:
        """Return the (podcast slug, PodMe episode id) an episode item id addresses."""
        slug, _, episode_id = item_id.rpartition(" ")
        if not slug or not episode_id:
            raise MediaNotFoundError(f"Not an episode id: {item_id!r}")
        return slug, episode_id

    def _provider_mapping(self, item_id: str, *, in_library: bool | None = None) -> ProviderMapping:
        return ProviderMapping(
            item_id=item_id,
            provider_domain=self.domain,
            provider_instance=self.instance_id,
            in_library=in_library,
        )

    def _images(self, item: dict[str, Any]) -> UniqueList[MediaItemImage]:
        return UniqueList(
            [
                MediaItemImage(
                    type=ImageType.THUMB,
                    path=url,
                    provider=self.instance_id,
                    remotely_accessible=True,
                )
                for url in image_urls(item)
            ]
        )

    def _parse_podcast(self, item: dict[str, Any], *, in_library: bool | None = None) -> Podcast:
        """Parse a PodMe podcast, from any of the endpoints that return one."""
        # search results name the fields differently from the catalogue
        slug = str(item.get("slug") or "")
        title = item.get("title") or item.get("podcastTitle") or slug
        followed = in_library if in_library is not None else item.get("isFollowed")
        podcast = Podcast(
            item_id=slug,
            provider=self.instance_id,
            name=str(title),
            publisher=item.get("authorFullName") or "PodMe",
            provider_mappings={self._provider_mapping(slug, in_library=followed)},
        )
        if description := (item.get("description") or None):
            podcast.metadata.description = str(description)
        podcast.metadata.images = self._images(item)
        if categories := item.get("categories"):
            names = {
                str(c.get("name")) for c in categories if isinstance(c, dict) and c.get("name")
            }
            if names:
                podcast.metadata.genres = names
        # premium titles are the reason this provider needs an account; say so in the UI
        if item.get("isPremium"):
            podcast.metadata.explicit = None
            podcast.version = "Premium"
        return podcast

    def _parse_episode(
        self,
        slug: str,
        item: dict[str, Any],
        position: int,
        podcast: Podcast | ItemMapping,
    ) -> PodcastEpisode:
        """Parse a PodMe episode."""
        item_id = f"{slug} {item['id']}"
        episode = PodcastEpisode(
            item_id=item_id,
            provider=self.instance_id,
            name=str(item.get("title") or item["id"]),
            position=position,
            podcast=podcast,
            duration=parse_length(item.get("length")),
            provider_mappings={self._provider_mapping(item_id)},
        )
        if description := (item.get("description") or None):
            episode.metadata.description = str(description)
        episode.metadata.images = self._images(item)
        # PodMe tracks progress per account; surface it so MA can resume in step
        self._apply_progress_fields(episode, item)
        # an episode the account cannot play is listed but not streamable
        if item.get("episodeCanBePlayed") is False:
            episode.is_playable = False
        return episode
