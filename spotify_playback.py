from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional


class SpotifyPlaybackError(RuntimeError):
    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


class SpotifyPlaybackManager:
    """Spotify Web API playback using local OAuth PKCE credentials."""

    API_BASE = "https://api.spotify.com/v1"
    AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
    TOKEN_URL = "https://accounts.spotify.com/api/token"
    REDIRECT_URI = "http://127.0.0.1:8000/api/spotify/oauth/callback"
    SCOPES = ("user-read-playback-state", "user-modify-playback-state")

    def __init__(self, base_dir: str):
        self.client_path = os.path.join(base_dir, "spotify_client.json")
        self.token_path = os.path.join(base_dir, "spotify_token.json")
        self._oauth_lock = threading.Lock()
        self._pending_oauth: Optional[Dict[str, Any]] = None

    def _client_id(self) -> str:
        env_id = os.environ.get("AIRA_SPOTIFY_CLIENT_ID", "").strip()
        if env_id:
            return env_id
        if not os.path.isfile(self.client_path):
            return ""
        try:
            with open(self.client_path, "r", encoding="utf-8") as file:
                data = json.load(file)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise SpotifyPlaybackError(f"Could not read Spotify Client ID settings: {exc}") from exc
        if not isinstance(data, dict):
            raise SpotifyPlaybackError("Spotify Client ID settings have an invalid format.")
        return str(data.get("client_id") or "").strip()

    def status(self) -> Dict[str, Any]:
        client_id = self._client_id()
        connected = bool(client_id and os.path.isfile(self.token_path))
        return {
            "configured": bool(client_id),
            "connected": connected,
            "client_id": client_id,
            "message": (
                "Spotify is connected. Playback requires Premium and an available Spotify device."
                if connected else
                "Enter a Spotify Developer Client ID, then connect your account."
                if not client_id else
                "Connect your Spotify account to enable playback."
            ),
        }

    def set_client_id(self, client_id: str) -> Dict[str, Any]:
        if not isinstance(client_id, str):
            raise ValueError("Enter a valid Spotify Developer Client ID.")
        clean_id = client_id.strip()
        if not clean_id or len(clean_id) > 256 or any(ord(char) < 32 for char in clean_id):
            raise ValueError("Enter a valid Spotify Developer Client ID.")
        if os.environ.get("AIRA_SPOTIFY_CLIENT_ID", "").strip():
            raise SpotifyPlaybackError("Spotify Client ID is configured through AIRA_SPOTIFY_CLIENT_ID.")

        old_id = self._client_id()
        if old_id and old_id != clean_id and os.path.isfile(self.token_path):
            try:
                os.remove(self.token_path)
            except OSError as exc:
                raise SpotifyPlaybackError(f"Could not reset the old Spotify connection: {exc}") from exc

        self._save_json(self.client_path, {"client_id": clean_id})
        return self.status()

    def begin_oauth(self) -> str:
        client_id = self._client_id()
        if not client_id:
            raise SpotifyPlaybackError("Enter a Spotify Developer Client ID before connecting.")
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        ).decode("ascii").rstrip("=")
        state = secrets.token_urlsafe(32)
        with self._oauth_lock:
            self._pending_oauth = {
                "state": state,
                "verifier": verifier,
                "created_at": time.time(),
            }
        params = {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": self.REDIRECT_URI,
            "scope": " ".join(self.SCOPES),
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
        return f"{self.AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"

    def finish_oauth(self, code: str, state: str) -> None:
        with self._oauth_lock:
            pending = self._pending_oauth
            self._pending_oauth = None
        if (
            not pending
            or time.time() - pending["created_at"] > 600
            or not secrets.compare_digest(str(pending["state"]), str(state or ""))
        ):
            raise SpotifyPlaybackError("Spotify sign-in expired or the OAuth state did not match. Start again.")
        if not code:
            raise SpotifyPlaybackError("Spotify did not return an authorization code.")

        token = self._post_form({
            "client_id": self._client_id(),
            "code": code,
            "code_verifier": pending["verifier"],
            "grant_type": "authorization_code",
            "redirect_uri": self.REDIRECT_URI,
        })
        if not token.get("access_token"):
            raise SpotifyPlaybackError("Spotify sign-in completed without an access token.")
        token["expires_at"] = time.time() + int(token.get("expires_in", 3600))
        self._save_json(self.token_path, token)

    def disconnect(self) -> None:
        if os.path.isfile(self.token_path):
            try:
                os.remove(self.token_path)
            except OSError as exc:
                raise SpotifyPlaybackError(f"Could not remove the saved Spotify connection: {exc}") from exc

    def play_track(self, query: str) -> Dict[str, Any]:
        if not isinstance(query, str):
            raise ValueError("Tell me which song or artist to play.")
        clean_query = " ".join(query.split())
        if not clean_query:
            raise ValueError("Tell me which song or artist to play.")
        if len(clean_query) > 200:
            raise ValueError("Spotify search text must be 200 characters or fewer.")

        search_path = "/search?" + urllib.parse.urlencode({
            "q": clean_query,
            "type": "track",
            "limit": 5,
        })
        search = self._api_request("GET", search_path)
        matches = (search.get("tracks") or {}).get("items") or []
        track = next((item for item in matches if item.get("is_playable") is not False), None)
        if track is None:
            raise SpotifyPlaybackError(f"I couldn't find a playable Spotify track matching '{clean_query}'.")
        track_uri = str(track.get("uri") or "")
        if not track_uri:
            raise SpotifyPlaybackError("Spotify returned a track without a playable URI.")

        device_data = self._api_request("GET", "/me/player/devices")
        devices = device_data.get("devices") or []
        available = [device for device in devices if not device.get("is_restricted")]
        if not available:
            raise SpotifyPlaybackError(
                "No Spotify playback device is available. Open Spotify, sign in, and try again."
            )
        device = next((item for item in available if item.get("is_active")), available[0])

        play_path = "/me/player/play"
        device_id = device.get("id")
        if device_id:
            play_path += "?" + urllib.parse.urlencode({"device_id": device_id})
        self._api_request("PUT", play_path, {"uris": [track_uri]})

        artists = ", ".join(
            str(artist.get("name") or "") for artist in track.get("artists", []) if artist.get("name")
        )
        title = str(track.get("name") or "Unknown track")
        return {
            "type": "spotify_playback",
            "success": True,
            "track": title,
            "artist": artists,
            "album": str((track.get("album") or {}).get("name") or ""),
            "url": str((track.get("external_urls") or {}).get("spotify") or ""),
            "device": str(device.get("name") or ""),
            "feedback": f"Playing {title}{' by ' + artists if artists else ''} on Spotify.",
        }

    def _load_token(self) -> Dict[str, Any]:
        if not os.path.isfile(self.token_path):
            raise SpotifyPlaybackError("Connect Spotify from the Planner before asking me to play music.")
        try:
            with open(self.token_path, "r", encoding="utf-8") as file:
                token = json.load(file)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise SpotifyPlaybackError(f"Could not read the saved Spotify connection: {exc}") from exc
        if not isinstance(token, dict):
            raise SpotifyPlaybackError("The saved Spotify connection has an invalid format.")
        return token

    def _access_token(self) -> str:
        token = self._load_token()
        access_token = str(token.get("access_token") or "")
        try:
            expires_at = float(token.get("expires_at", 0))
        except (TypeError, ValueError) as exc:
            raise SpotifyPlaybackError("The saved Spotify connection has an invalid expiry time.") from exc
        if access_token and expires_at > time.time() + 60:
            return access_token
        return self._refresh_access_token(token)

    def _refresh_access_token(self, current: Dict[str, Any]) -> str:
        refresh_token = str(current.get("refresh_token") or "")
        if not refresh_token:
            raise SpotifyPlaybackError("Spotify authorization expired. Reconnect Spotify from the Planner.")
        try:
            refreshed = self._post_form({
                "client_id": self._client_id(),
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            })
        except SpotifyPlaybackError as exc:
            if exc.status_code in (400, 401):
                raise SpotifyPlaybackError(
                    "Spotify authorization expired. Reconnect Spotify from the Planner."
                ) from exc
            raise
        access_token = str(refreshed.get("access_token") or "")
        if not access_token:
            raise SpotifyPlaybackError("Spotify token refresh did not return an access token.")
        refreshed["refresh_token"] = str(refreshed.get("refresh_token") or refresh_token)
        refreshed["expires_at"] = time.time() + int(refreshed.get("expires_in", 3600))
        self._save_json(self.token_path, refreshed)
        return access_token

    def _api_request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        access_token = self._access_token()
        try:
            return self._send_api_request(method, path, body, access_token)
        except SpotifyPlaybackError as exc:
            if exc.status_code != 401:
                raise
            refreshed_token = self._refresh_access_token(self._load_token())
            return self._send_api_request(method, path, body, refreshed_token)

    def _send_api_request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]],
        access_token: str,
    ) -> Dict[str, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            self.API_BASE + path,
            data=data,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method=method,
        )
        return self._urlopen_json(request)

    def _post_form(self, fields: Dict[str, str]) -> Dict[str, Any]:
        request = urllib.request.Request(
            self.TOKEN_URL,
            data=urllib.parse.urlencode(fields).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        return self._urlopen_json(request)

    @staticmethod
    def _urlopen_json(request: urllib.request.Request) -> Dict[str, Any]:
        try:
            with urllib.request.urlopen(request, timeout=12) as response:
                payload = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raw_error = exc.read().decode("utf-8", "replace")
            try:
                parsed_error = json.loads(raw_error)
            except json.JSONDecodeError:
                parsed_error = {}
            data = parsed_error if isinstance(parsed_error, dict) else {}
            error = data.get("error")
            message = (
                data.get("error_description")
                or (error.get("message") if isinstance(error, dict) else error)
                or raw_error
                or str(exc)
            )
            if exc.code == 403:
                message = "Spotify playback was denied. Playback control requires Spotify Premium and an available device."
            elif exc.code == 401:
                message = "Spotify authorization was rejected. Reconnect Spotify from the Planner."
            raise SpotifyPlaybackError(f"Spotify API error: {message}", status_code=exc.code) from exc
        except urllib.error.URLError as exc:
            raise SpotifyPlaybackError(f"Could not reach Spotify: {exc.reason}") from exc
        except UnicodeError as exc:
            raise SpotifyPlaybackError("Spotify returned a response that was not valid UTF-8.") from exc

        if not payload:
            return {}
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise SpotifyPlaybackError("Spotify returned an invalid response.") from exc
        if not isinstance(data, dict):
            raise SpotifyPlaybackError("Spotify returned an unexpected response format.")
        return data

    @staticmethod
    def _save_json(path: str, data: Dict[str, Any]) -> None:
        temp_path = path + ".tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as file:
                json.dump(data, file, indent=2, ensure_ascii=False)
                file.flush()
            os.replace(temp_path, path)
        except (OSError, TypeError) as exc:
            raise SpotifyPlaybackError(f"Could not save Spotify settings: {exc}") from exc
