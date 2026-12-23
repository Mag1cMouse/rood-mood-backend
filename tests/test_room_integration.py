import unittest

from app import create_app
from app.extensions import db, socketio


class RoomIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True,
            "ENVIRONMENT": "testing",
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "JWT_SECRET_KEY": "test-key-not-for-deployments-0123456789",
            "CORS_ORIGINS": "http://localhost:5173",
        })
        self.client = self.app.test_client()
        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def test_health_checks_catalogue_tables(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        with self.app.app_context():
            db.drop_all()
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json["database"], "unavailable")

    def test_frontend_preflight(self):
        origin = "http://localhost:5173"
        response = self.client.options("/api/v1/rooms/1/playback", headers={
            "Origin": origin,
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "authorization,content-type",
        })
        self.assertEqual(response.headers["Access-Control-Allow-Origin"], origin)
        self.assertIn("PUT", response.headers["Access-Control-Allow-Methods"])
        for header in ("authorization", "content-type"):
            self.assertIn(header, response.headers["Access-Control-Allow-Headers"].lower())

    def register(self, name):
        response = self.client.post("/api/v1/auth/register", json={
            "username": name, "email": f"{name}@example.test", "password": "test-password",
        })
        self.assertEqual(response.status_code, 201)
        return response.json["access_token"]

    def test_rest_chat_reaches_listener_only_until_leave(self):
        host = {"Authorization": "Bearer " + self.register("host")}
        token = self.register("listener")
        listener = {"Authorization": "Bearer " + token}
        created = self.client.post("/api/v1/rooms", headers=host, json={"name": "Room"})
        self.assertEqual(created.status_code, 201)
        room_id = created.json["room"]["id"]
        path = f"/api/v1/rooms/{room_id}"
        self.assertEqual(self.client.post(path + "/join", headers=listener).status_code, 200)
        socket = socketio.test_client(self.app, auth={"token": token})
        try:
            self.assertTrue(socket.emit("room:join", {"room_id": room_id}, callback=True)["ok"])
            self.assertEqual(self.client.get(path).json["room"]["listener_count"], 2)
            for message, expected in (("before", ["before"]), ("after", [])):
                if message == "after":
                    left = self.client.post(path + "/leave", headers=listener)
                    self.assertEqual(left.json["listener_count"], 1)
                    self.assertEqual(self.client.get(path).json["room"]["listener_count"], 1)
                sent = self.client.post(path + "/messages", headers=host, json={"body": message})
                self.assertEqual(sent.status_code, 201)
                received = [e["args"][0]["body"] for e in socket.get_received() if e["name"] == "room:message"]
                self.assertEqual(received, expected)
        finally:
            if socket.is_connected():
                socket.disconnect()
