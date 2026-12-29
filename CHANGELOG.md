# Changelog

All notable changes to the PodMe provider for Music Assistant. Each version
is published as a GitHub release of this repository.

## 0.2.0 — 29 December 2026

### Multiple PodMe accounts

One provider instance holds one PodMe account, and the provider can be added
once per account — the same pattern Music Assistant's Spotify provider uses.
Each instance is named after its account — PodMe's account API exposes no
display name, so the e-mail's local part stands in — and each keeps its own
followed podcasts, resume positions and played state.

- Every account gets a private HTTP session of its own, so one account's
  Schibsted cookies can never ride along into another account's requests.
- The instance's settings show whose account it holds, and the account details
  are managed by the (re)configure flow.
- When PodMe or Schibsted no longer accepts an account's sign-in, the instance
  shows up as needing attention and the account sync stops; the catalogue keeps
  browsing, and re-running the setup restores it. A scheduled check notices a
  revoked sign-in within six hours, and a **Check PodMe login** button in the
  instance's settings verifies a fresh one at once. Before, a rejected sign-in
  surfaced as a raw error on whichever call happened to hit it.
- A network problem is no longer mistaken for a rejected sign-in: Schibsted's
  login flow now tells the two apart.
- The README documents the per-user setup: make each instance visible only to
  its own Music Assistant user, and listings, plays and resume positions follow
  that person's account.

### Fixed: played state and progress, read and written correctly

- Episode listings marked episodes as played from PodMe's `hasPlayed` field,
  which the service leaves false even on finished episodes; the finished flag
  is `hasCompleted`, and listings now use it. Finished episodes show as played
  instead of looking half-listened on a leftover position.
- The resume point for playback is now read live from PodMe for the episode
  being played. Before, the position baked into a cached listing was ignored
  at playback start, and an episode begun in PodMe's own apps restarted from
  zero in Music Assistant.
- Reporting a finished episode back to PodMe called an endpoint the service
  answers with 404 (`…/played`); the real one is `…/completed`. Unfinished
  positions are now reported too, through the same player-update call PodMe's
  own app makes. Both directions failed silently before.
- Episode listings re-read the account's progress at most every 15 minutes
  (was 2 hours), and a play through Music Assistant is reflected in them at
  once.

