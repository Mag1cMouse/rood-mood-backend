

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import requests
from flask import current_app


class ProviderError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


SUPPORTED_PROVIDERS = ("spotify", "apple_music", "soundcloud")


def _request_json(method, url, *, headers=None, params=None, data=None):
    try:
        response = requests.request(
            method, url, headers=headers, params=params, data=data,
            timeout=(3.05, 15), allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise ProviderError("Музыкальный сервис временно недоступен.", 502) from exc

    if response.status_code in (401, 403):
        raise ProviderError(
            "Токен отклонён или не имеет доступа к плейлистам. Проверь срок действия и права токена.",
            422,
        )
    if response.status_code == 404:
        raise ProviderError("Плейлист или ресурс не найден у музыкального сервиса.", 404)
    if response.status_code == 429:
        raise ProviderError("Музыкальный сервис ограничил частоту запросов. Повтори позже.", 429)
    if response.status_code >= 500:
        raise ProviderError("Музыкальный сервис вернул временную ошибку.", 502)
    if not response.ok:
        raise ProviderError("Музыкальный сервис не принял запрос.", 422)
    try:
        return response.json()
    except ValueError as exc:
        raise ProviderError("Музыкальный сервис вернул некорректный ответ.", 502) from exc


def _spotify_track(item):
    track = item.get("item") or item.get("track") or item
    if not isinstance(track, dict) or not track.get("id") or not track.get("name"):
        return None
    artists = track.get("artists") or []
    album = track.get("album") or {}
    images = album.get("images") or []
    return {
        "id": str(track["id"]),
        "title": str(track.get("name") or "")[:200],
        "artist": ", ".join(str(artist.get("name") or "") for artist in artists)[:200] or "Unknown artist",
        "album": str(album.get("name") or "")[:200] or None,
        "duration_seconds": max(0, int(track.get("duration_ms") or 0) // 1000),
        "artwork_url": images[0].get("url") if images else None,
        "url": (track.get("external_urls") or {}).get("spotify"),
    }


def _apple_artwork(attributes):
    artwork = attributes.get("artwork") or {}
    url = artwork.get("url")
    if not url:
        return None
    return str(url).replace("{w}", "600").replace("{h}", "600")


def _apple_track(item):
    if not isinstance(item, dict):
        return None
    attributes = item.get("attributes") or {}
    if not item.get("id") or not attributes.get("name"):
        return None
    return {
        "id": str(item["id"]),
        "title": str(attributes.get("name") or "")[:200],
        "artist": str(attributes.get("artistName") or "Unknown artist")[:200],
        "album": str(attributes.get("albumName") or "")[:200] or None,
        "duration_seconds": max(0, int(attributes.get("durationInMillis") or 0) // 1000),
        "artwork_url": _apple_artwork(attributes),
        "url": attributes.get("url"),
    }


def _soundcloud_track(track):
    if not isinstance(track, dict) or not track.get("id") or not track.get("title"):
        return None
    user = track.get("user") or {}
    return {
        "id": str(track["id"]),
        "title": str(track.get("title") or "")[:200],
        "artist": str(track.get("metadata_artist") or user.get("username") or "Unknown artist")[:200],
        "album": None,
        "duration_seconds": max(0, int(track.get("duration") or 0) // 1000),
        "artwork_url": track.get("artwork_url"),
        "url": track.get("permalink_url"),
    }


class ProviderAdapter:
    provider = ""

    def validate_token(self, access_token):
        raise NotImplementedError

    def list_playlists(self, access_token, *, offset=0, limit=50, cursor=None):
        raise NotImplementedError

    def get_playlist(self, access_token, playlist_id):
        raise NotImplementedError

    def refresh_token(self, refresh_token):
        return None


class SpotifyAdapter(ProviderAdapter):
    provider = "spotify"
    base_url = "https://api.spotify.com/v1"

    @staticmethod
    def _id(value):
        value = str(value or "")
        if not re.fullmatch(r"[A-Za-z0-9]{1,128}", value):
            raise ProviderError("Некорректный Spotify playlist ID.", 400)
        return value

    def _headers(self, token):
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def validate_token(self, access_token):
        profile = _request_json("GET", f"{self.base_url}/me", headers=self._headers(access_token))
        # Also check the playlist permission at connection time, rather than saving a
        # profile token that cannot perform the feature the user connected it for.
        _request_json("GET", f"{self.base_url}/me/playlists", headers=self._headers(access_token), params={"limit": 1})
        return str(profile.get("id") or "") or None

    def list_playlists(self, access_token, *, offset=0, limit=50, cursor=None):
        limit = min(50, max(1, int(limit)))
        offset = min(100000, max(0, int(offset)))
        data = _request_json(
            "GET", f"{self.base_url}/me/playlists", headers=self._headers(access_token),
            params={"limit": limit, "offset": offset},
        )
        items = []
        for item in data.get("items") or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            images = item.get("images") or []
            items.append({
                "id": str(item["id"]), "name": str(item.get("name") or "Без названия")[:100],
                "description": str(item.get("description") or "")[:500],
                "cover_url": images[0].get("url") if images else None,
                "is_public": bool(item.get("public")),
                "url": (item.get("external_urls") or {}).get("spotify"),
                "track_count": (item.get("items") or item.get("tracks") or {}).get("total", 0),
            })
        return {"items": items, "next_offset": offset + len(items) if data.get("next") else None}

    def get_playlist(self, access_token, playlist_id):
        playlist_id = self._id(playlist_id)
        headers = self._headers(access_token)
        source = _request_json("GET", f"{self.base_url}/playlists/{playlist_id}", headers=headers)
        images = source.get("images") or []
        result = {
            "id": playlist_id, "name": str(source.get("name") or "Без названия")[:100],
            "description": str(source.get("description") or "")[:500],
            "cover_url": images[0].get("url") if images else None,
            "is_public": bool(source.get("public")),
            "url": (source.get("external_urls") or {}).get("spotify"), "tracks": [],
        }
        offset = 0
        while offset < 5000:
            page = _request_json(
                "GET", f"{self.base_url}/playlists/{playlist_id}/items", headers=headers,
                params={"limit": 100, "offset": offset},
            )
            raw_items = page.get("items") or []
            result["tracks"].extend(track for track in (_spotify_track(item) for item in raw_items) if track)
            offset += len(raw_items)
            if not page.get("next") or not raw_items:
                break
        return result

    def refresh_token(self, refresh_token):
        client_id = current_app.config.get("SPOTIFY_CLIENT_ID")
        client_secret = current_app.config.get("SPOTIFY_CLIENT_SECRET")
        if not client_id:
            return None
        auth = (client_id, client_secret) if client_secret else None
        data = {"grant_type": "refresh_token", "refresh_token": refresh_token}
        if not client_secret:
            data["client_id"] = client_id
        try:
            response = requests.post("https://accounts.spotify.com/api/token", data=data, auth=auth, timeout=(3.05, 15))
        except requests.RequestException as exc:
            raise ProviderError("Не удалось обновить Spotify token.", 502) from exc
        if response.status_code in (400, 401):
            raise ProviderError("Spotify refresh token недействителен. Переподключи аккаунт.", 422)
        if not response.ok:
            raise ProviderError("Spotify временно не может обновить token.", 502)
        return response.json()


class AppleMusicAdapter(ProviderAdapter):
    provider = "apple_music"
    base_url = "https://api.music.apple.com/v1"

    @staticmethod
    def _id(value):
        value = str(value or "")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", value):
            raise ProviderError("Некорректный Apple Music playlist ID.", 400)
        return value

    def _headers(self, user_token):
        developer_token = current_app.config.get("APPLE_MUSIC_DEVELOPER_TOKEN")
        if not developer_token:
            raise ProviderError("На сервере не настроен APPLE_MUSIC_DEVELOPER_TOKEN.", 503)
        return {"Authorization": f"Bearer {developer_token}", "Music-User-Token": user_token,
                "Accept": "application/json"}

    def validate_token(self, access_token):
        self.list_playlists(access_token, limit=1)
        return None

    def list_playlists(self, access_token, *, offset=0, limit=50, cursor=None):
        limit = min(100, max(1, int(limit)))
        offset = min(100000, max(0, int(offset)))
        data = _request_json(
            "GET", f"{self.base_url}/me/library/playlists", headers=self._headers(access_token),
            params={"limit": limit, "offset": offset},
        )
        items = []
        for item in data.get("data") or []:
            attributes = item.get("attributes") or {}
            items.append({
                "id": str(item.get("id") or ""),
                "name": str(attributes.get("name") or "Без названия")[:100],
                "description": str((attributes.get("description") or {}).get("standard") or "")[:500],
                "cover_url": _apple_artwork(attributes), "is_public": False,
                "url": attributes.get("url"),
                "track_count": (item.get("relationships") or {}).get("tracks", {}).get("meta", {}).get("total", 0),
            })
        return {"items": items, "next_offset": offset + len(items) if data.get("next") else None}

    def get_playlist(self, access_token, playlist_id):
        playlist_id = self._id(playlist_id)
        headers = self._headers(access_token)
        source_data = _request_json("GET", f"{self.base_url}/me/library/playlists/{playlist_id}", headers=headers)
        source = (source_data.get("data") or [{}])[0]
        attributes = source.get("attributes") or {}
        result = {
            "id": playlist_id, "name": str(attributes.get("name") or "Без названия")[:100],
            "description": str((attributes.get("description") or {}).get("standard") or "")[:500],
            "cover_url": _apple_artwork(attributes), "is_public": False,
            "url": attributes.get("url"), "tracks": [],
        }
        offset = 0
        while offset < 5000:
            page = _request_json(
                "GET", f"{self.base_url}/me/library/playlists/{playlist_id}/tracks", headers=headers,
                params={"limit": 100, "offset": offset},
            )
            raw_items = page.get("data") or []
            result["tracks"].extend(track for track in (_apple_track(item) for item in raw_items) if track)
            offset += len(raw_items)
            if not page.get("next") or not raw_items:
                break
        return result


class SoundCloudAdapter(ProviderAdapter):
    provider = "soundcloud"
    base_url = "https://api.soundcloud.com"

    @staticmethod
    def _id(value):
        value = str(value or "")
        if not re.fullmatch(r"[0-9]{1,30}", value):
            raise ProviderError("Некорректный SoundCloud playlist ID.", 400)
        return value

    @staticmethod
    def _headers(token):
        return {"Authorization": f"OAuth {token}", "Accept": "application/json; charset=utf-8"}

    def validate_token(self, access_token):
        profile = _request_json("GET", f"{self.base_url}/me", headers=self._headers(access_token))
        _request_json("GET", f"{self.base_url}/me/playlists", headers=self._headers(access_token),
                      params={"show_tracks": "false", "linked_partitioning": "true", "limit": 1})
        return str(profile.get("id") or "") or None

    def list_playlists(self, access_token, *, offset=0, limit=50, cursor=None):
        limit = min(200, max(1, int(limit)))
        params = {"show_tracks": "false", "linked_partitioning": "true", "limit": limit}
        if cursor:
            if len(str(cursor)) > 1000:
                raise ProviderError("Некорректный курсор страницы.", 400)
            params["cursor"] = cursor
        endpoint = f"{self.base_url}/playlists" if cursor else f"{self.base_url}/me/playlists"
        data = _request_json("GET", endpoint, headers=self._headers(access_token), params=params)
        raw_items = data if isinstance(data, list) else data.get("collection", [])
        items = []
        for item in raw_items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            items.append({
                "id": str(item["id"]), "name": str(item.get("title") or "Без названия")[:100],
                "description": str(item.get("description") or "")[:500],
                "cover_url": item.get("artwork_url"), "is_public": item.get("sharing") == "public",
                "url": item.get("permalink_url"), "track_count": item.get("track_count", len(item.get("tracks") or [])),
            })
        next_href = data.get("next_href") if isinstance(data, dict) else None
        next_cursor = None
        if next_href:
            parsed = urlparse(next_href)
            if parsed.scheme != "https" or parsed.hostname != "api.soundcloud.com":
                raise ProviderError("SoundCloud вернул небезопасную ссылку пагинации.", 502)
            next_cursor = (parse_qs(parsed.query).get("cursor") or [None])[0]
        return {"items": items, "next_cursor": next_cursor}

    def get_playlist(self, access_token, playlist_id):
        playlist_id = self._id(playlist_id)
        source = _request_json(
            "GET", f"{self.base_url}/playlists/{playlist_id}", headers=self._headers(access_token),
            params={"show_tracks": "false"},
        )
        result = {
            "id": playlist_id, "name": str(source.get("title") or "Без названия")[:100],
            "description": str(source.get("description") or "")[:500],
            "cover_url": source.get("artwork_url"), "is_public": source.get("sharing") == "public",
            "url": source.get("permalink_url"),
            "tracks": [],
        }
        cursor = None
        while len(result["tracks"]) < 10000:
            params = {"linked_partitioning": "true", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = _request_json(
                "GET", f"{self.base_url}/playlists/{playlist_id}/tracks",
                headers=self._headers(access_token), params=params,
            )
            raw_items = data if isinstance(data, list) else data.get("collection", data.get("data", []))
            result["tracks"].extend(
                track for track in (_soundcloud_track(item) for item in raw_items) if track
            )
            next_href = data.get("next_href") if isinstance(data, dict) else None
            if not next_href or not raw_items:
                break
            parsed = urlparse(next_href)
            if parsed.scheme != "https" or parsed.hostname != "api.soundcloud.com":
                raise ProviderError("SoundCloud вернул небезопасную ссылку пагинации.", 502)
            cursor = (parse_qs(parsed.query).get("cursor") or [None])[0]
            if not cursor:
                raise ProviderError("SoundCloud вернул некорректную страницу плейлиста.", 502)
        return result

    def refresh_token(self, refresh_token):
        client_id = current_app.config.get("SOUNDCLOUD_CLIENT_ID")
        client_secret = current_app.config.get("SOUNDCLOUD_CLIENT_SECRET")
        if not client_id or not client_secret:
            return None
        try:
            response = requests.post(
                "https://secure.soundcloud.com/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": refresh_token,
                      "client_id": client_id, "client_secret": client_secret},
                timeout=(3.05, 15),
            )
        except requests.RequestException as exc:
            raise ProviderError("Не удалось обновить SoundCloud token.", 502) from exc
        if response.status_code in (400, 401):
            raise ProviderError("SoundCloud refresh token недействителен. Переподключи аккаунт.", 422)
        if not response.ok:
            raise ProviderError("SoundCloud временно не может обновить token.", 502)
        return response.json()


def get_provider(provider):
    adapters = {
        "spotify": SpotifyAdapter,
        "apple_music": AppleMusicAdapter,
        "soundcloud": SoundCloudAdapter,
    }
    adapter = adapters.get(str(provider or "").lower())
    if not adapter:
        supported = ", ".join(SUPPORTED_PROVIDERS)
        raise ProviderError(
            f"Для этого сервиса нет официального серверного адаптера. Поддерживаются: {supported}.", 422,
        )
    return adapter()
