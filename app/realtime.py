from threading import RLock
import math
import time

from flask import request
from flask_jwt_extended import decode_token
from flask_socketio import disconnect, join_room, leave_room
from .extensions import db, socketio
from .models import ChatMessage, ListeningHistory, PlaybackState, QueueItem, RevokedToken, Room, RoomMembership, RoomPlaybackHistory, Track, User, utcnow


_connection_lock = RLock()
_connected_users = {}
_socket_rooms = {}
_connection_tokens = {}
_connection_expirations = {}


def _user_id():
    with _connection_lock:
        user_id = _connected_users.get(request.sid)
        jti = _connection_tokens.get(request.sid)
        expires_at = _connection_expirations.get(request.sid)
    if not user_id or not expires_at or expires_at <= int(time.time()):
        disconnect()
        return None
    if jti and db.session.get(RevokedToken, jti):
        disconnect()
        return None
    return user_id


def disconnect_token_sockets(jti):
    """Remove every socket authenticated with one revoked application token."""
    with _connection_lock:
        sessions = [sid for sid, token_id in _connection_tokens.items() if token_id == jti]
        departing = {}
        departing_sessions = {}
        affected_users = set()
        for sid in sessions:
            user_id = _connected_users.pop(sid, None)
            rooms = _socket_rooms.pop(sid, set())
            _connection_tokens.pop(sid, None)
            _connection_expirations.pop(sid, None)
            if user_id:
                affected_users.add(user_id)
                departing.setdefault(user_id, set()).update(rooms)
                departing_sessions[sid] = (user_id, rooms)
        remaining_rooms = {
            user_id: set().union(*(
                rooms for sid, rooms in _socket_rooms.items() if _connected_users.get(sid) == user_id
            )) if any(_connected_users.get(sid) == user_id for sid in _connected_users) else set()
            for user_id in affected_users
        }

    for sid in sessions:
        user_id, room_ids = departing_sessions.get(sid, (None, set()))
        try:
            socketio.emit("auth:logout", {"reason": "session_revoked"}, to=sid)
            if user_id:
                socketio.server.leave_room(sid, f"user:{user_id}", namespace="/")
            for room_id in room_ids:
                socketio.server.leave_room(sid, f"room:{room_id}", namespace="/")
        except Exception:
            pass
        try:
            socketio.server.disconnect(sid, namespace="/")
        except Exception:
            # The revoked JTI check in _user_id still blocks event processing if the
            # transport has already gone away or the server cannot send disconnect.
            pass

    for user_id, room_ids in departing.items():
        rooms_to_leave = room_ids - remaining_rooms.get(user_id, set())
        if not rooms_to_leave:
            continue
        memberships = db.session.execute(db.select(RoomMembership).where(
            RoomMembership.user_id == user_id, RoomMembership.room_id.in_(rooms_to_leave),
            RoomMembership.left_at.is_(None),
        )).scalars().all()
        for member in memberships:
            state = db.session.get(PlaybackState, member.room_id)
            if state and state.current_track_id:
                db.session.add(ListeningHistory(
                    user_id=user_id, room_id=member.room_id, track_id=state.current_track_id,
                    listened_seconds=int(state.position_seconds),
                ))
            member.left_at = utcnow()
            socketio.emit("room:participant_left", {
                "room_id": member.room_id,
                "user": _user_payload(db.session.get(User, user_id)),
            }, to=f"room:{member.room_id}")
        db.session.commit()


def leave_user_room_sockets(user_id, room_id):
    """Leave a user's room subscriptions on all active browser connections."""
    room_name = f"room:{room_id}"
    with _connection_lock:
        sessions = [sid for sid, connected_user_id in _connected_users.items()
                    if connected_user_id == user_id and room_id in _socket_rooms.get(sid, set())]
        for sid in sessions:
            _socket_rooms[sid].discard(room_id)
    for sid in sessions:
        try:
            socketio.server.leave_room(sid, room_name, namespace="/")
        except Exception:
            pass


def leave_room_sockets(room_id):
    """Remove all connected clients from a room that has been closed."""
    room_name = f"room:{room_id}"
    with _connection_lock:
        sessions = [sid for sid, room_ids in _socket_rooms.items() if room_id in room_ids]
        for sid in sessions:
            _socket_rooms[sid].discard(room_id)
    for sid in sessions:
        try:
            socketio.server.leave_room(sid, room_name, namespace="/")
        except Exception:
            pass


def _active_member(room_id, user_id):
    return db.session.execute(db.select(RoomMembership).where(
        RoomMembership.room_id == room_id,
        RoomMembership.user_id == user_id,
        RoomMembership.left_at.is_(None),
    )).scalar_one_or_none()


def _room(room_id):
    return db.session.get(Room, room_id)


def _positive_id(payload, field):
    value = payload.get(field) if isinstance(payload, dict) else None
    return value if type(value) is int and value > 0 else None


def _track_payload(track):
    return {
        "id": track.id, "provider": track.provider, "provider_track_id": track.provider_track_id,
        "title": track.title, "artist": track.artist, "album": track.album,
        "genre": track.genre, "duration_seconds": track.duration_seconds,
        "artwork_url": track.artwork_url, "external_url": track.external_url,
    }


def _user_payload(user):
    return {"id": user.id, "username": user.username, "avatar_url": user.avatar_url}


def register_socket_handlers():
    @socketio.on("connect")
    def on_connect(auth=None):
        token = (auth or {}).get("token") if isinstance(auth, dict) else None
        if not token:
            header = request.headers.get("Authorization", "")
            token = header[7:] if header.lower().startswith("bearer ") else None
        if not token:
            return False
        try:
            claims = decode_token(token)
            user_id = int(claims["sub"])
            expires_at = int(claims["exp"])
        except Exception:
            return False
        if expires_at <= int(time.time()):
            return False
        if db.session.get(RevokedToken, claims.get("jti")):
            return False
        if not db.session.get(User, user_id):
            return False
        with _connection_lock:
            _connected_users[request.sid] = user_id
            _socket_rooms[request.sid] = set()
            _connection_tokens[request.sid] = claims["jti"]
            _connection_expirations[request.sid] = expires_at
        join_room(f"user:{user_id}")
        return True

    @socketio.on("room:join")
    def on_room_join(data):
        user_id = _user_id()
        room_id = _positive_id(data, "room_id")
        room = _room(room_id)
        if not user_id or not room or not room.is_active:
            return {"ok": False, "error": "Room not found or inactive"}
        member = db.session.execute(db.select(RoomMembership).where(
            RoomMembership.room_id == room_id, RoomMembership.user_id == user_id
        )).scalar_one_or_none()
        if room.is_private and room.owner_id != user_id and not data.get("invite_code") == room.invite_code and not (member and member.left_at is None):
            return {"ok": False, "error": "A room invite is required"}
        if not member:
            member = RoomMembership(room_id=room_id, user_id=user_id)
            db.session.add(member)
        else:
            member.left_at = None
            member.joined_at = utcnow()
        db.session.commit()
        join_room(f"room:{room_id}")
        with _connection_lock:
            _socket_rooms.setdefault(request.sid, set()).add(room_id)
        user = db.session.get(User, user_id)
        socketio.emit("room:participant_joined", {"room_id": room_id, "user": _user_payload(user)}, to=f"room:{room_id}")
        return {"ok": True, "room_id": room_id, "user": _user_payload(user)}

    @socketio.on("room:leave")
    def on_room_leave(data):
        user_id = _user_id()
        room_id = _positive_id(data, "room_id")
        member = _active_member(room_id, user_id) if user_id else None
        if member:
            state = db.session.get(PlaybackState, room_id)
            if state and state.current_track_id:
                db.session.add(ListeningHistory(user_id=user_id, room_id=room_id,
                                                track_id=state.current_track_id,
                                                listened_seconds=int(state.position_seconds)))
            member.left_at = utcnow()
            db.session.commit()
            leave_user_room_sockets(user_id, room_id)
            user = db.session.get(User, user_id)
            socketio.emit("room:participant_left", {"room_id": room_id, "user": _user_payload(user)}, to=f"room:{room_id}")
        return {"ok": True}

    @socketio.on("room:message")
    def on_room_message(data):
        user_id = _user_id()
        room_id = _positive_id(data, "room_id")
        text = str(data.get("body") or "").strip() if isinstance(data, dict) else ""
        room = _room(room_id)
        if not user_id or not room or not room.is_active or not _active_member(room_id, user_id):
            return {"ok": False, "error": "Join the room before chatting"}
        if not text or len(text) > 2000:
            return {"ok": False, "error": "Message must contain 1 to 2000 characters"}
        message = ChatMessage(room_id=room_id, user_id=user_id, body=text)
        db.session.add(message)
        db.session.commit()
        result = {"id": message.id, "room_id": room_id, "body": text,
                  "user": _user_payload(message.user), "created_at": message.created_at.isoformat()}
        socketio.emit("room:message", result, to=f"room:{room_id}")
        return {"ok": True, "message": result}

    @socketio.on("room:reaction")
    def on_room_reaction(data):
        user_id = _user_id()
        room_id = _positive_id(data, "room_id")
        reaction = data.get("reaction") if isinstance(data, dict) else None
        room = _room(room_id)
        if not user_id or not room or not room.is_active or not _active_member(room_id, user_id):
            return {"ok": False, "error": "Join the room before reacting"}
        if reaction not in ("fire", "heart", "laugh"):
            return {"ok": False, "error": "Unsupported reaction"}
        user = db.session.get(User, user_id)
        event = {"room_id": room_id, "user": _user_payload(user), "reaction": reaction, "created_at": utcnow().isoformat()}
        socketio.emit("room:reaction", event, to=f"room:{room_id}")
        return {"ok": True}

    @socketio.on("room:playback")
    def on_room_playback(data):
        user_id = _user_id()
        room_id = _positive_id(data, "room_id")
        room = _room(room_id)
        if not user_id or not room or not room.is_active or room.owner_id != user_id:
            return {"ok": False, "error": "Only the room host can control playback"}
        state = db.session.get(PlaybackState, room_id)
        if not state:
            return {"ok": False, "error": "Playback state not found"}
        payload = data if isinstance(data, dict) else {}
        if "current_track_id" in payload:
            track_id = payload["current_track_id"]
            if track_id is not None and (type(track_id) is not int or track_id < 1):
                return {"ok": False, "error": "current_track_id must be a positive integer or null"}
            if track_id is not None and not db.session.get(Track, track_id):
                return {"ok": False, "error": "Track not found"}
            if state.current_track_id and state.current_track_id != track_id:
                db.session.add(RoomPlaybackHistory(room_id=room_id, track_id=state.current_track_id))
                active_user_ids = db.session.execute(db.select(RoomMembership.user_id).where(
                    RoomMembership.room_id == room_id, RoomMembership.left_at.is_(None)
                )).scalars().all()
                for active_user_id in active_user_ids:
                    db.session.add(ListeningHistory(user_id=active_user_id, room_id=room_id,
                                                    track_id=state.current_track_id,
                                                    listened_seconds=int(state.position_seconds)))
            state.current_track_id = track_id
        if "position_seconds" in payload:
            raw_position = payload["position_seconds"]
            if isinstance(raw_position, bool) or not isinstance(raw_position, (int, float)):
                return {"ok": False, "error": "position_seconds must be a number"}
            position = float(raw_position)
            if not math.isfinite(position) or position < 0 or position > 86400:
                return {"ok": False, "error": "position_seconds must be between 0 and 86400"}
            state.position_seconds = position
        if "is_playing" in payload:
            if not isinstance(payload["is_playing"], bool):
                return {"ok": False, "error": "is_playing must be a boolean"}
            state.is_playing = payload["is_playing"]
        if "is_shuffled" in payload:
            if not isinstance(payload["is_shuffled"], bool):
                return {"ok": False, "error": "is_shuffled must be a boolean"}
            state.is_shuffled = payload["is_shuffled"]
        if "repeat_mode" in payload:
            if payload["repeat_mode"] not in ("off", "one", "all"):
                return {"ok": False, "error": "Unsupported repeat mode"}
            state.repeat_mode = payload["repeat_mode"]
        db.session.commit()
        result = {"room_id": room_id, "current_track_id": state.current_track_id,
                  "position_seconds": state.position_seconds, "is_playing": state.is_playing,
                  "is_shuffled": state.is_shuffled, "repeat_mode": state.repeat_mode,
                  "updated_at": state.updated_at.isoformat(),
                  "track": _track_payload(state.current_track) if state.current_track else None}
        socketio.emit("playback:updated", result, to=f"room:{room_id}")
        return {"ok": True, "playback": result}

    @socketio.on("room:queue:add")
    def on_queue_add(data):
        user_id = _user_id()
        room_id = _positive_id(data, "room_id")
        room = _room(room_id)
        track_id = _positive_id(data, "track_id")
        track = db.session.get(Track, track_id)
        if not user_id or not room or not room.is_active or not track:
            return {"ok": False, "error": "Room or track not found"}
        if not _active_member(room_id, user_id):
            return {"ok": False, "error": "Join the room before adding tracks"}
        position = db.session.query(db.func.coalesce(db.func.max(QueueItem.position), 0)).filter(QueueItem.room_id == room_id).scalar() + 1
        item = QueueItem(room_id=room_id, track_id=track.id, added_by_id=user_id, position=position)
        db.session.add(item)
        db.session.commit()
        result = {"id": item.id, "position": position, "track": _track_payload(track),
                  "added_by": _user_payload(db.session.get(User, user_id))}
        socketio.emit("queue:updated", {"room_id": room_id, "action": "added", "item": result}, to=f"room:{room_id}")
        return {"ok": True, "item": result}

    @socketio.on("disconnect")
    def on_disconnect(reason=None):
        try:
            with _connection_lock:
                user_id = _connected_users.pop(request.sid, None)
                room_ids = _socket_rooms.pop(request.sid, set())
                _connection_tokens.pop(request.sid, None)
                _connection_expirations.pop(request.sid, None)
                remaining_rooms = set().union(*(
                    rooms for sid, rooms in _socket_rooms.items() if _connected_users.get(sid) == user_id
                )) if user_id and any(_connected_users.get(sid) == user_id for sid in _connected_users) else set()
            room_ids_to_leave = room_ids - remaining_rooms
            if user_id:
                memberships = db.session.execute(db.select(RoomMembership).where(
                    RoomMembership.user_id == user_id, RoomMembership.room_id.in_(room_ids_to_leave),
                    RoomMembership.left_at.is_(None)
                )).scalars().all() if room_ids_to_leave else []
                for member in memberships:
                    state = db.session.get(PlaybackState, member.room_id)
                    if state and state.current_track_id:
                        db.session.add(ListeningHistory(user_id=user_id, room_id=member.room_id,
                                                        track_id=state.current_track_id,
                                                        listened_seconds=int(state.position_seconds)))
                    member.left_at = utcnow()
                    socketio.emit("room:participant_left", {"room_id": member.room_id,
                                  "user": _user_payload(db.session.get(User, user_id))}, to=f"room:{member.room_id}")
                db.session.commit()
        finally:
            db.session.remove()
