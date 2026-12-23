import unittest
from datetime import timedelta
from unittest.mock import patch

from app import create_app
from app.extensions import db, socketio
from app.models import ConnectedAccount, Friendship, ListeningHistory, Playlist, RoomInvite, Track, User
from flask_jwt_extended import create_access_token


class FakeResponse:
    def __init__(self, data, status=200):
        self.data = data
        self.status_code = status
        self.ok = status < 400

    def json(self):
        return self.data


class BackendReviewTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True,
            "ENVIRONMENT": "testing",
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SECRET_KEY": "roommood-test-secret-key-at-least-32-characters",
            "JWT_SECRET_KEY": "roommood-test-jwt-key-at-least-32-characters",
            "TOKEN_ENCRYPTION_KEY": "roommood-test-encryption-key-at-least-32-characters",
            "CORS_ORIGINS": "*",
        })
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.client = self.app.test_client()
        response = self.client.post("/api/v1/auth/register", json={
            "email": "listener@example.com", "username": "listener", "password": "passphrase-123",
        })
        self.assertEqual(response.status_code, 201)
        self.token = response.json["access_token"]
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.context.pop()

    def test_spotify_token_validation_playlist_import_and_encryption(self):
        def fake_request(method, url, **kwargs):
            if url.endswith("/me"):
                return FakeResponse({"id": "spotify-user-42"})
            if url.endswith("/me/playlists"):
                if kwargs.get("params", {}).get("limit") == 1:
                    return FakeResponse({"items": []})
                return FakeResponse({"items": [{
                    "id": "playlist123", "name": "Evening", "description": "",
                    "public": False, "images": [], "items": {"total": 1}, "next": None,
                }]})
            if url.endswith("/playlists/playlist123"):
                return FakeResponse({"id": "playlist123", "name": "Evening", "description": "",
                                     "public": False, "images": [], "external_urls": {"spotify": "https://open.spotify.com/playlist/playlist123"}})
            if url.endswith("/playlists/playlist123/items"):
                return FakeResponse({"items": [{"item": {
                    "id": "track321", "name": "A song", "duration_ms": 123000,
                    "artists": [{"name": "An artist"}], "album": {"name": "An album", "images": []},
                    "external_urls": {"spotify": "https://open.spotify.com/track/track321"},
                }}], "next": None})
            self.fail(f"Unexpected provider URL: {url}")

        with patch("app.music_providers.requests.request", side_effect=fake_request):
            connected = self.client.post(
                "/api/v1/users/me/integrations/spotify/token", headers=self.headers,
                json={"access_token": "a-valid-provider-token"},
            )
            self.assertEqual(connected.status_code, 201, connected.json)
            self.assertEqual(connected.json["provider_user_id"], "spotify-user-42")
            account = db.session.execute(db.select(ConnectedAccount)).scalar_one()
            self.assertNotIn("a-valid-provider-token", account.access_token_encrypted)

            listed = self.client.get("/api/v1/users/me/integrations/spotify/playlists", headers=self.headers)
            self.assertEqual(listed.status_code, 200, listed.json)
            self.assertEqual(listed.json["items"][0]["id"], "playlist123")

            imported = self.client.post(
                "/api/v1/users/me/integrations/spotify/playlists/import", headers=self.headers,
                json={"playlist_id": "playlist123"},
            )
            self.assertEqual(imported.status_code, 201, imported.json)
            self.assertEqual(imported.json["playlist"]["track_count"], 1)
            self.assertEqual(imported.json["playlist"]["tracks"][0]["title"], "A song")
            self.assertEqual(db.session.execute(db.select(Track)).scalars().one().provider_track_id, "track321")
            self.assertEqual(db.session.execute(db.select(Playlist)).scalars().one().source_playlist_id, "playlist123")

    def test_invalid_provider_token_is_rejected_and_not_saved(self):
        with patch("app.music_providers.requests.request", return_value=FakeResponse({}, status=401)):
            response = self.client.post(
                "/api/v1/users/me/integrations/spotify/token", headers=self.headers,
                json={"access_token": "a-wrong-provider-token"},
            )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(db.session.execute(db.select(ConnectedAccount)).scalars().all(), [])

    def test_apple_music_requires_developer_token_and_imports_library_tracks(self):
        self.app.config["APPLE_MUSIC_DEVELOPER_TOKEN"] = "server-side-developer-token"

        def fake_request(method, url, **kwargs):
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer server-side-developer-token")
            self.assertEqual(kwargs["headers"]["Music-User-Token"], "apple-user-token")
            if url.endswith("/me/library/playlists"):
                if kwargs.get("params", {}).get("limit") == 1:
                    return FakeResponse({"data": []})
                return FakeResponse({"data": [{"id": "pl.apple", "attributes": {
                    "name": "Apple list", "url": "https://music.apple.com/playlist/pl.apple",
                }}], "next": None})
            if url.endswith("/me/library/playlists/pl.apple"):
                return FakeResponse({"data": [{"id": "pl.apple", "attributes": {"name": "Apple list"}}]})
            if url.endswith("/me/library/playlists/pl.apple/tracks"):
                return FakeResponse({"data": [{"id": "song.apple", "attributes": {
                    "name": "Apple song", "artistName": "Apple artist", "durationInMillis": 60000,
                    "url": "https://music.apple.com/song/song.apple",
                }}]})
            self.fail(f"Unexpected Apple Music URL: {url}")

        with patch("app.music_providers.requests.request", side_effect=fake_request):
            connected = self.client.post(
                "/api/v1/users/me/integrations/apple_music/token", headers=self.headers,
                json={"access_token": "apple-user-token"},
            )
            self.assertEqual(connected.status_code, 201, connected.json)
            imported = self.client.post(
                "/api/v1/users/me/integrations/apple_music/playlists/import", headers=self.headers,
                json={"playlist_id": "pl.apple"},
            )
        self.assertEqual(imported.status_code, 201, imported.json)
        self.assertEqual(imported.json["playlist"]["tracks"][0]["title"], "Apple song")

    def test_soundcloud_oauth_token_imports_playlist(self):
        def fake_request(method, url, **kwargs):
            self.assertEqual(kwargs["headers"]["Authorization"], "OAuth soundcloud-user-token")
            if url.endswith("/me"):
                return FakeResponse({"id": 1234})
            if url.endswith("/me/playlists"):
                if kwargs.get("params", {}).get("limit") == 1:
                    return FakeResponse({"collection": [], "next_href": None})
                return FakeResponse({"collection": [{"id": 2345, "title": "Cloud list", "sharing": "private",
                                                     "track_count": 1}], "next_href": None})
            if url.endswith("/playlists/2345"):
                return FakeResponse({"id": 2345, "title": "Cloud list", "sharing": "private"})
            if url.endswith("/playlists/2345/tracks"):
                return FakeResponse({"collection": [{
                    "id": 9876, "title": "Cloud song", "duration": 71000,
                    "user": {"username": "Cloud artist"},
                    "permalink_url": "https://soundcloud.com/artist/cloud-song",
                }], "next_href": None})
            self.fail(f"Unexpected SoundCloud URL: {url}")

        with patch("app.music_providers.requests.request", side_effect=fake_request):
            connected = self.client.post(
                "/api/v1/users/me/integrations/soundcloud/token", headers=self.headers,
                json={"access_token": "soundcloud-user-token"},
            )
            self.assertEqual(connected.status_code, 201, connected.json)
            imported = self.client.post(
                "/api/v1/users/me/integrations/soundcloud/playlists/import", headers=self.headers,
                json={"playlist_id": "2345"},
            )
        self.assertEqual(imported.status_code, 201, imported.json)
        self.assertEqual(imported.json["playlist"]["tracks"][0]["artist"], "Cloud artist")

    def test_unsupported_provider_is_rejected(self):
        response = self.client.post(
            "/api/v1/users/me/integrations/yandex_music/token", headers=self.headers,
            json={"access_token": "a-provider-token"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("spotify", response.json["message"])

    def test_apple_music_requires_server_developer_token(self):
        response = self.client.post(
            "/api/v1/users/me/integrations/apple_music/token", headers=self.headers,
            json={"access_token": "apple-user-token"},
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(db.session.execute(db.select(ConnectedAccount)).scalars().all(), [])

    def test_likes_dislikes_track_ratings_and_history_are_separate(self):
        imported = self.client.post("/api/v1/tracks/import", headers=self.headers, json={
            "title": "Review track", "artist": "Review artist", "provider": "local",
            "provider_track_id": "review-track-1", "duration_seconds": 180,
        })
        self.assertEqual(imported.status_code, 201, imported.json)
        track_id = imported.json["track"]["id"]
        user_id = db.session.execute(db.select(User.id).where(User.email == "listener@example.com")).scalar_one()
        db.session.add(ListeningHistory(user_id=user_id, track_id=track_id, listened_seconds=90))
        db.session.commit()

        self.assertEqual(self.client.get("/api/v1/users/me/liked-tracks", headers=self.headers).json["items"], [])
        history = self.client.get("/api/v1/users/me/history", headers=self.headers).json["items"]
        self.assertEqual(history[0]["track"]["id"], track_id)

        liked = self.client.post(f"/api/v1/tracks/{track_id}/preference", headers=self.headers,
                                  json={"value": "like"})
        self.assertEqual(liked.status_code, 200)
        liked_items = self.client.get("/api/v1/users/me/liked-tracks", headers=self.headers).json["items"]
        self.assertEqual([item["id"] for item in liked_items], [track_id])

        disliked = self.client.post(f"/api/v1/tracks/{track_id}/preference", headers=self.headers,
                                     json={"value": "dislike"})
        self.assertEqual(disliked.status_code, 200)
        self.assertEqual(self.client.get("/api/v1/users/me/liked-tracks", headers=self.headers).json["items"], [])
        disliked_items = self.client.get("/api/v1/users/me/disliked-tracks", headers=self.headers).json["items"]
        self.assertEqual([item["id"] for item in disliked_items], [track_id])

        rated = self.client.post(f"/api/v1/tracks/{track_id}/ratings", headers=self.headers,
                                 json={"score": 8})
        self.assertEqual(rated.status_code, 200)
        ratings = self.client.get("/api/v1/users/me/track-ratings", headers=self.headers).json["items"]
        self.assertEqual(ratings[0]["score"], 8)

    def test_home_page_serves_token_guide_and_player_assets(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"connectForm", page.data)
        self.assertIn(b"player-panel", page.data)
        self.assertIn("Как пользоваться API".encode("utf-8"), page.data)
        page.close()

        stylesheet = self.client.get("/app.css")
        self.assertEqual(stylesheet.status_code, 200)
        stylesheet.close()

        script = self.client.get("/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn(b"loadServicePlaylists", script.data)
        script.close()
    def test_login_is_blocked_after_five_failed_attempts(self):
        for _ in range(5):
            response = self.client.post("/api/v1/auth/login", json={
                "identifier": "listener@example.com", "password": "incorrect-password",
            })
            self.assertEqual(response.status_code, 401)
        blocked = self.client.post("/api/v1/auth/login", json={
            "identifier": "listener@example.com", "password": "passphrase-123",
        })
        self.assertEqual(blocked.status_code, 429)
        self.assertGreater(int(blocked.headers["Retry-After"]), 0)

    def test_user_search_respects_private_and_friends_visibility(self):
        response = self.client.post("/api/v1/auth/register", json={
            "email": "private@example.com", "username": "private-listener", "password": "passphrase-123",
        })
        private_user_id = response.json["user"]["id"]
        private_token = response.json["access_token"]
        private_headers = {"Authorization": f"Bearer {private_token}"}
        updated = self.client.patch("/api/v1/users/me/settings", headers=private_headers,
                                    json={"profile_visibility": "private", "notifications": False})
        self.assertEqual(updated.status_code, 200)
        self.assertFalse(updated.json["settings"]["notifications"])

        search = self.client.get("/api/v1/users?q=private-listener", headers=self.headers)
        self.assertEqual(search.status_code, 200, search.json)
        self.assertEqual(search.json["pagination"]["total"], 0)
        self.client.patch("/api/v1/users/me/settings", headers=private_headers,
                          json={"profile_visibility": "friends"})
        search = self.client.get("/api/v1/users?q=private-listener", headers=self.headers)
        self.assertEqual(search.json["pagination"]["total"], 0)

        sent = self.client.post("/api/v1/users/me/friends", headers=self.headers,
                                json={"user_id": private_user_id})
        self.assertEqual(sent.status_code, 201)
        request_id = self.client.get("/api/v1/users/me/friend-requests", headers=private_headers).json["items"][0]["id"]
        accepted = self.client.patch(f"/api/v1/users/me/friend-requests/{request_id}",
                                     headers=private_headers, json={"action": "accept"})
        self.assertEqual(accepted.status_code, 200, accepted.json)
        search = self.client.get("/api/v1/users?q=private-listener", headers=self.headers)
        self.assertEqual(search.json["pagination"]["total"], 1)

    def test_playback_rejects_malformed_values(self):
        room = self.client.post("/api/v1/rooms", headers=self.headers,
                                json={"name": "Evening room"}).json["room"]
        response = self.client.put(f"/api/v1/rooms/{room['id']}/playback", headers=self.headers,
                                   json={"position_seconds": "NaN", "is_playing": "false"})
        self.assertEqual(response.status_code, 400)

    def test_closing_room_finishes_membership_and_records_history(self):
        imported = self.client.post("/api/v1/tracks/import", headers=self.headers, json={
            "title": "Closing song", "artist": "RoomMood", "provider": "local",
            "provider_track_id": "closing-song", "duration_seconds": 120,
        })
        track_id = imported.json["track"]["id"]
        room = self.client.post("/api/v1/rooms", headers=self.headers, json={"name": "Room to close"}).json["room"]
        queue_item = self.client.post(f"/api/v1/rooms/{room['id']}/queue", headers=self.headers,
                                       json={"track_id": track_id}).json
        room_socket = socketio.test_client(self.app, auth={"token": self.token})
        joined = room_socket.emit("room:join", {"room_id": room["id"]}, callback=True)
        self.assertTrue(joined["ok"])
        room_socket.get_received()
        removable = self.client.post(f"/api/v1/rooms/{room['id']}/queue", headers=self.headers,
                                     json={"track_id": track_id}).json
        self.assertTrue(any(event["name"] == "queue:updated" and event["args"][0]["action"] == "added"
                            for event in room_socket.get_received()))
        removed = self.client.delete(f"/api/v1/rooms/{room['id']}/queue/{removable['id']}", headers=self.headers)
        self.assertEqual(removed.status_code, 204)
        self.assertTrue(any(event["name"] == "queue:updated" and event["args"][0]["action"] == "removed"
                            for event in room_socket.get_received()))
        self.client.put(f"/api/v1/rooms/{room['id']}/playback", headers=self.headers,
                        json={"current_track_id": track_id, "position_seconds": 42})
        room_socket = socketio.test_client(self.app, auth={"token": self.token})
        joined = room_socket.emit("room:join", {"room_id": room["id"]}, callback=True)
        self.assertTrue(joined["ok"])

        closed = self.client.patch(f"/api/v1/rooms/{room['id']}", headers=self.headers, json={"close": True})
        self.assertEqual(closed.status_code, 200, closed.json)
        self.assertFalse(closed.json["room"]["is_active"])
        self.assertTrue(any(event["name"] == "room:closed" for event in room_socket.get_received()))
        rejected = room_socket.emit("room:message", {"room_id": room["id"], "body": "No"}, callback=True)
        self.assertFalse(rejected["ok"])
        self.assertEqual(self.client.get(f"/api/v1/rooms/{room['id']}/participants").json["items"], [])
        history = self.client.get("/api/v1/users/me/history", headers=self.headers).json["items"]
        self.assertEqual(history[0]["track"]["id"], track_id)
        self.assertEqual(history[0]["listened_seconds"], 42)
        message = self.client.post(f"/api/v1/rooms/{room['id']}/messages", headers=self.headers,
                                   json={"body": "This should be rejected"})
        self.assertEqual(message.status_code, 409)
        reorder = self.client.patch(f"/api/v1/rooms/{room['id']}/queue/{queue_item['id']}",
                                    headers=self.headers, json={"position": 1})
        self.assertEqual(reorder.status_code, 409)
        remove = self.client.delete(f"/api/v1/rooms/{room['id']}/queue/{queue_item['id']}", headers=self.headers)
        self.assertEqual(remove.status_code, 409)

    def test_closed_room_hides_ratings_and_expires_pending_invites(self):
        guest_response = self.client.post("/api/v1/auth/register", json={
            "email": "guest@example.com", "username": "guest-listener", "password": "passphrase-123",
        })
        guest_id = guest_response.json["user"]["id"]
        guest_token = guest_response.json["access_token"]
        owner_id = db.session.execute(db.select(User.id).where(User.email == "listener@example.com")).scalar_one()
        db.session.add(Friendship(requester_id=owner_id, addressee_id=guest_id, status="accepted"))
        db.session.commit()
        room = self.client.post("/api/v1/rooms", headers=self.headers, json={
            "name": "Private room", "is_private": True,
        }).json["room"]
        self.assertTrue(room["is_private"], room)
        private_rating = self.client.get(f"/api/v1/rooms/{room['id']}/ratings")
        self.assertEqual(private_rating.status_code, 404)

        invite = self.client.post(f"/api/v1/rooms/{room['id']}/invites", headers=self.headers,
                                  json={"user_id": guest_id})
        self.assertEqual(invite.status_code, 201)
        guest_invite = self.client.get("/api/v1/users/me/room-invites",
                                       headers={"Authorization": f"Bearer {guest_token}"}).json["items"][0]
        self.client.patch(f"/api/v1/rooms/{room['id']}", headers=self.headers, json={"close": True})
        stored_invite = db.session.get(RoomInvite, guest_invite["id"])
        self.assertEqual(stored_invite.status, "expired")
        accepted = self.client.patch(f"/api/v1/users/me/room-invites/{guest_invite['id']}",
                                     headers={"Authorization": f"Bearer {guest_token}"},
                                     json={"action": "accept"})
        self.assertEqual(accepted.status_code, 409)

    def test_logout_disconnects_socket_and_expired_token_cannot_connect(self):
        valid_socket = socketio.test_client(self.app, auth={"token": self.token})
        self.assertTrue(valid_socket.is_connected())
        response = self.client.post("/api/v1/auth/logout", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(valid_socket.is_connected())

        expired = create_access_token(identity="1", expires_delta=timedelta(seconds=-2))
        expired_socket = socketio.test_client(self.app, auth={"token": expired})
        self.assertFalse(expired_socket.is_connected())

    def test_production_rejects_reused_or_placeholder_secrets(self):
        with self.assertRaises(RuntimeError):
            create_app({
                "TESTING": True,
                "ENVIRONMENT": "production",
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SECRET_KEY": "replace-with-a-long-random-secret-value-that-is-long-enough",
                "JWT_SECRET_KEY": "replace-with-a-long-random-secret-value-that-is-long-enough",
                "TOKEN_ENCRYPTION_KEY": "replace-with-a-long-random-secret-value-that-is-long-enough",
                "CORS_ORIGINS": "https://example.test",
            })
        with self.assertRaises(RuntimeError):
            create_app({
                "TESTING": True,
                "ENVIRONMENT": "production",
                "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
                "SECRET_KEY": "secret-key-1-with-more-than-32-characters",
                "JWT_SECRET_KEY": "secret-key-2-with-more-than-32-characters",
                "TOKEN_ENCRYPTION_KEY": "secret-key-3-with-more-than-32-characters",
                "CORS_ORIGINS": "https://trusted.example,*",
            })


if __name__ == "__main__":
    unittest.main()
