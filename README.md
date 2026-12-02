# RoomMood backend

Flask API for the RoomMood interface. It covers account registration with email or phone and password, profiles, rooms, synchronized room state, chat, queue, playlists, social features, ratings, listening history, avatar uploads, and settings.

The API is rooted at `/api/v1`. PostgreSQL is the configured database. Room and playback updates use Socket.IO; most list and edit operations use REST.

## Start locally

Use Python 3.11 or newer. In PowerShell:

```powershell
$python = Join-Path $env:LOCALAPPDATA 'Python\bin\python.exe'
if (-not (Test-Path $python)) { $python = 'py' }
& $python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Create a PostgreSQL database and user matching `DATABASE_URL` in `.env`, then initialize the schema:

```powershell
flask --app app:create_app db init
flask --app app:create_app db migrate -m "Initial schema"
flask --app app:create_app db upgrade
flask --app app:create_app seed-demo
python run.py
```

The API listens on `http://localhost:5000`; the health check is `GET /health`. Set `CORS_ORIGINS` to a comma-separated list of front-end origins. Before deployment, set strong, stable `SECRET_KEY`, `JWT_SECRET_KEY`, and `TOKEN_ENCRYPTION_KEY` values and explicit allowed CORS origins; the app refuses to start in production with the development defaults.

## Authentication

Register with `POST /api/v1/auth/register` and send `email` or `phone`, `password`, and optionally `username`. Login with `POST /api/v1/auth/login` and an `identifier` (email or phone) plus password. Send the returned token as `Authorization: Bearer <token>`. WebSocket clients pass it in the Socket.IO `auth` object as `{ "token": "..." }`. Log out with `POST /api/v1/auth/logout`; the server revokes the JWT and disconnects its active sockets.

Email and phone are identifiers for app password login; this is a JWT-based app session, not external identity-provider SSO. SMS verification is not enabled because no SMS provider was specified.

## Main API groups

| Area | Routes |
| --- | --- |
| Account and profile | `POST /auth/register`, `POST /auth/login`, `GET /auth/me`, `PATCH /users/me`, `POST /users/me/avatar`, `PATCH /users/me/settings` |
| Rooms | `GET /rooms`, `POST /rooms`, `GET /rooms/{id}`, `POST /rooms/{id}/join`, `POST /rooms/{id}/leave`, `PATCH /rooms/{id}`, room favorites and invites |
| Room features | `/rooms/{id}/queue`, `/playback`, `/messages`, `/participants`, `/ratings`, `POST /rooms/{id}/next` |
| Music | `GET /tracks`, `POST /tracks/import`, track preferences and ratings, favorite artists |
| Playlists | `/users/me/playlists`, `/playlists/{id}`, playlist track add/remove |
| Social | Friends and requests, follows, direct conversations at `/messages/{user_id}` |
| History | `GET /users/me/history`, room rating lists, profile statistics |
| Service accounts | `POST /users/me/integrations/{provider}/token`, `GET /users/me/integrations`, imported playlist sync routes |

Room Socket.IO events: `room:join`, `room:leave`, `room:message`, `room:reaction`, `room:playback`, and `room:queue:add`. The server broadcasts `room:participant_joined`, `room:participant_left`, `room:message`, `room:reaction`, `playback:updated`, and `queue:updated`.

## Music services

Tracks are stored as provider metadata and external links. This backend does not proxy or redistribute copyrighted audio. `flask --app app:create_app seed-demo` loads five fictional tracks for local development; they do not contain audio.

An authenticated user can connect a provider token with `POST /api/v1/users/me/integrations/{provider}/token` using JSON fields `access_token`, optional `refresh_token`, `provider_user_id`, `scopes`, and `expires_in`. The token is encrypted before it is written to PostgreSQL and is never returned by the API. Because token verification and playlist APIs differ by service, the front end (or a provider-specific adapter) sends normalized playlist metadata to `POST /api/v1/users/me/integrations/{provider}/playlists/import`; the backend stores the playlist and tracks. Imported playlists can be listed with `GET /api/v1/users/me/integrations/{provider}/playlists`. Set a stable `TOKEN_ENCRYPTION_KEY` before connecting real accounts.

The generic token endpoint stores a credential but cannot verify it or fetch playlists without a service-specific API adapter. Playback in a shared room is synchronized as track metadata and player state; actual audio is played by the connected front-end/provider.

## Frontend connection

The provided Netlify demo is a static interface. Configure its API base URL to `https://<backend-host>/api/v1` and allow that origin in `CORS_ORIGINS`. Use stable numeric database IDs from API responses for rooms, tracks, playlists, and users.
