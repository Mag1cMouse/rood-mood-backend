# RoomMood backend

Flask API for the RoomMood music-room project. It includes accounts, profiles, room creation and membership, synchronized playback state, queue, chat, reactions, friends and direct messages, playlist management, track/room ratings, listening history, settings, and a compact token/API/player page.

The REST API is rooted at `/api/v1`. PostgreSQL is the production database. Room updates can also be sent through Socket.IO.

## Run locally

Use Python 3.11 or newer. In PowerShell:

```powershell
$python = Join-Path $env:LOCALAPPDATA 'Python\bin\python.exe'
if (-not (Test-Path $python)) { $python = 'py' }
& $python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Create the PostgreSQL database and user in `DATABASE_URL`, then initialize the schema:

```powershell
flask --app app:create_app db init
flask --app app:create_app db migrate -m "Initial schema"
flask --app app:create_app db upgrade
flask --app app:create_app seed-demo
python run.py
```

The API listens on `http://localhost:5000`; health check: `GET /health`. In production, set `SECRET_KEY`, `JWT_SECRET_KEY` and `TOKEN_ENCRYPTION_KEY` to three independent random strings of at least 32 characters each. Set `CORS_ORIGINS` to a comma-separated list of allowed front-end origins. Production startup rejects example secrets, reused keys and wildcard origins.

If the database was already initialized before the login limiter was added, generate and apply a migration after updating the code:

```powershell
flask --app app:create_app db migrate -m "Add login attempt limiter"
flask --app app:create_app db upgrade
```

## Local SQLite on Linux

For a local development instance, use `DATABASE_URL=sqlite:///roommood-local.db` in the ignored `.env` file. Flask resolves this to `instance/roommood-local.db`. Set three distinct local secrets and allow the React origin `http://localhost:5173` in `CORS_ORIGINS`. Keep existing secrets when reusing an existing database with encrypted provider tokens.

With dependencies installed and the virtual environment active, initialize a **new** database with `flask --app run:app shell`, then run `from app.extensions import db` and `db.create_all()`. Exit the shell. Run `flask --app run:app seed-demo` to add five fictional tracks with metadata only. For an initialized database, start directly with `python run.py` in a terminal.

`GET /health` checks that the database can read the rooms and tracks tables. It returns 503 when these queries fail.

## App account authentication

Register through `POST /api/v1/auth/register` with an email or phone, password, and optional username. Login through `POST /api/v1/auth/login` with `identifier` and `password`. Send `access_token` as `Authorization: Bearer <token>`. Socket.IO clients pass the JWT in the `auth` object as `{ "token": "<token>" }`. Logout through `POST /api/v1/auth/logout`; the JWT is revoked and sockets created with that token are removed.

Five failed login attempts for the same identifier or IP start a 15-minute block. The counter is stored in PostgreSQL (SQLite is supported for local tests). Email/phone are login identifiers; SMS verification and identity-provider login are not enabled.

Run the local verification suite with `python -m unittest discover -s tests -v`.

## Music provider tokens and playlists

The server validates a provider token before saving it, encrypts it in PostgreSQL, fetches the provider's playlist list, and imports playlist track metadata by provider playlist ID. Access/refresh tokens are never returned by RoomMood. Tokens are not logged. The metadata includes provider IDs and external links; audio is not downloaded or proxied.

Supported adapters:

| Service | Token needed | Read behavior |
| --- | --- | --- |
| Spotify | User OAuth access token with `playlist-read-private` | Validates profile and playlist access; reads current user's playlists and playlist items. Set `SPOTIFY_CLIENT_ID` and optionally `SPOTIFY_CLIENT_SECRET` for token refresh. [Spotify playlist API](https://developer.spotify.com/personal/documentation/web-api/reference/get-a-list-of-current-users-playlists) |
| Apple Music | Music User Token, plus server-side `APPLE_MUSIC_DEVELOPER_TOKEN` | Reads the user's library playlists and tracks. The developer token belongs only in backend environment configuration. [Apple Music library playlists](https://developer.apple.com/documentation/applemusicapi/get-all-library-playlists) |
| SoundCloud | User OAuth access token | Validates `/me` and playlist access. Set `SOUNDCLOUD_CLIENT_ID` and `SOUNDCLOUD_CLIENT_SECRET` to refresh expiring tokens. [SoundCloud API authentication and playlists](https://developers.soundcloud.com/docs/api/guide) |

Yandex Music, VK Music, and Deezer are not offered as supported adapters. Their public/official user-playlist API access could not be established for this project; unsupported tokens are rejected with an explicit response instead of being silently stored as connected.

Connect a checked token:

```http
POST /api/v1/users/me/integrations/spotify/token
Authorization: Bearer <RoomMood JWT>
Content-Type: application/json

{ "access_token": "<Spotify user token>", "refresh_token": "<optional refresh token>", "expires_in": 3600 }
```

Fetch playlists and import one into the RoomMood catalogue:

```http
GET /api/v1/users/me/integrations/spotify/playlists
Authorization: Bearer <RoomMood JWT>

POST /api/v1/users/me/integrations/spotify/playlists/import
Authorization: Bearer <RoomMood JWT>
Content-Type: application/json

{ "playlist_id": "<provider playlist ID>" }
```

Imported tracks are available from `GET /api/v1/tracks` and can be added to a room queue. `GET /api/v1/users/me/playlists` lists local and imported playlists. Provider token expiry, revoked access, missing permissions, and provider rate limits are returned as actionable API errors.

The backend does not stream music. Room playback synchronizes the selected track metadata, position, and play/pause state; actual audio must be played through the connected provider's player. Spotify currently exposes playlist metadata through this adapter, not audio bytes.

## Main API groups

| Area | Routes |
| --- | --- |
| Account and profile | `POST /auth/register`, `POST /auth/login`, `GET /auth/me`, `PATCH /users/me`, `PATCH /users/me/settings`, `POST /users/me/avatar` |
| Rooms | `GET /rooms`, `POST /rooms`, `GET /rooms/{id}`, `POST /rooms/{id}/join`, `POST /rooms/{id}/leave`, `PATCH /rooms/{id}`, favorites, invites, participants |
| Room playback | `/rooms/{id}/queue`, `/playback`, `/next`, `/previous`, messages, reactions, ratings |
| Music | `GET /tracks`, `POST /tracks/import`, recommendations, likes/dislikes, track ratings, favorite artists |
| Playlists | `/users/me/playlists`, `/playlists/{id}`, add/remove tracks |
| Social and history | friends, friend requests, follows, `/messages/{user_id}`, `GET /users/me/history`, profile statistics |
| Provider accounts | `/users/me/integrations`, provider token, provider playlists and playlist import |

## Socket.IO

Clients can send `room:join`, `room:leave`, `room:message`, `room:reaction`, `room:playback` and `room:queue:add`. The server checks JWT expiry and revocation for each event.

Listen for `room:participant_joined`, `room:participant_left`, `room:message`, `room:reaction`, `playback:updated` and `queue:updated` to update the room interface.

## Frontend

Flask serves a compact connection guide and room player at `http://localhost:5000/`. It does not show RoomMood registration/login forms. Register through the API, paste the returned RoomMood JWT into the page, then connect a supported provider token. The page lists provider playlists and imports their metadata into the catalogue.

The player controls RoomMood's shared state. It does not play an audio stream on its own. For the React frontend on Netlify, set `VITE_API_BASE_URL` to `https://<backend-host>/api/v1` before building and add the page origin to `CORS_ORIGINS`. Use the numeric IDs returned by the API for rooms, tracks, playlists and users.
