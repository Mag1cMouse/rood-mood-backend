from datetime import datetime, timezone

from .extensions import db


def utcnow():
    return datetime.now(timezone.utc)


favorite_rooms = db.Table(
    "favorite_rooms",
    db.Column("user_id", db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    db.Column("room_id", db.Integer, db.ForeignKey("rooms.id", ondelete="CASCADE"), primary_key=True),
)


class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, index=True)
    phone = db.Column(db.String(32), unique=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    username = db.Column(db.String(40), nullable=False, unique=True, index=True)
    bio = db.Column(db.String(500), nullable=False, default="")
    avatar_url = db.Column(db.String(1024))
    tutorial_completed = db.Column(db.Boolean, nullable=False, default=False)
    settings = db.Column(db.JSON, nullable=False, default=lambda: {
        "language": "ru", "notifications": True, "profile_visibility": "public"
    })
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    favorite_rooms = db.relationship("Room", secondary=favorite_rooms, back_populates="favorited_by")
    rooms = db.relationship("Room", back_populates="owner", foreign_keys="Room.owner_id")


class Room(db.Model):
    __tablename__ = "rooms"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.String(500), nullable=False, default="")
    genre = db.Column(db.String(40), index=True)
    cover_url = db.Column(db.String(1024))
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    invite_code = db.Column(db.String(32), nullable=False, unique=True, index=True)
    is_private = db.Column(db.Boolean, nullable=False, default=False)
    is_active = db.Column(db.Boolean, nullable=False, default=True, index=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    ended_at = db.Column(db.DateTime(timezone=True))

    owner = db.relationship("User", back_populates="rooms", foreign_keys=[owner_id])
    favorited_by = db.relationship("User", secondary=favorite_rooms, back_populates="favorite_rooms")
    memberships = db.relationship("RoomMembership", back_populates="room", cascade="all, delete-orphan")
    playback = db.relationship("PlaybackState", back_populates="room", uselist=False, cascade="all, delete-orphan")


class RoomMembership(db.Model):
    __tablename__ = "room_memberships"
    __table_args__ = (db.UniqueConstraint("room_id", "user_id", name="uq_room_membership"),)

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    role = db.Column(db.String(16), nullable=False, default="listener")
    joined_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    left_at = db.Column(db.DateTime(timezone=True))

    room = db.relationship("Room", back_populates="memberships")
    user = db.relationship("User")


class Track(db.Model):
    __tablename__ = "tracks"
    __table_args__ = (db.UniqueConstraint("provider", "provider_track_id", name="uq_provider_track"),)

    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(40), nullable=False, default="local", index=True)
    provider_track_id = db.Column(db.String(255), index=True)
    title = db.Column(db.String(200), nullable=False, index=True)
    artist = db.Column(db.String(200), nullable=False, index=True)
    album = db.Column(db.String(200))
    genre = db.Column(db.String(60), index=True)
    duration_seconds = db.Column(db.Integer, nullable=False, default=0)
    artwork_url = db.Column(db.String(1024))
    external_url = db.Column(db.String(1024))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class QueueItem(db.Model):
    __tablename__ = "queue_items"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True)
    track_id = db.Column(db.Integer, db.ForeignKey("tracks.id", ondelete="RESTRICT"), nullable=False)
    added_by_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    position = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    track = db.relationship("Track")
    added_by = db.relationship("User")


class PlaybackState(db.Model):
    __tablename__ = "playback_states"

    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id", ondelete="CASCADE"), primary_key=True)
    current_track_id = db.Column(db.Integer, db.ForeignKey("tracks.id", ondelete="SET NULL"))
    position_seconds = db.Column(db.Float, nullable=False, default=0)
    is_playing = db.Column(db.Boolean, nullable=False, default=False)
    is_shuffled = db.Column(db.Boolean, nullable=False, default=False)
    repeat_mode = db.Column(db.String(16), nullable=False, default="off")
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    room = db.relationship("Room", back_populates="playback")
    current_track = db.relationship("Track")


class RoomPlaybackHistory(db.Model):
    __tablename__ = "room_playback_history"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True)
    track_id = db.Column(db.Integer, db.ForeignKey("tracks.id", ondelete="CASCADE"), nullable=False)
    played_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    track = db.relationship("Track")


class ChatMessage(db.Model):
    __tablename__ = "chat_messages"

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    body = db.Column(db.String(2000), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)

    user = db.relationship("User")


class DirectMessage(db.Model):
    __tablename__ = "direct_messages"

    id = db.Column(db.Integer, primary_key=True)
    sender_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    recipient_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    body = db.Column(db.String(4000), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)

    sender = db.relationship("User", foreign_keys=[sender_id])
    recipient = db.relationship("User", foreign_keys=[recipient_id])


class Friendship(db.Model):
    __tablename__ = "friendships"
    __table_args__ = (db.UniqueConstraint("requester_id", "addressee_id", name="uq_friendship_pair"),)

    id = db.Column(db.Integer, primary_key=True)
    requester_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    addressee_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    status = db.Column(db.String(16), nullable=False, default="pending")
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class Follow(db.Model):
    __tablename__ = "follows"
    __table_args__ = (db.UniqueConstraint("follower_id", "followed_id", name="uq_follow_pair"),)

    id = db.Column(db.Integer, primary_key=True)
    follower_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    followed_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class FavoriteArtist(db.Model):
    __tablename__ = "favorite_artists"
    __table_args__ = (db.UniqueConstraint("user_id", "artist", name="uq_favorite_artist"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    artist = db.Column(db.String(200), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class RoomInvite(db.Model):
    __tablename__ = "room_invites"
    __table_args__ = (db.UniqueConstraint("room_id", "invited_user_id", name="uq_room_invite"),)

    id = db.Column(db.Integer, primary_key=True)
    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False)
    inviter_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    invited_user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    status = db.Column(db.String(16), nullable=False, default="pending")
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class Playlist(db.Model):
    __tablename__ = "playlists"
    __table_args__ = (db.UniqueConstraint("user_id", "source_provider", "source_playlist_id", name="uq_external_playlist"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.String(500), nullable=False, default="")
    cover_url = db.Column(db.String(1024))
    is_public = db.Column(db.Boolean, nullable=False, default=True)
    source_provider = db.Column(db.String(40))
    source_playlist_id = db.Column(db.String(255))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    tracks = db.relationship("PlaylistTrack", back_populates="playlist", cascade="all, delete-orphan", order_by="PlaylistTrack.position")


class PlaylistTrack(db.Model):
    __tablename__ = "playlist_tracks"
    __table_args__ = (db.UniqueConstraint("playlist_id", "track_id", name="uq_playlist_track"),)

    id = db.Column(db.Integer, primary_key=True)
    playlist_id = db.Column(db.Integer, db.ForeignKey("playlists.id", ondelete="CASCADE"), nullable=False)
    track_id = db.Column(db.Integer, db.ForeignKey("tracks.id", ondelete="CASCADE"), nullable=False)
    position = db.Column(db.Integer, nullable=False, default=0)
    added_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    playlist = db.relationship("Playlist", back_populates="tracks")
    track = db.relationship("Track")


class TrackPreference(db.Model):
    __tablename__ = "track_preferences"
    __table_args__ = (db.UniqueConstraint("user_id", "track_id", name="uq_user_track_preference"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    track_id = db.Column(db.Integer, db.ForeignKey("tracks.id", ondelete="CASCADE"), nullable=False)
    value = db.Column(db.String(16), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    track = db.relationship("Track")


class TrackRating(db.Model):
    __tablename__ = "track_ratings"
    __table_args__ = (db.UniqueConstraint("user_id", "track_id", name="uq_track_rating"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    track_id = db.Column(db.Integer, db.ForeignKey("tracks.id", ondelete="CASCADE"), nullable=False)
    score = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class RoomRating(db.Model):
    __tablename__ = "room_ratings"
    __table_args__ = (db.UniqueConstraint("user_id", "room_id", name="uq_room_rating"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False)
    score = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class ListeningHistory(db.Model):
    __tablename__ = "listening_history"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    room_id = db.Column(db.Integer, db.ForeignKey("rooms.id", ondelete="SET NULL"))
    track_id = db.Column(db.Integer, db.ForeignKey("tracks.id", ondelete="SET NULL"))
    listened_seconds = db.Column(db.Integer, nullable=False, default=0)
    played_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    room = db.relationship("Room")
    track = db.relationship("Track")


class ConnectedAccount(db.Model):
    __tablename__ = "connected_accounts"
    __table_args__ = (db.UniqueConstraint("user_id", "provider", name="uq_user_provider"),)

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    provider = db.Column(db.String(40), nullable=False)
    provider_user_id = db.Column(db.String(255))
    access_token_encrypted = db.Column(db.Text)
    refresh_token_encrypted = db.Column(db.Text)
    scopes = db.Column(db.String(500), nullable=False, default="")
    expires_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)


class LoginAttempt(db.Model):
    __tablename__ = "login_attempts"

    key_hash = db.Column(db.String(64), primary_key=True)
    window_started_at = db.Column(db.BigInteger, nullable=False)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    blocked_until = db.Column(db.BigInteger)


class RevokedToken(db.Model):
    __tablename__ = "revoked_tokens"

    jti = db.Column(db.String(36), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
