import base64
import hashlib
import hmac
import math
import re
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

from flask import Blueprint, abort, current_app, jsonify, request, send_from_directory, url_for
from flask_jwt_extended import create_access_token, get_jwt, get_jwt_identity, jwt_required
from PIL import Image, UnidentifiedImageError
from cryptography.fernet import Fernet
from sqlalchemy import case, or_, func
from werkzeug.security import check_password_hash, generate_password_hash

from .extensions import db
from .models import (
    ChatMessage, ConnectedAccount, DirectMessage, FavoriteArtist, Follow, Friendship, LoginAttempt,
    ListeningHistory, PlaybackState, Playlist, PlaylistTrack, QueueItem, Room,
    RevokedToken, RoomInvite, RoomMembership, RoomPlaybackHistory, RoomRating, Track, TrackPreference, TrackRating, User,
    utcnow,
)
from .music_providers import ProviderError, get_provider


api = Blueprint("api", __name__)
GENRES = ["Поп", "Рэп", "Рок", "Инди", "Электроника", "Джаз", "Лоу-фай", "Эмбиент"]


def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def safe_http_url(value):
    value = str(value or "").strip()
    parsed = urlparse(value)
    return value if parsed.scheme in ("http", "https") and parsed.netloc else None


def require_bool(value, field):
    if not isinstance(value, bool):
        abort(400, description=f"{field} must be a boolean")
    return value


LOGIN_LIMIT = 5
LOGIN_WINDOW_SECONDS = 15 * 60


def login_attempt_keys(identifier):
    secret = current_app.config["SECRET_KEY"].encode("utf-8")
    normalized = identifier.strip().lower()
    phone = re.sub(r"[\s()\-]", "", normalized)
    if re.fullmatch(r"\+?[0-9]{7,15}", phone):
        normalized = f"phone:{phone}"
    else:
        normalized = f"identifier:{normalized}"
    values = (normalized, f"ip:{request.remote_addr or 'unknown'}")
    return [hmac.new(secret, value.encode("utf-8"), hashlib.sha256).hexdigest() for value in values]


def login_retry_after(key_hashes):
    now = int(datetime.now(timezone.utc).timestamp())
    rows = db.session.execute(db.select(LoginAttempt).where(LoginAttempt.key_hash.in_(key_hashes))).scalars().all()
    return max((row.blocked_until - now for row in rows if row.blocked_until and row.blocked_until > now), default=0)


def record_failed_login(key_hashes):
    now = int(datetime.now(timezone.utc).timestamp())
    reset_window = LoginAttempt.window_started_at <= now - LOGIN_WINDOW_SECONDS
    new_attempts = case((reset_window, 1), else_=LoginAttempt.attempts + 1)
    new_blocked_until = case((new_attempts >= LOGIN_LIMIT, now + LOGIN_WINDOW_SECONDS), else_=None)
    values = {"window_started_at": now, "attempts": 1, "blocked_until": None}
    dialect = db.session.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        raise RuntimeError("Login attempt limiter supports PostgreSQL and SQLite")
    for key_hash in key_hashes:
        statement = insert(LoginAttempt).values(key_hash=key_hash, **values)
        statement = statement.on_conflict_do_update(
            index_elements=[LoginAttempt.key_hash],
            set_={"window_started_at": case((reset_window, now), else_=LoginAttempt.window_started_at),
                  "attempts": new_attempts, "blocked_until": new_blocked_until},
        )
        db.session.execute(statement)
    db.session.commit()


def clear_login_attempts(key_hashes):
    db.session.execute(db.delete(LoginAttempt).where(LoginAttempt.key_hash.in_(key_hashes)))
    db.session.commit()


def current_user():
    identity = get_jwt_identity()
    user = db.session.get(User, int(identity)) if identity else None
    if identity and not user:
        abort(401, description="Account no longer exists")
    return user


def user_or_404(user_id):
    return db.session.get(User, user_id) or abort(404, description="User not found")


def room_or_404(room_id):
    return db.session.get(Room, room_id) or abort(404, description="Room not found")


def track_or_404(track_id):
    return db.session.get(Track, track_id) or abort(404, description="Track not found")


def membership(room_id, user_id):
    return db.session.execute(db.select(RoomMembership).where(
        RoomMembership.room_id == room_id,
        RoomMembership.user_id == user_id,
    )).scalar_one_or_none()


def require_owner(room):
    if room.owner_id != current_user().id:
        abort(403, description="Only the room host can do this")


def ensure_room_access(room):
    if not room.is_private:
        return
    identity = get_jwt_identity()
    try:
        user_id = int(identity) if identity else None
    except (TypeError, ValueError):
        user_id = None
    active_member = db.session.execute(db.select(RoomMembership.id).where(
        RoomMembership.room_id == room.id, RoomMembership.user_id == (user_id or -1),
        RoomMembership.left_at.is_(None),
    )).scalar_one_or_none()
    if room.owner_id != user_id and not active_member:
        abort(404, description="Room not found")


def require_friend(user_id):
    user = current_user()
    friend = db.session.execute(db.select(Friendship.id).where(
        Friendship.status == "accepted",
        or_(
            (Friendship.requester_id == user.id) & (Friendship.addressee_id == user_id),
            (Friendship.requester_id == user_id) & (Friendship.addressee_id == user.id),
        ),
    )).scalar_one_or_none()
    if not friend:
        abort(403, description="Private messages are available to friends")


def pagination(query):
    page = max(1, request.args.get("page", 1, type=int))
    per_page = min(100, max(1, request.args.get("per_page", 20, type=int)))
    total = db.session.execute(db.select(func.count()).select_from(query.order_by(None).subquery())).scalar_one()
    items = db.session.execute(query.limit(per_page).offset((page - 1) * per_page)).scalars().all()
    return items, {"page": page, "per_page": per_page, "total": total, "pages": (total + per_page - 1) // per_page}


def user_json(user, include_private=False):
    result = {
        "id": user.id,
        "username": user.username,
        "bio": user.bio,
        "avatar_url": safe_http_url(user.avatar_url),
        "created_at": user.created_at.isoformat(),
    }
    if include_private:
        result.update({"email": user.email, "phone": user.phone, "settings": user.settings,
                       "tutorial_completed": user.tutorial_completed})
    return result


def track_json(track):
    return {
        "id": track.id, "provider": track.provider, "provider_track_id": track.provider_track_id,
        "title": track.title, "artist": track.artist, "album": track.album,
        "genre": track.genre, "duration_seconds": track.duration_seconds,
        "artwork_url": safe_http_url(track.artwork_url), "external_url": safe_http_url(track.external_url),
    }


def active_listener_count(room_id):
    return db.session.query(func.count(RoomMembership.id)).filter(
        RoomMembership.room_id == room_id, RoomMembership.left_at.is_(None)
    ).scalar() or 0


def room_json(room, viewer_id=None):
    listener_count = active_listener_count(room.id)
    is_favorite = False
    if viewer_id:
        is_favorite = db.session.execute(db.select(Room.id).join(Room.favorited_by).where(
            Room.id == room.id, User.id == viewer_id
        )).scalar_one_or_none() is not None
    return {
        "id": room.id, "name": room.name, "description": room.description,
        "genre": room.genre, "cover_url": safe_http_url(room.cover_url), "owner": user_json(room.owner),
        "listener_count": listener_count, "is_private": room.is_private,
        "is_active": room.is_active, "is_favorite": is_favorite,
        "invite_code": room.invite_code if room.owner_id == viewer_id else None,
        "created_at": room.created_at.isoformat(),
    }


def playlist_json(playlist, include_tracks=False):
    result = {
        "id": playlist.id, "name": playlist.name, "description": playlist.description,
        "cover_url": safe_http_url(playlist.cover_url), "is_public": playlist.is_public,
        "source_provider": playlist.source_provider, "source_playlist_id": playlist.source_playlist_id,
        "track_count": len(playlist.tracks), "created_at": playlist.created_at.isoformat(),
    }
    if include_tracks:
        result["tracks"] = [track_json(item.track) for item in playlist.tracks]
    return result


def message_json(message):
    return {
        "id": message.id, "body": message.body,
        "user": user_json(message.user), "created_at": message.created_at.isoformat(),
    }


def stats_for(user):
    listening_seconds = db.session.query(func.coalesce(func.sum(ListeningHistory.listened_seconds), 0)).filter(
        ListeningHistory.user_id == user.id
    ).scalar()
    friend_count = db.session.query(func.count(Friendship.id)).filter(
        Friendship.status == "accepted",
        or_(Friendship.requester_id == user.id, Friendship.addressee_id == user.id),
    ).scalar()
    room_count = db.session.query(func.count(Room.id)).filter(Room.owner_id == user.id).scalar()
    return {"listening_seconds": int(listening_seconds or 0), "friend_count": friend_count or 0,
            "created_room_count": room_count or 0}


@api.post("/auth/register")
def register():
    data = body()
    email = str(data.get("email") or "").strip().lower() or None
    phone = re.sub(r"[\s()\-]", "", str(data.get("phone") or "")) or None
    password = str(data.get("password") or "")
    username = str(data.get("username") or f"listener-{uuid.uuid4().hex[:8]}").strip()
    if not email and not phone:
        abort(400, description="Provide an email address or phone number")
    if email and (len(email) > 255 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)):
        abort(400, description="Email address is invalid")
    if phone and not re.fullmatch(r"\+?[0-9]{7,15}", phone):
        abort(400, description="Phone number must use international digits, for example +79991234567")
    if len(password) < 8 or len(password) > 1024:
        abort(400, description="Password must contain 8 to 1024 characters")
    if not username or len(username) > 40:
        abort(400, description="Username must contain 1 to 40 characters")
    identity_conditions = [User.username == username]
    if email:
        identity_conditions.append(User.email == email)
    if phone:
        identity_conditions.append(User.phone == phone)
    if db.session.execute(db.select(User.id).where(or_(*identity_conditions))).first():
        abort(409, description="Email, phone, or username is already registered")
    user = User(email=email, phone=phone, username=username, password_hash=generate_password_hash(password))
    db.session.add(user)
    db.session.commit()
    token = create_access_token(identity=str(user.id))
    return jsonify({"access_token": token, "user": user_json(user, True)}), 201


@api.post("/auth/login")
def login():
    data = body()
    identifier = str(data.get("identifier") or data.get("email") or data.get("phone") or "").strip()
    password = str(data.get("password") or "")
    if len(identifier) > 255 or len(password) > 1024:
        abort(400, description="Identifier or password is too long")
    keys = login_attempt_keys(identifier)
    retry_after = login_retry_after(keys)
    if retry_after:
        response = jsonify({"error": "Too Many Requests", "message": "Слишком много попыток входа. Повтори позже."})
        response.headers["Retry-After"] = str(retry_after)
        return response, 429
    phone_identifier = re.sub(r"[\s()\-]", "", identifier)
    user = db.session.execute(db.select(User).where(or_(User.email == identifier.lower(), User.phone == phone_identifier))).scalar_one_or_none()
    if not user or not check_password_hash(user.password_hash, password):
        record_failed_login(keys)
        abort(401, description="Incorrect email/phone or password")
    clear_login_attempts(keys)
    token = create_access_token(identity=str(user.id))
    return jsonify({"access_token": token, "user": user_json(user, True)})


@api.get("/auth/me")
@jwt_required()
def get_me():
    user = current_user()
    return jsonify({"user": user_json(user, True), "stats": stats_for(user)})


@api.post("/auth/logout")
@jwt_required()
def logout():
    claims = get_jwt()
    user_id = current_user().id
    db.session.add(RevokedToken(
        jti=claims["jti"],
        user_id=user_id,
        expires_at=datetime.fromtimestamp(claims["exp"], tz=timezone.utc),
    ))
    db.session.commit()
    from .realtime import disconnect_token_sockets
    disconnect_token_sockets(claims["jti"])
    return jsonify({"logged_out": True})


@api.get("/genres")
def get_genres():
    return jsonify({"genres": GENRES})


@api.get("/onboarding/tutorial")
@jwt_required()
def get_tutorial():
    user = current_user()
    return jsonify({
        "completed": user.tutorial_completed,
        "steps": [
            {"id": "create-room", "target": "room-create", "title": "Создай комнату", "description": "Добавляй треки в общую очередь."},
            {"id": "share", "target": "room-share", "title": "Пригласи друзей", "description": "Отправь ссылку на свою комнату."},
            {"id": "player", "target": "room-player", "title": "Слушайте вместе", "description": "Ведущий управляет плеером, гости отправляют реакции."},
            {"id": "chat", "target": "room-chat", "title": "Общайтесь", "description": "Пишите в чате комнаты во время прослушивания."},
        ],
    })


@api.post("/onboarding/tutorial/complete")
@jwt_required()
def complete_tutorial():
    user = current_user()
    user.tutorial_completed = True
    db.session.commit()
    return jsonify({"completed": True})


@api.get("/users/<int:user_id>")
@jwt_required(optional=True)
def get_public_profile(user_id):
    user = user_or_404(user_id)
    visibility = (user.settings or {}).get("profile_visibility", "public")
    viewer_id = None
    try:
        identity = get_jwt_identity()
        viewer_id = int(identity) if identity else None
    except (TypeError, ValueError):
        pass
    if visibility == "private" and viewer_id != user.id:
        abort(404, description="User not found")
    if visibility == "friends" and viewer_id != user.id:
        friend = False
        if viewer_id:
            friend = db.session.execute(db.select(Friendship.id).where(
                Friendship.status == "accepted",
                or_((Friendship.requester_id == viewer_id) & (Friendship.addressee_id == user.id),
                    (Friendship.requester_id == user.id) & (Friendship.addressee_id == viewer_id)),
            )).scalar_one_or_none() is not None
        if not friend:
            abort(404, description="User not found")
    return jsonify({"user": user_json(user), "stats": stats_for(user)})


@api.patch("/users/me")
@jwt_required()
def update_profile():
    user = current_user()
    data = body()
    if "username" in data:
        username = str(data["username"]).strip()
        if not username or len(username) > 40:
            abort(400, description="Username must contain 1 to 40 characters")
        exists = db.session.execute(db.select(User.id).where(User.username == username, User.id != user.id)).scalar_one_or_none()
        if exists:
            abort(409, description="Username is already in use")
        user.username = username
    if "bio" in data:
        bio = str(data["bio"] or "").strip()
        if len(bio) > 500:
            abort(400, description="Bio must not exceed 500 characters")
        user.bio = bio
    if "avatar_url" in data:
        user.avatar_url = str(data["avatar_url"] or "")[:1024] or None
    if "tutorial_completed" in data:
        user.tutorial_completed = require_bool(data["tutorial_completed"], "tutorial_completed")
    db.session.commit()
    return jsonify({"user": user_json(user, True)})


@api.post("/users/me/avatar")
@jwt_required()
def upload_avatar():
    upload = request.files.get("avatar")
    if not upload or not upload.filename:
        abort(400, description="Attach an image in the 'avatar' field")
    raw = upload.read()
    try:
        image = Image.open(BytesIO(raw))
        if image.width > 4096 or image.height > 4096 or image.width * image.height > 16000000:
            abort(400, description="Avatar images may not exceed 4096 pixels per side or 16 megapixels")
        image.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        abort(400, description="File must be a valid image")
    extension = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}.get(image.format)
    if not extension:
        abort(400, description="Supported image formats are JPEG, PNG, WebP, and GIF")
    filename = f"{uuid.uuid4().hex}.{extension}"
    folder = Path(current_app.instance_path) / "uploads" / "avatars"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_bytes(raw)
    user = current_user()
    user.avatar_url = url_for("api.avatar_media", filename=filename, _external=True)
    db.session.commit()
    return jsonify({"avatar_url": user.avatar_url}), 201


@api.get("/media/avatars/<path:filename>")
def avatar_media(filename):
    return send_from_directory(Path(current_app.instance_path) / "uploads" / "avatars", filename)


@api.patch("/users/me/settings")
@jwt_required()
def update_settings():
    user = current_user()
    data = body()
    settings = dict(user.settings or {})
    if "language" in data:
        if data["language"] not in ("ru", "en"):
            abort(400, description="Language must be 'ru' or 'en'")
        settings["language"] = data["language"]
    if "notifications" in data:
        settings["notifications"] = require_bool(data["notifications"], "notifications")
    if "profile_visibility" in data:
        if data["profile_visibility"] not in ("public", "private", "friends"):
            abort(400, description="Profile visibility must be public, friends, or private")
        settings["profile_visibility"] = data["profile_visibility"]
    user.settings = settings
    db.session.commit()
    return jsonify({"settings": settings})


@api.get("/users")
@jwt_required()
def search_users():
    q = (request.args.get("q") or "").strip()
    query = db.select(User)
    if q:
        query = query.where(User.username.ilike(f"%{q}%"))
    viewer_id = current_user().id
    friendship_exists = db.exists(db.select(Friendship.id).where(
        Friendship.status == "accepted",
        or_((Friendship.requester_id == viewer_id) & (Friendship.addressee_id == User.id),
            (Friendship.requester_id == User.id) & (Friendship.addressee_id == viewer_id)),
    ))
    visibility = User.settings["profile_visibility"].as_string()
    query = query.where(
        User.id != viewer_id,
        or_(visibility.is_(None), visibility == "public", (visibility == "friends") & friendship_exists),
    ).order_by(User.username)
    users, meta = pagination(query)
    return jsonify({"items": [user_json(user) for user in users], "pagination": meta})


@api.get("/users/me/friends")
@jwt_required()
def list_friends():
    user = current_user()
    rows = db.session.execute(db.select(Friendship).where(
        Friendship.status == "accepted",
        or_(Friendship.requester_id == user.id, Friendship.addressee_id == user.id),
    ).order_by(Friendship.created_at.desc())).scalars().all()
    friends = [user_or_404(row.addressee_id if row.requester_id == user.id else row.requester_id) for row in rows]
    q = (request.args.get("q") or "").casefold()
    if q:
        friends = [friend for friend in friends if q in friend.username.casefold()]
    return jsonify({"items": [user_json(friend) for friend in friends]})


@api.get("/users/me/friend-requests")
@jwt_required()
def list_friend_requests():
    user = current_user()
    requests = db.session.execute(db.select(Friendship).where(
        Friendship.addressee_id == user.id, Friendship.status == "pending"
    ).order_by(Friendship.created_at.desc())).scalars().all()
    return jsonify({"items": [{"id": item.id, "user": user_json(user_or_404(item.requester_id)),
                              "created_at": item.created_at.isoformat()} for item in requests]})


@api.post("/users/me/friends")
@jwt_required()
def send_friend_request():
    user = current_user()
    target_id = body().get("user_id")
    if isinstance(target_id, bool) or not isinstance(target_id, int) or target_id < 1:
        abort(400, description="user_id must be a positive integer")
    target = user_or_404(target_id)
    if target.id == user.id:
        abort(400, description="You cannot add yourself as a friend")
    existing = db.session.execute(db.select(Friendship).where(or_(
        (Friendship.requester_id == user.id) & (Friendship.addressee_id == target.id),
        (Friendship.requester_id == target.id) & (Friendship.addressee_id == user.id),
    ))).scalar_one_or_none()
    if existing:
        if existing.status == "accepted":
            abort(409, description="You are already friends")
        if existing.requester_id == target.id:
            existing.status = "accepted"
            db.session.commit()
            return jsonify({"status": "accepted"})
        abort(409, description="A friend request is already pending")
    db.session.add(Friendship(requester_id=user.id, addressee_id=target.id))
    db.session.commit()
    return jsonify({"status": "pending"}), 201


@api.patch("/users/me/friend-requests/<int:request_id>")
@jwt_required()
def answer_friend_request(request_id):
    item = db.session.get(Friendship, request_id) or abort(404, description="Friend request not found")
    if item.addressee_id != current_user().id or item.status != "pending":
        abort(403, description="This request cannot be changed")
    action = body().get("action")
    if action == "accept":
        item.status = "accepted"
        db.session.commit()
        return jsonify({"status": item.status})
    if action == "decline":
        db.session.delete(item)
        db.session.commit()
        return jsonify({"status": "declined"})
    abort(400, description="Action must be accept or decline")


@api.delete("/users/me/friends/<int:user_id>")
@jwt_required()
def remove_friend(user_id):
    user = current_user()
    item = db.session.execute(db.select(Friendship).where(
        Friendship.status == "accepted",
        or_(
            (Friendship.requester_id == user.id) & (Friendship.addressee_id == user_id),
            (Friendship.requester_id == user_id) & (Friendship.addressee_id == user.id),
        ),
    )).scalar_one_or_none()
    if not item:
        abort(404, description="Friendship not found")
    db.session.delete(item)
    db.session.commit()
    return "", 204


@api.get("/users/me/follows")
@jwt_required()
def list_follows():
    rows = db.session.execute(db.select(Follow).where(Follow.follower_id == current_user().id)).scalars().all()
    return jsonify({"items": [user_json(user_or_404(row.followed_id)) for row in rows]})


@api.post("/users/me/follows/<int:user_id>")
@jwt_required()
def follow_user(user_id):
    user = current_user()
    user_or_404(user_id)
    if user.id == user_id:
        abort(400, description="You cannot follow yourself")
    existing = db.session.execute(db.select(Follow).where(Follow.follower_id == user.id, Follow.followed_id == user_id)).scalar_one_or_none()
    if not existing:
        db.session.add(Follow(follower_id=user.id, followed_id=user_id))
        db.session.commit()
    return jsonify({"following": True}), 201


@api.delete("/users/me/follows/<int:user_id>")
@jwt_required()
def unfollow_user(user_id):
    row = db.session.execute(db.select(Follow).where(Follow.follower_id == current_user().id, Follow.followed_id == user_id)).scalar_one_or_none()
    if row:
        db.session.delete(row)
        db.session.commit()
    return "", 204


@api.get("/rooms")
def list_rooms():
    query = db.select(Room).where(Room.is_active.is_(True), Room.is_private.is_(False))
    q = (request.args.get("q") or "").strip()
    genre = (request.args.get("genre") or "").strip()
    if q:
        query = query.where(or_(Room.name.ilike(f"%{q}%"), Room.description.ilike(f"%{q}%")))
    if genre:
        query = query.where(Room.genre.ilike(genre))
    query = query.order_by(Room.created_at.desc())
    rooms, meta = pagination(query)
    return jsonify({"items": [room_json(room) for room in rooms], "pagination": meta, "genres": GENRES})


@api.get("/users/me/rooms")
@jwt_required()
def list_my_rooms():
    user = current_user()
    rooms = db.session.execute(db.select(Room).where(Room.owner_id == user.id).order_by(Room.created_at.desc())).scalars().all()
    return jsonify({"items": [room_json(room, user.id) for room in rooms]})


@api.get("/users/me/favorite-rooms")
@jwt_required()
def list_favorite_rooms():
    user = current_user()
    rooms = db.session.execute(db.select(Room).join(Room.favorited_by).where(User.id == user.id).order_by(Room.created_at.desc())).scalars().all()
    return jsonify({"items": [room_json(room, user.id) for room in rooms]})


@api.post("/rooms")
@jwt_required()
def create_room():
    user = current_user()
    data = body()
    room_count_before = db.session.query(func.count(Room.id)).filter(Room.owner_id == user.id).scalar() or 0
    name = str(data.get("name") or data.get("title") or "").strip()
    if not name or len(name) > 100:
        abort(400, description="Room name must contain 1 to 100 characters")
    room = Room(
        name=name, description=str(data.get("description") or "")[:500],
        genre=str(data.get("genre") or "")[:40] or None,
        cover_url=str(data.get("cover_url") or "")[:1024] or None,
        owner_id=user.id, invite_code=uuid.uuid4().hex[:12],
        is_private=require_bool(data["is_private"], "is_private") if "is_private" in data else False,
    )
    db.session.add(room)
    db.session.flush()
    db.session.add(RoomMembership(room_id=room.id, user_id=user.id, role="host"))
    db.session.add(PlaybackState(room_id=room.id))
    db.session.commit()
    return jsonify({"room": room_json(room, user.id), "tutorial_completed": user.tutorial_completed,
                    "start_tutorial": room_count_before == 0 and not user.tutorial_completed}), 201


@api.get("/rooms/<int:room_id>")
@jwt_required(optional=True)
def get_room(room_id):
    room = room_or_404(room_id)
    viewer_id = None
    try:
        identity = get_jwt_identity()
        viewer_id = int(identity) if identity else None
    except (TypeError, ValueError):
        pass
    active_member = db.session.execute(db.select(RoomMembership.id).where(
        RoomMembership.room_id == room.id, RoomMembership.user_id == (viewer_id or -1), RoomMembership.left_at.is_(None)
    )).scalar_one_or_none()
    if room.is_private and room.owner_id != viewer_id and not active_member:
        abort(404, description="Room not found")
    playback = room.playback
    now_playing = track_json(playback.current_track) if playback and playback.current_track else None
    return jsonify({"room": room_json(room, viewer_id), "now_playing": now_playing,
                    "playback": playback_json(playback) if playback else None})


@api.post("/rooms/<int:room_id>/join")
@jwt_required()
def join_room(room_id):
    room = room_or_404(room_id)
    user = current_user()
    if not room.is_active:
        abort(409, description="Room has ended")
    existing = membership(room.id, user.id)
    if room.is_private and room.owner_id != user.id and not (body().get("invite_code") == room.invite_code or existing):
        abort(403, description="A valid room invite code is required")
    if existing:
        existing.left_at = None
        existing.joined_at = utcnow()
    else:
        db.session.add(RoomMembership(room_id=room.id, user_id=user.id))
    db.session.commit()
    return jsonify({"room": room_json(room, user.id), "user": user_json(user)})


@api.post("/rooms/<int:room_id>/leave")
@jwt_required()
def leave_room(room_id):
    room = room_or_404(room_id)
    user = current_user()
    item = membership(room.id, user.id)
    was_active = bool(item and item.left_at is None)
    if was_active:
        playback = db.session.get(PlaybackState, room.id)
        if playback and playback.current_track_id:
            db.session.add(ListeningHistory(user_id=user.id, room_id=room.id,
                                            track_id=playback.current_track_id,
                                            listened_seconds=int(playback.position_seconds)))
        item.left_at = utcnow()
    db.session.commit()
    if was_active:
        from .extensions import socketio
        from .realtime import leave_user_room_sockets
        leave_user_room_sockets(user.id, room.id)
        socketio.emit("room:participant_left", {"room_id": room.id, "user": user_json(user)}, to=f"room:{room.id}")
    return jsonify({"left": True, "room_id": room.id, "listener_count": active_listener_count(room.id)})


@api.patch("/rooms/<int:room_id>")
@jwt_required()
def update_room(room_id):
    room = room_or_404(room_id)
    require_owner(room)
    data = body()
    closing_members = []
    for key, limit in (("name", 100), ("description", 500), ("genre", 40), ("cover_url", 1024)):
        if key in data:
            value = str(data[key] or "").strip()
            if key == "name" and not value:
                abort(400, description="Room name cannot be empty")
            setattr(room, key, value[:limit] or None if key in ("genre", "cover_url") else value[:limit])
    if "is_private" in data:
        room.is_private = require_bool(data["is_private"], "is_private")
    if "close" in data and require_bool(data["close"], "close"):
        if room.is_active:
            room.is_active = False
            room.ended_at = utcnow()
            closing_members = db.session.execute(db.select(RoomMembership).where(
                RoomMembership.room_id == room.id, RoomMembership.left_at.is_(None),
            )).scalars().all()
            pending_invites = db.session.execute(db.select(RoomInvite).where(
                RoomInvite.room_id == room.id, RoomInvite.status == "pending",
            )).scalars().all()
            for invite in pending_invites:
                invite.status = "expired"
            state = db.session.get(PlaybackState, room.id)
            for member in closing_members:
                if state and state.current_track_id:
                    db.session.add(ListeningHistory(
                        user_id=member.user_id, room_id=room.id, track_id=state.current_track_id,
                        listened_seconds=int(state.position_seconds),
                    ))
                member.left_at = room.ended_at
    db.session.commit()
    if closing_members:
        from .extensions import socketio
        from .realtime import leave_room_sockets
        socketio.emit("room:closed", {"room_id": room.id, "ended_at": room.ended_at.isoformat()}, to=f"room:{room.id}")
        leave_room_sockets(room.id)
    return jsonify({"room": room_json(room, current_user().id)})


@api.patch("/rooms/<int:room_id>/host")
@jwt_required()
def transfer_room_host(room_id):
    room = room_or_404(room_id)
    require_owner(room)
    if not room.is_active:
        abort(409, description="Room has ended")
    target_id = body().get("user_id")
    if isinstance(target_id, bool) or not isinstance(target_id, int) or target_id < 1:
        abort(400, description="user_id must be a positive integer")
    target = user_or_404(target_id)
    member = membership(room.id, target.id)
    if not member or member.left_at is not None:
        abort(400, description="The new host must be in the room")
    old_member = membership(room.id, room.owner_id)
    if old_member:
        old_member.role = "listener"
    member.role = "host"
    room.owner_id = target.id
    db.session.commit()
    return jsonify({"room": room_json(room, current_user().id)})


@api.post("/rooms/<int:room_id>/favorite")
@jwt_required()
def toggle_room_favorite(room_id):
    room = room_or_404(room_id)
    user = current_user()
    if room.is_private and room.owner_id != user.id:
        member = membership(room.id, user.id)
        if not member or member.left_at is not None:
            abort(404, description="Room not found")
    if room in user.favorite_rooms:
        user.favorite_rooms.remove(room)
        is_favorite = False
    else:
        user.favorite_rooms.append(room)
        is_favorite = True
    db.session.commit()
    return jsonify({"is_favorite": is_favorite})


@api.get("/rooms/<int:room_id>/participants")
@jwt_required(optional=True)
def room_participants(room_id):
    ensure_room_access(room_or_404(room_id))
    rows = db.session.execute(db.select(RoomMembership).where(
        RoomMembership.room_id == room_id, RoomMembership.left_at.is_(None)
    ).order_by(RoomMembership.joined_at)).scalars().all()
    return jsonify({"items": [{"user": user_json(item.user), "role": item.role, "joined_at": item.joined_at.isoformat()} for item in rows]})


@api.post("/rooms/<int:room_id>/invites")
@jwt_required()
def invite_friend_to_room(room_id):
    room = room_or_404(room_id)
    if not room.is_active:
        abort(409, description="Room has ended")
    user = current_user()
    target_id = body().get("user_id")
    if isinstance(target_id, bool) or not isinstance(target_id, int) or target_id < 1:
        abort(400, description="user_id must be a positive integer")
    target = user_or_404(target_id)
    require_friend(target.id)
    member = membership(room.id, user.id)
    if room.owner_id != user.id and (not member or member.left_at is not None):
        abort(403, description="Join the room before inviting friends")
    invite = db.session.execute(db.select(RoomInvite).where(
        RoomInvite.room_id == room.id, RoomInvite.invited_user_id == target.id
    )).scalar_one_or_none()
    if not invite:
        invite = RoomInvite(room_id=room.id, inviter_id=user.id, invited_user_id=target.id)
        db.session.add(invite)
    else:
        invite.status = "pending"
        invite.inviter_id = user.id
    db.session.commit()
    from .extensions import socketio
    socketio.emit("room:invite", {"id": invite.id, "room": room_json(room), "inviter": user_json(user)}, to=f"user:{target.id}")
    return jsonify({"id": invite.id, "status": invite.status}), 201


@api.get("/users/me/room-invites")
@jwt_required()
def list_room_invites():
    rows = db.session.execute(db.select(RoomInvite).where(
        RoomInvite.invited_user_id == current_user().id, RoomInvite.status == "pending"
    ).order_by(RoomInvite.created_at.desc())).scalars().all()
    return jsonify({"items": [{"id": row.id, "room": room_json(room_or_404(row.room_id)),
                              "inviter": user_json(user_or_404(row.inviter_id)), "created_at": row.created_at.isoformat()} for row in rows]})


@api.patch("/users/me/room-invites/<int:invite_id>")
@jwt_required()
def answer_room_invite(invite_id):
    invite = db.session.get(RoomInvite, invite_id) or abort(404, description="Invite not found")
    if invite.invited_user_id != current_user().id:
        abort(403, description="This invite belongs to another user")
    if invite.status != "pending":
        abort(409, description="This invite is no longer pending")
    action = body().get("action")
    if action not in ("accept", "decline"):
        abort(400, description="Action must be accept or decline")
    invite.status = "accepted" if action == "accept" else "declined"
    if action == "accept":
        room = room_or_404(invite.room_id)
        if not room.is_active:
            invite.status = "expired"
            db.session.commit()
            abort(409, description="Room has ended")
        item = membership(invite.room_id, current_user().id)
        if not item:
            db.session.add(RoomMembership(room_id=invite.room_id, user_id=current_user().id))
        elif item.left_at:
            item.left_at = None
            item.joined_at = utcnow()
    db.session.commit()
    return jsonify({"status": invite.status, "room_id": invite.room_id})


def playback_json(state):
    return {
        "room_id": state.room_id, "current_track_id": state.current_track_id,
        "position_seconds": state.position_seconds, "is_playing": state.is_playing,
        "is_shuffled": state.is_shuffled, "repeat_mode": state.repeat_mode,
        "updated_at": state.updated_at.isoformat(),
    }


@api.get("/rooms/<int:room_id>/queue")
@jwt_required(optional=True)
def get_queue(room_id):
    ensure_room_access(room_or_404(room_id))
    rows = db.session.execute(db.select(QueueItem).where(QueueItem.room_id == room_id).order_by(QueueItem.position, QueueItem.id)).scalars().all()
    return jsonify({"items": [{"id": row.id, "position": row.position, "track": track_json(row.track),
                              "added_by": user_json(row.added_by) if row.added_by else None,
                              "created_at": row.created_at.isoformat()} for row in rows]})


@api.post("/rooms/<int:room_id>/queue")
@jwt_required()
def add_to_queue(room_id):
    room = room_or_404(room_id)
    if not room.is_active:
        abort(409, description="Room has ended")
    user = current_user()
    member = membership(room.id, user.id)
    if not member or member.left_at is not None:
        abort(403, description="Join the room before adding tracks")
    track_id = body().get("track_id")
    if isinstance(track_id, bool) or not isinstance(track_id, int) or track_id < 1:
        abort(400, description="track_id must be a positive integer")
    track = track_or_404(track_id)
    position = db.session.query(func.coalesce(func.max(QueueItem.position), 0)).filter(QueueItem.room_id == room.id).scalar() + 1
    item = QueueItem(room_id=room.id, track_id=track.id, added_by_id=user.id, position=position)
    db.session.add(item)
    db.session.commit()
    result = {"id": item.id, "position": item.position, "track": track_json(track), "added_by": user_json(user)}
    from .extensions import socketio
    socketio.emit("queue:updated", {"room_id": room.id, "action": "added", "item": result}, to=f"room:{room.id}")
    return jsonify(result), 201


@api.patch("/rooms/<int:room_id>/queue/<int:item_id>")
@jwt_required()
def move_queue_item(room_id, item_id):
    room = room_or_404(room_id)
    if not room.is_active:
        abort(409, description="Room has ended")
    item = db.session.get(QueueItem, item_id) or abort(404, description="Queue item not found")
    if item.room_id != room.id:
        abort(404, description="Queue item not found")
    require_owner(room)
    position = body().get("position")
    if type(position) is not int or position < 1:
        abort(400, description="position must be a positive integer")
    items = db.session.execute(db.select(QueueItem).where(QueueItem.room_id == room.id).order_by(QueueItem.position, QueueItem.id)).scalars().all()
    items.remove(item)
    items.insert(min(position - 1, len(items)), item)
    for index, row in enumerate(items, 1):
        row.position = index
    db.session.commit()
    from .extensions import socketio
    socketio.emit("queue:updated", {"room_id": room.id, "action": "reordered"}, to=f"room:{room.id}")
    return jsonify({"items": [{"id": row.id, "position": row.position, "track": track_json(row.track)} for row in items]})


@api.delete("/rooms/<int:room_id>/queue/<int:item_id>")
@jwt_required()
def remove_queue_item(room_id, item_id):
    room = room_or_404(room_id)
    if not room.is_active:
        abort(409, description="Room has ended")
    item = db.session.get(QueueItem, item_id) or abort(404, description="Queue item not found")
    if item.room_id != room.id:
        abort(404, description="Queue item not found")
    if item.added_by_id != current_user().id and room.owner_id != current_user().id:
        abort(403, description="Only the person who added this track or the host can remove it")
    item_id_value = item.id
    db.session.delete(item)
    db.session.commit()
    from .extensions import socketio
    socketio.emit("queue:updated", {"room_id": room.id, "action": "removed", "item_id": item_id_value},
                  to=f"room:{room.id}")
    return "", 204


@api.get("/rooms/<int:room_id>/playback")
@jwt_required(optional=True)
def get_playback(room_id):
    ensure_room_access(room_or_404(room_id))
    state = db.session.get(PlaybackState, room_id)
    if not state:
        abort(404, description="Playback state not found")
    return jsonify({"playback": playback_json(state), "track": track_json(state.current_track) if state.current_track else None})


@api.put("/rooms/<int:room_id>/playback")
@jwt_required()
def update_playback(room_id):
    room = room_or_404(room_id)
    require_owner(room)
    if not room.is_active:
        abort(409, description="Room has ended")
    state = db.session.get(PlaybackState, room_id)
    data = body()
    if "current_track_id" in data:
        track_id = data["current_track_id"]
        if track_id is not None and (isinstance(track_id, bool) or not isinstance(track_id, int) or track_id < 1):
            abort(400, description="current_track_id must be a positive integer or null")
        next_track_id = track_or_404(track_id).id if track_id is not None else None
        if state.current_track_id and state.current_track_id != next_track_id:
            db.session.add(RoomPlaybackHistory(room_id=room.id, track_id=state.current_track_id))
            active_user_ids = db.session.execute(db.select(RoomMembership.user_id).where(
                RoomMembership.room_id == room.id, RoomMembership.left_at.is_(None)
            )).scalars().all()
            for user_id in active_user_ids:
                db.session.add(ListeningHistory(user_id=user_id, room_id=room.id,
                                                track_id=state.current_track_id,
                                                listened_seconds=int(state.position_seconds)))
        state.current_track_id = next_track_id
    if "position_seconds" in data:
        raw_position = data["position_seconds"]
        if isinstance(raw_position, bool) or not isinstance(raw_position, (int, float)):
            abort(400, description="position_seconds must be a number")
        position = float(raw_position)
        if not math.isfinite(position) or position < 0 or position > 86400:
            abort(400, description="position_seconds must be between 0 and 86400")
        state.position_seconds = position
    if "is_playing" in data:
        state.is_playing = require_bool(data["is_playing"], "is_playing")
    if "is_shuffled" in data:
        state.is_shuffled = require_bool(data["is_shuffled"], "is_shuffled")
    if "repeat_mode" in data:
        if data["repeat_mode"] not in ("off", "one", "all"):
            abort(400, description="repeat_mode must be off, one, or all")
        state.repeat_mode = data["repeat_mode"]
    db.session.commit()
    result = {"playback": playback_json(state), "track": track_json(state.current_track) if state.current_track else None}
    from .extensions import socketio
    socketio.emit("playback:updated", {"room_id": room.id, **result}, to=f"room:{room.id}")
    return jsonify(result)


@api.post("/rooms/<int:room_id>/next")
@jwt_required()
def next_track(room_id):
    room = room_or_404(room_id)
    require_owner(room)
    if not room.is_active:
        abort(409, description="Room has ended")
    state = db.session.get(PlaybackState, room.id)
    if state.current_track_id:
        db.session.add(RoomPlaybackHistory(room_id=room.id, track_id=state.current_track_id))
        active_members = db.session.execute(db.select(RoomMembership.user_id).where(
            RoomMembership.room_id == room.id, RoomMembership.left_at.is_(None)
        )).scalars().all()
        for user_id in active_members:
            db.session.add(ListeningHistory(user_id=user_id, room_id=room.id, track_id=state.current_track_id,
                                            listened_seconds=int(state.position_seconds)))
    item = db.session.execute(db.select(QueueItem).where(QueueItem.room_id == room.id).order_by(QueueItem.position, QueueItem.id).limit(1)).scalar_one_or_none()
    consumed_item_id = item.id if item else None
    if item:
        state.current_track_id = item.track_id
        db.session.delete(item)
        remaining = db.session.execute(db.select(QueueItem).where(QueueItem.room_id == room.id).order_by(QueueItem.position)).scalars().all()
        for index, row in enumerate(remaining, 1):
            row.position = index
        state.position_seconds = 0
        state.is_playing = True
    else:
        state.current_track_id = None
        state.position_seconds = 0
        state.is_playing = False
    db.session.commit()
    result = {"playback": playback_json(state), "track": track_json(state.current_track) if state.current_track else None}
    from .extensions import socketio
    socketio.emit("playback:updated", {"room_id": room.id, **result}, to=f"room:{room.id}")
    if consumed_item_id is not None:
        socketio.emit("queue:updated", {"room_id": room.id, "action": "consumed", "item_id": consumed_item_id},
                      to=f"room:{room.id}")
    return jsonify(result)


@api.post("/rooms/<int:room_id>/previous")
@jwt_required()
def previous_track(room_id):
    room = room_or_404(room_id)
    require_owner(room)
    if not room.is_active:
        abort(409, description="Room has ended")
    state = db.session.get(PlaybackState, room.id)
    previous = db.session.execute(db.select(RoomPlaybackHistory).where(
        RoomPlaybackHistory.room_id == room.id
    ).order_by(RoomPlaybackHistory.played_at.desc(), RoomPlaybackHistory.id.desc()).limit(1)).scalar_one_or_none()
    if not previous:
        return jsonify({"playback": playback_json(state), "track": track_json(state.current_track) if state.current_track else None})
    state.current_track_id = previous.track_id
    state.position_seconds = 0
    state.is_playing = True
    db.session.delete(previous)
    db.session.commit()
    result = {"playback": playback_json(state), "track": track_json(state.current_track) if state.current_track else None}
    from .extensions import socketio
    socketio.emit("playback:updated", {"room_id": room.id, **result}, to=f"room:{room.id}")
    return jsonify(result)


@api.get("/rooms/<int:room_id>/messages")
@jwt_required(optional=True)
def get_room_messages(room_id):
    ensure_room_access(room_or_404(room_id))
    query = db.select(ChatMessage).where(ChatMessage.room_id == room_id).order_by(ChatMessage.created_at.desc()).limit(100)
    items = db.session.execute(query).scalars().all()
    items.reverse()
    return jsonify({"items": [message_json(item) for item in items]})


@api.post("/rooms/<int:room_id>/messages")
@jwt_required()
def post_room_message(room_id):
    room = room_or_404(room_id)
    if not room.is_active:
        abort(409, description="Room has ended")
    user = current_user()
    text = str(body().get("body") or "").strip()
    if not text or len(text) > 2000:
        abort(400, description="Message must contain 1 to 2000 characters")
    member = membership(room.id, user.id)
    if not member or member.left_at is not None:
        abort(403, description="Join the room before chatting")
    message = ChatMessage(room_id=room.id, user_id=user.id, body=text)
    db.session.add(message)
    db.session.commit()
    result = message_json(message)
    from .extensions import socketio
    socketio.emit("room:message", {"room_id": room.id, **result}, to=f"room:{room.id}")
    return jsonify(result), 201


@api.post("/rooms/<int:room_id>/ratings")
@jwt_required()
def rate_room(room_id):
    room = room_or_404(room_id)
    user = current_user()
    score = body().get("score")
    if type(score) is not int or not 1 <= score <= 10:
        abort(400, description="score must be an integer from 1 to 10")
    member = membership(room.id, user.id)
    if room.owner_id == user.id or not member or member.left_at is None:
        abort(403, description="Only former listeners can rate this room")
    rating = db.session.execute(db.select(RoomRating).where(RoomRating.room_id == room.id, RoomRating.user_id == user.id)).scalar_one_or_none()
    if rating:
        rating.score = score
    else:
        rating = RoomRating(room_id=room.id, user_id=user.id, score=score)
        db.session.add(rating)
    db.session.commit()
    return jsonify({"id": rating.id, "score": rating.score})


@api.get("/rooms/<int:room_id>/ratings")
@jwt_required(optional=True)
def get_room_ratings(room_id):
    room = room_or_404(room_id)
    ensure_room_access(room)
    average = db.session.query(func.avg(RoomRating.score)).filter(RoomRating.room_id == room.id).scalar()
    count = db.session.query(func.count(RoomRating.id)).filter(RoomRating.room_id == room.id).scalar()
    return jsonify({"average_score": round(float(average), 2) if average is not None else None,
                    "rating_count": count or 0})


@api.get("/users/me/room-ratings")
@jwt_required()
def my_room_ratings():
    user = current_user()
    rows = db.session.execute(db.select(RoomRating).where(RoomRating.user_id == user.id).order_by(RoomRating.created_at.desc())).scalars().all()
    return jsonify({"items": [{"room": room_json(room_or_404(row.room_id), user.id), "score": row.score,
                              "created_at": row.created_at.isoformat()} for row in rows]})


@api.get("/users/me/rooms/ratings")
@jwt_required()
def my_room_rating_averages():
    user = current_user()
    rooms = db.session.execute(db.select(Room).where(Room.owner_id == user.id).order_by(Room.created_at.desc())).scalars().all()
    result = []
    for room in rooms:
        average = db.session.query(func.avg(RoomRating.score)).filter(RoomRating.room_id == room.id).scalar()
        result.append({"room": room_json(room, user.id), "average_score": round(float(average), 2) if average is not None else None,
                       "rating_count": db.session.query(func.count(RoomRating.id)).filter(RoomRating.room_id == room.id).scalar()})
    return jsonify({"items": result})


@api.get("/tracks")
def search_tracks():
    query = db.select(Track)
    q = (request.args.get("q") or "").strip()
    genre = (request.args.get("genre") or "").strip()
    if q:
        query = query.where(or_(Track.title.ilike(f"%{q}%"), Track.artist.ilike(f"%{q}%"), Track.album.ilike(f"%{q}%")))
    if genre:
        query = query.where(Track.genre.ilike(genre))
    query = query.order_by(Track.artist, Track.title)
    tracks, meta = pagination(query)
    return jsonify({"items": [track_json(track) for track in tracks], "pagination": meta})


@api.get("/tracks/recommendations")
@jwt_required()
def track_recommendations():
    user_id = current_user().id
    preferred_genres = db.session.execute(db.select(Track.genre).join(TrackPreference).where(
        TrackPreference.user_id == user_id, TrackPreference.value == "like", Track.genre.is_not(None)
    )).scalars().all()
    disliked_ids = db.session.execute(db.select(TrackPreference.track_id).where(
        TrackPreference.user_id == user_id, TrackPreference.value == "dislike"
    )).scalars().all()
    query = db.select(Track).where(~Track.id.in_(disliked_ids))
    if preferred_genres:
        query = query.order_by(Track.genre.in_(set(preferred_genres)).desc(), Track.artist, Track.title)
    else:
        query = query.order_by(Track.created_at.desc())
    tracks = db.session.execute(query.limit(30)).scalars().all()
    return jsonify({"items": [track_json(track) for track in tracks]})


@api.post("/tracks/import")
@jwt_required()
def import_track_metadata():
    data = body()
    title = str(data.get("title") or "").strip()
    artist = str(data.get("artist") or "").strip()
    if not title or not artist:
        abort(400, description="Track title and artist are required")
    provider = str(data.get("provider") or "local")[:40]
    provider_track_id = str(data.get("provider_track_id") or "")[:255] or None
    track = None
    if provider_track_id:
        track = db.session.execute(db.select(Track).where(
            Track.provider == provider, Track.provider_track_id == provider_track_id
        )).scalar_one_or_none()
    if not track:
        duration_seconds = data.get("duration_seconds", 0)
        if type(duration_seconds) is not int:
            abort(400, description="duration_seconds must be a non-negative integer")
        if duration_seconds < 0 or duration_seconds > 86400:
            abort(400, description="duration_seconds must be between 0 and 86400")
        track = Track(provider=provider, provider_track_id=provider_track_id, title=title, artist=artist,
                      album=str(data.get("album") or "")[:200] or None,
                      genre=str(data.get("genre") or "")[:60] or None,
                      duration_seconds=duration_seconds,
                      artwork_url=safe_http_url(data.get("artwork_url")),
                      external_url=safe_http_url(data.get("external_url")))
        db.session.add(track)
        db.session.commit()
    return jsonify({"track": track_json(track)}), 201


@api.post("/tracks/<int:track_id>/preference")
@jwt_required()
def set_track_preference(track_id):
    track = track_or_404(track_id)
    user = current_user()
    value = body().get("value")
    if value not in ("like", "dislike", "none"):
        abort(400, description="value must be like, dislike, or none")
    row = db.session.execute(db.select(TrackPreference).where(
        TrackPreference.user_id == user.id, TrackPreference.track_id == track.id
    )).scalar_one_or_none()
    if value == "none":
        if row:
            db.session.delete(row)
    elif row:
        row.value = value
    else:
        db.session.add(TrackPreference(user_id=user.id, track_id=track.id, value=value))
    db.session.commit()
    return jsonify({"track_id": track.id, "value": value})


@api.get("/users/me/liked-tracks")
@jwt_required()
def liked_tracks():
    rows = db.session.execute(db.select(TrackPreference).where(
        TrackPreference.user_id == current_user().id, TrackPreference.value == "like"
    ).order_by(TrackPreference.created_at.desc())).scalars().all()
    return jsonify({"items": [track_json(row.track) for row in rows]})


@api.get("/users/me/disliked-tracks")
@jwt_required()
def disliked_tracks():
    rows = db.session.execute(db.select(TrackPreference).where(
        TrackPreference.user_id == current_user().id, TrackPreference.value == "dislike"
    ).order_by(TrackPreference.created_at.desc())).scalars().all()
    return jsonify({"items": [track_json(row.track) for row in rows]})


@api.post("/tracks/<int:track_id>/ratings")
@jwt_required()
def rate_track(track_id):
    track_or_404(track_id)
    user = current_user()
    score = body().get("score")
    if type(score) is not int or not 1 <= score <= 10:
        abort(400, description="score must be an integer from 1 to 10")
    row = db.session.execute(db.select(TrackRating).where(TrackRating.user_id == user.id, TrackRating.track_id == track_id)).scalar_one_or_none()
    if row:
        row.score = score
    else:
        row = TrackRating(user_id=user.id, track_id=track_id, score=score)
        db.session.add(row)
    db.session.commit()
    return jsonify({"track_id": track_id, "score": row.score})


@api.get("/users/me/track-ratings")
@jwt_required()
def my_track_ratings():
    rows = db.session.execute(db.select(TrackRating).where(
        TrackRating.user_id == current_user().id
    ).order_by(TrackRating.created_at.desc())).scalars().all()
    return jsonify({"items": [{"track": track_json(track_or_404(row.track_id)), "score": row.score,
                              "created_at": row.created_at.isoformat()} for row in rows]})


@api.get("/users/me/favorite-artists")
@jwt_required()
def list_favorite_artists():
    rows = db.session.execute(db.select(FavoriteArtist).where(FavoriteArtist.user_id == current_user().id).order_by(FavoriteArtist.artist)).scalars().all()
    return jsonify({"items": [{"id": row.id, "artist": row.artist} for row in rows]})


@api.post("/users/me/favorite-artists")
@jwt_required()
def add_favorite_artist():
    artist = str(body().get("artist") or "").strip()
    if not artist or len(artist) > 200:
        abort(400, description="Artist name must contain 1 to 200 characters")
    row = db.session.execute(db.select(FavoriteArtist).where(
        FavoriteArtist.user_id == current_user().id, FavoriteArtist.artist.ilike(artist)
    )).scalar_one_or_none()
    if not row:
        row = FavoriteArtist(user_id=current_user().id, artist=artist)
        db.session.add(row)
        db.session.commit()
    return jsonify({"id": row.id, "artist": row.artist}), 201


@api.delete("/users/me/favorite-artists/<int:artist_id>")
@jwt_required()
def remove_favorite_artist(artist_id):
    row = db.session.get(FavoriteArtist, artist_id)
    if not row or row.user_id != current_user().id:
        abort(404, description="Favorite artist not found")
    db.session.delete(row)
    db.session.commit()
    return "", 204


@api.get("/users/me/playlists")
@jwt_required()
def list_playlists():
    rows = db.session.execute(db.select(Playlist).where(Playlist.user_id == current_user().id).order_by(Playlist.created_at.desc())).scalars().all()
    return jsonify({"items": [playlist_json(row) for row in rows]})


@api.post("/users/me/playlists")
@jwt_required()
def create_playlist():
    data = body()
    name = str(data.get("name") or "").strip()
    if not name or len(name) > 100:
        abort(400, description="Playlist name must contain 1 to 100 characters")
    playlist = Playlist(user_id=current_user().id, name=name, description=str(data.get("description") or "")[:500],
                        cover_url=str(data.get("cover_url") or "")[:1024] or None,
                        is_public=require_bool(data["is_public"], "is_public") if "is_public" in data else True)
    db.session.add(playlist)
    db.session.commit()
    return jsonify({"playlist": playlist_json(playlist)}), 201


@api.get("/playlists/<int:playlist_id>")
@jwt_required(optional=True)
def get_playlist(playlist_id):
    playlist = db.session.get(Playlist, playlist_id) or abort(404, description="Playlist not found")
    viewer_id = None
    try:
        identity = get_jwt_identity()
        viewer_id = int(identity) if identity else None
    except (TypeError, ValueError):
        pass
    if not playlist.is_public and playlist.user_id != viewer_id:
        abort(404, description="Playlist not found")
    return jsonify({"playlist": playlist_json(playlist, include_tracks=True)})


@api.patch("/playlists/<int:playlist_id>")
@jwt_required()
def update_playlist(playlist_id):
    playlist = db.session.get(Playlist, playlist_id) or abort(404, description="Playlist not found")
    if playlist.user_id != current_user().id:
        abort(403, description="Only the owner can edit this playlist")
    data = body()
    for key, limit in (("name", 100), ("description", 500), ("cover_url", 1024)):
        if key in data:
            setattr(playlist, key, str(data[key] or "").strip()[:limit])
    if "is_public" in data:
        playlist.is_public = require_bool(data["is_public"], "is_public")
    db.session.commit()
    return jsonify({"playlist": playlist_json(playlist)})


@api.delete("/playlists/<int:playlist_id>")
@jwt_required()
def delete_playlist(playlist_id):
    playlist = db.session.get(Playlist, playlist_id) or abort(404, description="Playlist not found")
    if playlist.user_id != current_user().id:
        abort(403, description="Only the owner can delete this playlist")
    db.session.delete(playlist)
    db.session.commit()
    return "", 204


@api.post("/playlists/<int:playlist_id>/tracks")
@jwt_required()
def add_playlist_track(playlist_id):
    playlist = db.session.get(Playlist, playlist_id) or abort(404, description="Playlist not found")
    if playlist.user_id != current_user().id:
        abort(403, description="Only the owner can edit this playlist")
    track_id = body().get("track_id")
    if isinstance(track_id, bool) or not isinstance(track_id, int) or track_id < 1:
        abort(400, description="track_id must be a positive integer")
    track = track_or_404(track_id)
    existing = db.session.execute(db.select(PlaylistTrack).where(
        PlaylistTrack.playlist_id == playlist.id, PlaylistTrack.track_id == track.id
    )).scalar_one_or_none()
    if existing:
        return jsonify({"playlist": playlist_json(playlist, True)})
    row = PlaylistTrack(playlist_id=playlist.id, track_id=track.id, position=len(playlist.tracks))
    db.session.add(row)
    db.session.commit()
    return jsonify({"playlist": playlist_json(playlist, True)}), 201


@api.delete("/playlists/<int:playlist_id>/tracks/<int:track_id>")
@jwt_required()
def remove_playlist_track(playlist_id, track_id):
    playlist = db.session.get(Playlist, playlist_id) or abort(404, description="Playlist not found")
    if playlist.user_id != current_user().id:
        abort(403, description="Only the owner can edit this playlist")
    row = db.session.execute(db.select(PlaylistTrack).where(
        PlaylistTrack.playlist_id == playlist.id, PlaylistTrack.track_id == track_id
    )).scalar_one_or_none()
    if row:
        db.session.delete(row)
        db.session.commit()
    return "", 204


@api.get("/users/me/history")
@jwt_required()
def listening_history():
    query = db.select(ListeningHistory).where(ListeningHistory.user_id == current_user().id).order_by(ListeningHistory.played_at.desc())
    rows, meta = pagination(query)
    return jsonify({"items": [{"id": row.id, "track": track_json(row.track) if row.track else None,
                              "room": {"id": row.room.id, "name": row.room.name} if row.room else None,
                              "listened_seconds": row.listened_seconds, "played_at": row.played_at.isoformat()} for row in rows],
                    "pagination": meta})


@api.get("/users/me/integrations")
@jwt_required()
def list_integrations():
    rows = db.session.execute(db.select(ConnectedAccount).where(ConnectedAccount.user_id == current_user().id)).scalars().all()
    return jsonify({"items": [{"provider": row.provider, "provider_user_id": row.provider_user_id,
                              "connected_at": row.created_at.isoformat()} for row in rows]})


def token_cipher():
    secret = (current_app.config.get("TOKEN_ENCRYPTION_KEY") or current_app.config["SECRET_KEY"]).encode("utf-8")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())
    return Fernet(key)


def _account_access_token(account, adapter):
    try:
        access_token = token_cipher().decrypt(account.access_token_encrypted.encode()).decode()
    except Exception as exc:
        raise ProviderError("Не удалось расшифровать сохранённый токен. Подключи сервис заново.", 409) from exc

    if account.expires_at:
        expires_at = account.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= utcnow() + timedelta(seconds=45):
            refresh_token = None
            if account.refresh_token_encrypted:
                try:
                    refresh_token = token_cipher().decrypt(account.refresh_token_encrypted.encode()).decode()
                except Exception:
                    refresh_token = None
            refreshed = adapter.refresh_token(refresh_token) if refresh_token else None
            if not refreshed or not refreshed.get("access_token"):
                raise ProviderError("Токен сервиса истёк. Подключи музыкальный сервис заново.", 409)
            access_token = refreshed["access_token"]
            account.access_token_encrypted = token_cipher().encrypt(access_token.encode()).decode()
            if refreshed.get("refresh_token"):
                account.refresh_token_encrypted = token_cipher().encrypt(refreshed["refresh_token"].encode()).decode()
            elif account.provider == "soundcloud":
                # SoundCloud refresh tokens are single-use; do not retry an old one.
                account.refresh_token_encrypted = None
            if refreshed.get("expires_in") is not None:
                try:
                    expiry_seconds = int(refreshed["expires_in"])
                except (TypeError, ValueError) as exc:
                    raise ProviderError("Провайдер вернул некорректный срок токена.", 502) from exc
                if expiry_seconds <= 0 or expiry_seconds > 31536000:
                    raise ProviderError("Провайдер вернул некорректный срок токена.", 502)
                account.expires_at = utcnow() + timedelta(seconds=expiry_seconds)
            db.session.commit()
    return access_token


@api.post("/users/me/integrations/<string:provider>/token")
@jwt_required()
def connect_music_token(provider):
    provider = provider.lower()
    if not re.fullmatch(r"[a-z0-9_-]{2,40}", provider):
        abort(400, description="Provider must be a short service identifier")
    try:
        adapter = get_provider(provider)
    except ProviderError as error:
        abort(error.status_code, description=error.message)
    user = current_user()
    data = body()
    access_token = str(data.get("access_token") or "").strip()
    refresh_token = str(data.get("refresh_token") or "").strip()
    if len(access_token) < 8 or len(access_token) > 8000:
        abort(400, description="access_token must contain 8 to 8000 characters")
    if len(refresh_token) > 8000:
        abort(400, description="refresh_token is too long")
    try:
        provider_user_id = adapter.validate_token(access_token)
    except ProviderError as error:
        abort(error.status_code, description=error.message)
    account = db.session.execute(db.select(ConnectedAccount).where(
        ConnectedAccount.user_id == user.id, ConnectedAccount.provider == provider
    )).scalar_one_or_none()
    if not account:
        account = ConnectedAccount(user_id=user.id, provider=provider)
        db.session.add(account)
    account.provider_user_id = provider_user_id
    account.access_token_encrypted = token_cipher().encrypt(access_token.encode()).decode()
    account.refresh_token_encrypted = token_cipher().encrypt(refresh_token.encode()).decode() if refresh_token else None
    # Scope strings supplied by a browser are not authoritative. The provider
    # rejects missing permissions when validating or listing playlists.
    account.scopes = ""
    expires_in = data.get("expires_in")
    if expires_in is not None:
        if type(expires_in) is not int or expires_in <= 0 or expires_in > 31536000:
            abort(400, description="expires_in must be an integer from 1 to 31536000")
        account.expires_at = utcnow() + timedelta(seconds=expires_in)
    else:
        account.expires_at = None
    db.session.commit()
    return jsonify({"connected": True, "provider": account.provider,
                    "provider_user_id": account.provider_user_id,
                    "supports_playlist_import": True}), 201


@api.get("/users/me/integrations/<string:provider>/playlists")
@jwt_required()
def list_imported_service_playlists(provider):
    provider = provider.lower()
    account = db.session.execute(db.select(ConnectedAccount).where(
        ConnectedAccount.user_id == current_user().id, ConnectedAccount.provider == provider
    )).scalar_one_or_none()
    if not account:
        abort(409, description="Сначала подключи и проверь токен музыкального сервиса")
    try:
        adapter = get_provider(provider)
        access_token = _account_access_token(account, adapter)
        page = adapter.list_playlists(
            access_token, offset=request.args.get("offset", 0, type=int),
            limit=request.args.get("limit", 50, type=int),
            cursor=request.args.get("cursor"),
        )
    except ProviderError as error:
        abort(error.status_code, description=error.message)
    rows = db.session.execute(db.select(Playlist).where(
        Playlist.user_id == current_user().id, Playlist.source_provider == provider
    )).scalars().all()
    imported_ids = {row.source_playlist_id for row in rows}
    for item in page["items"]:
        item["imported"] = item["id"] in imported_ids
    return jsonify({"items": page["items"], "next_offset": page.get("next_offset"),
                    "next_cursor": page.get("next_cursor")})


def import_provider_playlist(user, provider, source):
    source_id = str(source.get("id") or "").strip()
    name = str(source.get("name") or "").strip()
    if not source_id or not name:
        abort(502, description="Музыкальный сервис вернул плейлист без ID или названия")
    playlist = db.session.execute(db.select(Playlist).where(
        Playlist.user_id == user.id, Playlist.source_provider == provider,
        Playlist.source_playlist_id == source_id,
    )).scalar_one_or_none()
    if not playlist:
        playlist = Playlist(user_id=user.id, name=name[:100], source_provider=provider,
                            source_playlist_id=source_id)
        db.session.add(playlist)
        db.session.flush()
    else:
        for item in list(playlist.tracks):
            db.session.delete(item)
        db.session.flush()
    playlist.name = name[:100]
    playlist.description = str(source.get("description") or "")[:500]
    playlist.cover_url = str(source.get("cover_url") or "")[:1024] or None
    playlist.is_public = bool(source.get("is_public", False))
    existing_track_ids = set()
    for position, item in enumerate(source.get("tracks") or [], 1):
        title = str(item.get("title") or "").strip()
        artist = str(item.get("artist") or "").strip()
        if not title or not artist:
            continue
        external_id = str(item.get("id") or "")[:255] or None
        track = None
        if external_id:
            track = db.session.execute(db.select(Track).where(
                Track.provider == provider, Track.provider_track_id == external_id
            )).scalar_one_or_none()
        if not track:
            try:
                duration = max(0, int(item.get("duration_seconds") or 0))
            except (TypeError, ValueError):
                duration = 0
            track = Track(provider=provider, provider_track_id=external_id,
                          title=title[:200], artist=artist[:200],
                          album=str(item.get("album") or "")[:200] or None,
                          duration_seconds=duration,
                          artwork_url=str(item.get("artwork_url") or "")[:1024] or None,
                          external_url=str(item.get("url") or "")[:1024] or None)
            db.session.add(track)
            db.session.flush()
        if track.id not in existing_track_ids:
            db.session.add(PlaylistTrack(playlist=playlist, track=track, position=position))
            existing_track_ids.add(track.id)
    db.session.commit()
    return playlist


@api.post("/users/me/integrations/<string:provider>/playlists/import")
@jwt_required()
def import_service_playlist(provider):
    provider = provider.lower()
    account = db.session.execute(db.select(ConnectedAccount).where(
        ConnectedAccount.user_id == current_user().id, ConnectedAccount.provider == provider
    )).scalar_one_or_none()
    if not account:
        abort(409, description="Connect a service token first")
    data = body()
    source_id = str(data.get("playlist_id") or "").strip()
    if not source_id:
        abort(400, description="playlist_id is required")
    try:
        adapter = get_provider(provider)
        access_token = _account_access_token(account, adapter)
        source = adapter.get_playlist(access_token, source_id)
    except ProviderError as error:
        abort(error.status_code, description=error.message)
    playlist = import_provider_playlist(current_user(), provider, source)
    return jsonify({"playlist": playlist_json(playlist, include_tracks=True)}), 201


@api.delete("/users/me/integrations/<string:provider>")
@jwt_required()
def disconnect_integration(provider):
    row = db.session.execute(db.select(ConnectedAccount).where(
        ConnectedAccount.user_id == current_user().id, ConnectedAccount.provider == provider.lower()
    )).scalar_one_or_none()
    if row:
        db.session.delete(row)
        db.session.commit()
    return "", 204


@api.get("/users/me/messages")
@jwt_required()
def list_conversations():
    user = current_user()
    rows = db.session.execute(db.select(DirectMessage).where(
        or_(DirectMessage.sender_id == user.id, DirectMessage.recipient_id == user.id)
    ).order_by(DirectMessage.created_at.desc()).limit(500)).scalars().all()
    latest = {}
    for row in rows:
        other_id = row.recipient_id if row.sender_id == user.id else row.sender_id
        latest.setdefault(other_id, row)
    return jsonify({"items": [{"user": user_json(user_or_404(other_id)), "last_message": {
        "id": message.id, "body": message.body, "sender_id": message.sender_id,
        "created_at": message.created_at.isoformat(),
    }} for other_id, message in latest.items()]})


@api.get("/messages/<int:user_id>")
@jwt_required()
def get_direct_messages(user_id):
    user_or_404(user_id)
    require_friend(user_id)
    me = current_user()
    query = db.select(DirectMessage).where(or_(
        (DirectMessage.sender_id == me.id) & (DirectMessage.recipient_id == user_id),
        (DirectMessage.sender_id == user_id) & (DirectMessage.recipient_id == me.id),
    )).order_by(DirectMessage.created_at.desc()).limit(100)
    rows = db.session.execute(query).scalars().all()
    rows.reverse()
    return jsonify({"items": [{"id": row.id, "body": row.body, "sender_id": row.sender_id,
                              "recipient_id": row.recipient_id, "created_at": row.created_at.isoformat()} for row in rows]})


@api.post("/messages/<int:user_id>")
@jwt_required()
def send_direct_message(user_id):
    user_or_404(user_id)
    require_friend(user_id)
    text = str(body().get("body") or "").strip()
    if not text or len(text) > 4000:
        abort(400, description="Message must contain 1 to 4000 characters")
    item = DirectMessage(sender_id=current_user().id, recipient_id=user_id, body=text)
    db.session.add(item)
    db.session.commit()
    from .extensions import socketio
    result = {"id": item.id, "body": item.body, "sender_id": item.sender_id,
              "recipient_id": item.recipient_id, "created_at": item.created_at.isoformat()}
    socketio.emit("dm:message", result, to=f"user:{user_id}")
    socketio.emit("dm:message", result, to=f"user:{current_user().id}")
    return jsonify(result), 201
