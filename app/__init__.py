import os
from pathlib import Path

from flask import Flask, jsonify, send_from_directory
from flask_cors import CORS
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import HTTPException

from .extensions import db, jwt, migrate, socketio


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    app.config.from_mapping(
        SECRET_KEY=os.getenv("SECRET_KEY", "change-me-before-deploying"),
        JWT_SECRET_KEY=os.getenv("JWT_SECRET_KEY", os.getenv("SECRET_KEY", "change-me-before-deploying")),
        TOKEN_ENCRYPTION_KEY=os.getenv("TOKEN_ENCRYPTION_KEY", ""),
        SQLALCHEMY_DATABASE_URI=os.getenv(
            "DATABASE_URL",
            "postgresql+psycopg://postgres:postgres@localhost:5432/roommood",
        ),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_ACCESS_TOKEN_EXPIRES=60 * 60 * 24 * 7,
        MAX_CONTENT_LENGTH=5 * 1024 * 1024,
        PORT=int(os.getenv("PORT", "5000")),
        ENVIRONMENT=os.getenv("ENVIRONMENT", "development"),
        CORS_ORIGINS=os.getenv("CORS_ORIGINS", "*"),
        SPOTIFY_CLIENT_ID=os.getenv("SPOTIFY_CLIENT_ID", ""),
        SPOTIFY_CLIENT_SECRET=os.getenv("SPOTIFY_CLIENT_SECRET", ""),
        APPLE_MUSIC_DEVELOPER_TOKEN=os.getenv("APPLE_MUSIC_DEVELOPER_TOKEN", ""),
        SOUNDCLOUD_CLIENT_ID=os.getenv("SOUNDCLOUD_CLIENT_ID", ""),
        SOUNDCLOUD_CLIENT_SECRET=os.getenv("SOUNDCLOUD_CLIENT_SECRET", ""),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )
    if test_config:
        app.config.update(test_config)

    if app.config["ENVIRONMENT"] == "production":
        secrets = {
            "SECRET_KEY": app.config["SECRET_KEY"],
            "JWT_SECRET_KEY": app.config["JWT_SECRET_KEY"],
            "TOKEN_ENCRYPTION_KEY": app.config["TOKEN_ENCRYPTION_KEY"],
        }
        invalid = [name for name, value in secrets.items()
                   if not isinstance(value, str) or len(value) < 32
                   or any(marker in value.lower() for marker in ("change-me", "replace-with", "example", "password"))]
        if invalid:
            raise RuntimeError("Set independent secrets of at least 32 characters in production: " + ", ".join(invalid))
        if len(set(secrets.values())) != len(secrets):
            raise RuntimeError("SECRET_KEY, JWT_SECRET_KEY, and TOKEN_ENCRYPTION_KEY must all be different")

    db.init_app(app)
    jwt.init_app(app)
    migrate.init_app(app, db)

    origins = [origin.strip() for origin in app.config["CORS_ORIGINS"].split(",") if origin.strip()]
    if app.config["ENVIRONMENT"] == "production" and (not origins or "*" in origins):
        raise RuntimeError("Set explicit CORS_ORIGINS values in production; wildcard origins are not allowed")
    CORS(app, resources={r"/api/*": {"origins": origins}})
    socketio.init_app(app, cors_allowed_origins=origins, async_mode="threading")

    from . import models  # noqa: F401
    from .models import RevokedToken
    from .api import api
    from .realtime import register_socket_handlers

    @jwt.token_in_blocklist_loader
    def is_token_revoked(jwt_header, jwt_payload):
        return db.session.get(RevokedToken, jwt_payload["jti"]) is not None

    app.register_blueprint(api, url_prefix="/api/v1")
    register_socket_handlers()

    @app.get("/")
    def frontend():
        return send_from_directory(Path(app.root_path) / "static", "index.html")

    @app.get("/app.css")
    def frontend_css():
        return send_from_directory(Path(app.root_path) / "static", "app.css")

    @app.get("/app.js")
    def frontend_js():
        return send_from_directory(Path(app.root_path) / "static", "app.js")

    @app.get("/health")
    def health():
        try:
            # Exercise the catalogue schema as well as the database connection.
            for model in (models.Room, models.Track):
                db.session.execute(db.select(model.id).limit(1))
        except SQLAlchemyError:
            db.session.rollback()
            return jsonify({"status": "error", "service": "roommood-api", "database": "unavailable"}), 503
        return jsonify({"status": "ok", "service": "roommood-api"})

    @app.cli.command("seed-demo")
    def seed_demo():
        """Add a small metadata-only catalog for local development."""
        from .models import Track

        examples = [
            ("demo-1", "Ночной маршрут", "RoomMood Demo", "Инди", 214),
            ("demo-2", "Тёплый свет", "RoomMood Demo", "Лоу-фай", 188),
            ("demo-3", "После дождя", "RoomMood Demo", "Поп", 201),
            ("demo-4", "Город не спит", "RoomMood Demo", "Электроника", 236),
            ("demo-5", "Тихая сторона", "RoomMood Demo", "Эмбиент", 255),
        ]
        added = 0
        for provider_track_id, title, artist, genre, duration in examples:
            exists = db.session.execute(db.select(Track.id).where(
                Track.provider == "demo", Track.provider_track_id == provider_track_id
            )).scalar_one_or_none()
            if not exists:
                db.session.add(Track(provider="demo", provider_track_id=provider_track_id,
                                    title=title, artist=artist, genre=genre, duration_seconds=duration))
                added += 1
        db.session.commit()
        print(f"Added {added} demo tracks.")

    @app.errorhandler(HTTPException)
    def handle_http_error(error):
        return jsonify({"error": error.name, "message": error.description}), error.code

    @app.errorhandler(Exception)
    def handle_unexpected_error(error):
        app.logger.exception("Unhandled API error", exc_info=error)
        return jsonify({"error": "Internal Server Error", "message": "An unexpected error occurred."}), 500

    return app
