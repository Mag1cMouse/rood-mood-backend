# Backend review against ТЗ

**Review date:** 2026-12-16

**Scope:** Flask API, SQLAlchemy models, REST and Socket.IO authorization, provider adapters, and the compact token/API/player page.

## ТЗ coverage

| Area | Status | Notes |
| --- | --- | --- |
| Account and session | Implemented | Registration/login with email or phone and password, JWT, logout/revocation. SMS verification and email verification are not implemented. |
| Profile and settings | Implemented | Nickname, avatar upload, bio, profile visibility, preferences, statistics, and tutorial completion. Search now respects visibility. |
| Rooms | Implemented | Browse/search, create, private rooms, invites, join/leave, participants, favorites, host transfer, and close. Closing a room records listening history, expires pending invites, and removes connected clients. |
| Shared room features | Implemented as synchronized state | Queue, reorder, play/pause state, track position, shuffle/repeat, next/previous, chat, reactions, and ratings are available by REST/Socket.IO. |
| Social | Implemented | Friends and requests, follows, conversations, and direct messages. |
| Music library | Implemented | Local playlists, external playlist metadata import, catalogue search, preferences, track ratings, favorite artists, and listening history. |
| Third-party music | Implemented for three APIs | Server-side validation, encrypted token storage, playlist listing, and metadata import for Spotify, Apple Music, and SoundCloud. Users must obtain and paste provider tokens; OAuth consent screens are not implemented. Unsupported providers are rejected. |
| Actual audio playback | Partial | RoomMood synchronizes track metadata and playback state; it does not stream audio or control each listener's external player. Provider SDKs, user OAuth flows, provider account settings, and licensing requirements are needed for that. |
| Frontend requested in chat | Implemented | Compact page contains provider-token connection, API instructions, provider playlist import, and the room player; no RoomMood login form. |

## Issues fixed in this review

- Production startup now requires three independent secrets, each at least 32 characters, and rejects example values. Production requires explicit CORS origins and rejects `*` even when combined with a trusted origin.
- Login attempts are limited to five per identifier or IP during a 15-minute window using PostgreSQL-backed records.
- Socket.IO checks the JWT expiry and revocation for every event. Logout disconnects sockets for the revoked token and removes them from their private user room.
- Provider tokens are checked by the selected provider before encrypted storage. Playlist listings and imports are fetched by the server; the client can no longer claim arbitrary playlists/tracks as provider data.
- Profile search enforces visibility settings; provider links are restricted to HTTP(S); avatar uploads have pixel limits.
- Room closure ends active memberships, records current listening history, expires pending invites, and removes connected sockets. Closed rooms reject further chat, reactions, invites, queue edits, and playback changes. Queue add, reorder, removal, and consumption events notify connected listeners.
- Playback and settings inputs reject incorrect types and out-of-range values with 400 responses instead of internal errors.

## Provider setup and limits

- Spotify requires a user OAuth access token with `playlist-read-private`. The server validates the profile and playlist access, fetches the user's playlists/items, and can refresh tokens when client settings and refresh credentials are present. [Spotify playlist API](https://developer.spotify.com/personal/documentation/web-api/reference/get-a-list-of-current-users-playlists)
- Apple Music requires a Music User Token for the user's library and `APPLE_MUSIC_DEVELOPER_TOKEN` on the server. [Apple Music library playlists](https://developer.apple.com/documentation/applemusicapi/get-all-library-playlists)
- SoundCloud requires a user OAuth token and a registered API application; optional server client credentials enable token refresh. [SoundCloud API guide](https://developers.soundcloud.com/docs/api/guide)
- Yandex Music, VK Music, and Deezer are not enabled. The project does not use reverse-engineered private endpoints or silently accept tokens it cannot validate.

## Verification

`python -m compileall -q app tests` completed successfully. `python -m unittest discover -s tests -v` passed all 15 tests using SQLite and mocked provider responses. The tests cover provider token validation/encryption and imports, unsupported/invalid credentials, login throttling, profile visibility, malformed playback data, room closure/invites, production secret validation, Socket.IO logout/expiry, track like/dislike versus listening history, track ratings, synchronized queue updates, and the served token/player page.

The provider calls were not made with real user tokens, and PostgreSQL was not available in the local test environment. Configure provider developer credentials and validate with an authorized account before deployment. The API code, supported scopes, database-backed limiter, and migrations still need deployment configuration; there are no real provider credentials in this project.
