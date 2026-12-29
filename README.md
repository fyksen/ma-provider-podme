# PodMe provider for Music Assistant

Listen to [PodMe](https://podme.com) podcasts inside
[Music Assistant](https://music-assistant.io).

PodMe is a Nordic podcast service. You sign in with your own account; the premium
catalogue needs an active PodMe subscription, and free titles play without one.

This is a **community provider**: a Music Assistant server installs it from the
[community catalog](https://github.com/music-assistant/community-catalog), from this
repository's releases. It follows the
[community catalog rules](https://github.com/music-assistant/.github/blob/main/COMMUNITY_CATALOG_RULES.md).

## Features

- **Your library** — the podcasts you follow on PodMe sync into Music Assistant, and
  following or unfollowing from Music Assistant writes back to your PodMe account.
- **Browse** the full catalogue by PodMe's categories (21 of them in the Norwegian
  region: Premium, True crime, Dokumentar, Samtaler, Samfunn, Teknologi, …).
- **Search** podcasts by name.
- **Playback** of premium and free episodes, as plain MP3.
- **Progress carries across, both ways** — episode listings are marked with the
  account's played state and positions, playback resumes where the account left
  off (read live, so progress made in PodMe's own apps counts), and listening
  through Music Assistant is reported back: positions while listening, the
  finished flag at the end.
- **Regions** — Norway, Sweden, Denmark and Finland (see the caveat below).

## Install

In Music Assistant, enable the community catalog under **Settings → System → Community
catalog**, then go to **Settings → Music sources → Add provider → PodMe** and sign in.

| Setting | Meaning |
| --- | --- |
| E-mail / Password | Your PodMe account |
| Region | Which PodMe catalogue to show (default Norway) |
| Maximum episodes per podcast | 0 for all; keeps the most recent otherwise |
| Check PodMe login | Verifies the stored sign-in at once, without waiting for the next scheduled check |

The server downloads the provider from this repository's latest release, installs it
and keeps it updated on its own; there is nothing to mount, copy or build. Updating is
a release here: the registry offers each new version to the channels it passes on.

If sign-in fails once, wait a minute before retrying: Schibsted throttles repeated
attempts, and that looks the same as a wrong password. The session is cached after the
first success, so this is a one-time risk.

## Multiple accounts

One provider instance holds one PodMe account, and the provider can be added once per
account — the same pattern Music Assistant's Spotify provider uses. Each instance is
named after its account: PodMe's account API exposes no display name, so the e-mail's
local part stands in, and two accounts show up as *PodMe [fredrik]* and
*PodMe [tea]*. Each keeps its own followed podcasts, resume positions and played
state. A podcast that only one account follows is synced only there; a podcast both
accounts follow appears once in the Music Assistant library, served by both.

### Per-user listings and plays

A podcast that both accounts follow is served by one account's instance, so its
listing shows that account's marks. Without further setup, every user who may see
that instance gets the same listing. To keep the whole experience per person, make
each instance visible only to its own user — **Settings → Music sources → the
instance → set its owner and its sharing to private** — or restrict each user's
music sources to their own PodMe instance in their user settings. Each user's
listings, plays and resume positions then follow their own account.

When PodMe or Schibsted no longer accepts an account's sign-in — a changed password,
or the session being revoked — the instance shows up as needing attention in
Music Assistant's settings, the account sync stops, and re-running the provider
setup with the account's details restores it. A scheduled check notices a revoked
sign-in within six hours, and the **Check PodMe login** button in the instance's
settings verifies a fresh one at once. The catalogue keeps browsing in the
meantime.

## Notes and limitations

- **A subscription is needed for premium titles.** PodMe enforces its paywall in the
  client: the backend hands out signed CDN URLs regardless of entitlement, and the
  per-episode `episodeCanBePlayed` flag is what says whether your account may use
  them. This provider honours that flag and refuses to stream episodes your account
  isn't entitled to, rather than fetching the audio anyway. Without a subscription
  you'll still see the catalogue, and free episodes play normally.
- **Sign-in is cached.** Schibsted throttles repeated logins, so the session is
  stored (encrypted) in the provider config and reused across restarts. The provider
  authenticates once, then refreshes. Each instance of the provider holds one
  account, with a private HTTP session so accounts cannot mix each other's cookies.
- **Progress freshness.** Episode listings re-read the account's progress at most
  every 15 minutes; the resume point used when playback starts is always read live,
  and a play through Music Assistant is reflected in the listings at once. PodMe's
  `playInfoUpdatedAt` is the .NET default date on every episode never touched, so
  it is treated as no timestamp at all.
- **`isPremiumUser` is not the subscription signal.** It stays `false` even with an
  active subscription; `hasAccess` on `v2/subscriptions` is the account-level truth,
  and `episodeCanBePlayed` the per-episode one. Both are used here.
- **Video episodes are streamed as audio.** PodMe publishes some episodes (e.g.
  Papaya) as video: every stream URL the API returns is then an HLS master
  playlist with video variants plus one audio-only rendition, and the media
  segments are AES-128 encrypted. Music Assistant's generic HLS handling can't
  play those (it selects the video variant, and the CDN only serves the child
  playlists to the session that fetched the master), so the provider resolves
  the audio-only variant itself, decrypts the segments and yields the audio to
  the server as a custom stream. Playback starts after the first segments have
  arrived, the rest downloads ahead while playing, and seeking is honoured to
  within one segment (~3.2 s).
- **Denmark and Finland are untested.** The OAuth client ids PodMe's app uses for
  both are Norway's — upstream `podme-api` marks them `TODO: Check` — so sign-in may
  fail there. Norway and Sweden have real client ids.
- **Podcasts only.** PodMe has no other media types.

## Relationship to `podme_api`

This provider borrows its Schibsted **authentication** from
[`podme_api`](https://github.com/bendikrb/podme_api) (MIT, by Bendik R. Brenne): the
OAuth/PKCE flow — CSRF, authorize, finalize, token exchange, refresh — is the hard
part and works well. That code is vendored into `podme/schibsted_auth.py`, with its
licence, rather than installed as a package: the published `podme-api==1.4.3` pins
`aiofiles<25` (the Music Assistant server ships `aiofiles==25.1.0`) and drags in
`rich`, `python-ffmpeg`, `pathlib` and friends, which the community catalog's
dependency check refuses for a provider that needs none of them.

The data layer is deliberately this repo's own (`podme/api.py`), because the
published `podme-api==1.4.3` does not work against today's API:

| Problem | Detail |
| --- | --- |
| Stale User-Agent | Sends `Podme android app/6.29.3`; PodMe answers `403 Forbidden`. Git `main` and the GitHub-only `v1.4.4`/`v1.4.5` releases bump it to `6.38.5`, which works, but those are not published to PyPI. |
| `get_username` | `subscription_platform: int` receives `null` |
| `get_user_subscription` | `adyen_subscriptions: list` receives `null` |
| `get_user_podcasts` | `author_id: Optional[int]` receives `""` |
| `get_home_screen` | section schema changed |

Those four are strict-dataclass failures: `mashumaro` raises rather than degrading
when a field's type no longer matches. `get_user_podcasts` is the user's own followed
list, so this is not a corner case. Git `main` fixes none of them.

Hence: borrow the auth, parse the JSON defensively. A field PodMe changes then costs
a missing value instead of a dead provider. These bugs are worth reporting upstream.

## How it works

All endpoints live under `https://api.podme.com`, split between an authenticated
`mobile/api` prefix and an unauthenticated `web/api` one:

| Purpose | Endpoint |
| --- | --- |
| Account | `mobile/api/v2/user` |
| Subscription | `mobile/api/v2/subscriptions` (`hasAccess`) |
| Followed podcasts | `mobile/api/v2/podcasts/mypodcasts` |
| Follow / unfollow | `mobile/api/v2/podcasts/bookmarks/{id}` (POST / DELETE) |
| Categories | `mobile/api/v2/podcasts/categories` |
| Category listing | `web/api/v2/podcast/popular?category=` |
| Search | `mobile/api/v2/podcasts/search?searchText=` |
| Podcast | `web/api/v2/podcast/slug/{slug}` |
| Episodes | `mobile/api/v2/episodes/podcast/{id}` |
| Episode | `mobile/api/v2/episodes/{id}` |
| Mark played | `mobile/api/v2/episodes/{id}/completed` (PATCH), `/uncompleted` to undo |
| Report position | `mobile/api/v3/episodes/player-update` (POST) |

Episodes carry a signed Akamai MP3 URL plus HLS and Smooth Streaming variants; the
MP3 is preferred. Item ids are the podcast `slug`, and `"{slug} {episodeId}"` for an
episode — PodMe slugs contain no spaces, so that round-trips. Every request goes
through the server's throttler, and lookups that repeat are served from the server's
cache, as the [rules for providers that
stream](https://contributors.music-assistant.io/providers/streaming-rules/) ask.

## Development

You need [Docker](https://www.docker.com/products/docker-desktop/) and
[VS Code](https://code.visualstudio.com/) with the Dev Containers extension: choose
**Reopen in Container** and the first build downloads the Music Assistant server.

- Run the task **Run Music Assistant** (Terminal → Run Task), or `scripts/run.sh`, or
  press F5: a dev-mode server starts at <http://localhost:8095> with this repository
  as its local provider folder. Add the provider under Settings → Music sources and
  sign in.
- `uv run pytest` checks the manifest, the texts and the icon, and boots a real
  server that loads the provider as a community provider. With a PodMe account in
  the environment — a gitignored `.env` file with `PODME_EMAIL`, `PODME_PASSWORD`
  and optionally `PODME_REGION` works — it also signs in and drives the live API:
  library, browse, search, episodes and real playback bytes, both the plain MP3 and
  the encrypted-HLS video path. Schibsted rejects sign-ins from CI runners by region
  and throttles repeated logins, so this live part is a local run; in CI the live
  test skips itself. Wait a minute between local runs.
- `uv run ruff check .`, `uv run ruff format .`, `uv run mypy` and
  `uv run codespell` must pass; `uv run pre-commit install` runs them on every commit.

The server version this provider is developed against is the `music-assistant` line in
`pyproject.toml`. CI moves it to each new server release with `scripts/server_pin.py`,
and the **Catalog checks** job in CI runs the same manifest, requirement and load
checks the community catalog runs on every release.

## Releasing

Publish a GitHub release (not a pre-release) whose tag is the version, such as
`v0.1.0`. The registry of the community catalog looks for new releases once a night,
offers each version to the channels it passes on, and opens an issue here when a
release fails — nothing else is needed.

## License

Apache-2.0, matching Music Assistant. See [LICENSE](LICENSE).
The vendored Schibsted authentication is MIT, by Bendik R. Brenne.

Not affiliated with or endorsed by PodMe. Your PodMe subscription and
[their terms](https://podme.com) still apply.
