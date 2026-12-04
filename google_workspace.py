from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Any, Dict, List, Optional


class GoogleWorkspaceError(RuntimeError):
    pass


class GoogleWorkspaceManager:
    """Local OAuth integration for Gmail and Google Calendar REST APIs."""

    SCOPES = (
        "openid",
        "email",
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
        "https://www.googleapis.com/auth/gmail.send",
        "https://www.googleapis.com/auth/calendar.events",
    )
    OAUTH_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
    OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
    API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
    CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"
    REDIRECT_PATH = "/api/google/oauth/callback"

    def __init__(self, base_dir: str, redirect_uri: str = "http://127.0.0.1:8000/api/google/oauth/callback"):
        self.base_dir = base_dir
        self.redirect_uri = redirect_uri
        self.credentials_path = os.environ.get(
            "AIRA_GOOGLE_CREDENTIALS",
            os.path.join(base_dir, "google_credentials.json"),
        )
        self.token_path = os.path.join(base_dir, "google_token.json")
        self._oauth_lock = threading.Lock()
        self._pending_oauth: Optional[Dict[str, Any]] = None

    def _client_credentials(self) -> Dict[str, str]:
        if not os.path.isfile(self.credentials_path):
            raise GoogleWorkspaceError(
                "Google OAuth is not configured. Add a Google Cloud Web OAuth client as google_credentials.json."
            )
        try:
            with open(self.credentials_path, "r", encoding="utf-8") as file:
                root = json.load(file)
        except (OSError, json.JSONDecodeError) as exc:
            raise GoogleWorkspaceError(f"Could not read Google OAuth credentials: {exc}") from exc

        client = root.get("web") if isinstance(root, dict) else None
        if not isinstance(client, dict):
            raise GoogleWorkspaceError(
                "Google credentials must be a Web application OAuth client with the local callback URI configured."
            )
        client_id = str(client.get("client_id") or "")
        client_secret = str(client.get("client_secret") or "")
        if not client_id or not client_secret:
            raise GoogleWorkspaceError("Google OAuth client credentials are missing client_id or client_secret.")
        if self.redirect_uri not in (client.get("redirect_uris") or []):
            raise GoogleWorkspaceError(
                f"Add {self.redirect_uri} to the OAuth client's authorized redirect URIs."
            )
        return {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": str(client.get("auth_uri") or self.OAUTH_AUTHORIZE_URL),
            "token_uri": str(client.get("token_uri") or self.OAUTH_TOKEN_URL),
        }

    def status(self) -> Dict[str, Any]:
        configured = os.path.isfile(self.credentials_path)
        connected = False
        email = None
        error = None
        if configured and os.path.isfile(self.token_path):
            try:
                profile = self._api_request("GET", f"{self.API_BASE}/profile")
                email = profile.get("emailAddress")
                if not email:
                    raise GoogleWorkspaceError("Google profile response did not include an email address.")
                connected = True
            except GoogleWorkspaceError as exc:
                error = str(exc)
        return {
            "configured": configured,
            "connected": connected,
            "email": email,
            "message": error or (
                "Connected to Google." if connected else
                "Google OAuth credentials are not configured." if not configured else
                "Connect a Google account to read Gmail and use Google Calendar."
            ),
        }

    def has_token(self) -> bool:
        return os.path.isfile(self.token_path)

    def begin_oauth(self) -> str:
        client = self._client_credentials()
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
        state = secrets.token_urlsafe(32)
        with self._oauth_lock:
            self._pending_oauth = {"state": state, "verifier": verifier, "created_at": time.time()}

        params = {
            "client_id": client["client_id"],
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{client['auth_uri']}?{urllib.parse.urlencode(params)}"

    def finish_oauth(self, code: str, state: str) -> str:
        with self._oauth_lock:
            pending = self._pending_oauth
            self._pending_oauth = None
        if (
            not pending
            or time.time() - pending["created_at"] > 600
            or not secrets.compare_digest(str(pending["state"]), str(state or ""))
        ):
            raise GoogleWorkspaceError("Google sign-in expired or the OAuth state did not match. Start the connection again.")
        if not code:
            raise GoogleWorkspaceError("Google did not return an authorization code.")

        client = self._client_credentials()
        token = self._post_form(client["token_uri"], {
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "code": code,
            "code_verifier": pending["verifier"],
            "grant_type": "authorization_code",
            "redirect_uri": self.redirect_uri,
        })
        if not token.get("access_token"):
            raise GoogleWorkspaceError("Google sign-in completed without an access token.")
        try:
            existing = self._read_token()
        except GoogleWorkspaceError:
            existing = {}
        if not token.get("refresh_token") and existing.get("refresh_token"):
            token["refresh_token"] = existing["refresh_token"]
        token["expires_at"] = time.time() + int(token.get("expires_in", 3600))
        self._save_token(token)
        return str(token.get("scope") or "")

    def disconnect(self) -> None:
        if not os.path.isfile(self.token_path):
            return
        revoke_error = None
        try:
            token = self._read_token()
            refresh_token = token.get("refresh_token")
            if refresh_token:
                try:
                    self._post_form("https://oauth2.googleapis.com/revoke", {"token": refresh_token})
                except GoogleWorkspaceError as exc:
                    revoke_error = exc
        finally:
            try:
                os.remove(self.token_path)
            except OSError as exc:
                raise GoogleWorkspaceError(f"Could not remove the local Google token: {exc}") from exc
        if revoke_error:
            raise GoogleWorkspaceError(
                f"Local Google access was removed, but Google could not revoke the token: {revoke_error}"
            ) from revoke_error

    def _read_token(self) -> Dict[str, Any]:
        try:
            with open(self.token_path, "r", encoding="utf-8") as file:
                token = json.load(file)
        except (OSError, json.JSONDecodeError) as exc:
            raise GoogleWorkspaceError(f"Could not read the local Google token: {exc}") from exc
        if not isinstance(token, dict):
            raise GoogleWorkspaceError("The local Google token file is invalid.")
        return token

    def _save_token(self, token: Dict[str, Any]) -> None:
        temp_path = self.token_path + ".tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as file:
                json.dump(token, file, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, self.token_path)
        except OSError as exc:
            raise GoogleWorkspaceError(f"Could not save the local Google token: {exc}") from exc

    def _access_token(self) -> str:
        token = self._read_token()
        try:
            expires_at = float(token.get("expires_at", 0))
        except (TypeError, ValueError) as exc:
            raise GoogleWorkspaceError("The local Google token has an invalid expiry time.") from exc
        if token.get("access_token") and expires_at > time.time() + 60:
            return str(token["access_token"])
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise GoogleWorkspaceError("Google authorization expired. Reconnect your Google account.")
        client = self._client_credentials()
        refreshed = self._post_form(client["token_uri"], {
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        })
        if not refreshed.get("access_token"):
            raise GoogleWorkspaceError("Google did not return a refreshed access token.")
        token.update(refreshed)
        token["refresh_token"] = refresh_token
        token["expires_at"] = time.time() + int(refreshed.get("expires_in", 3600))
        self._save_token(token)
        return str(token["access_token"])

    @staticmethod
    def _response_json(response: Any) -> Dict[str, Any]:
        try:
            return response.json() if response.content else {}
        except (ValueError, AttributeError) as exc:
            raise GoogleWorkspaceError("Google returned an invalid response.") from exc

    def _post_form(self, url: str, form: Dict[str, Any]) -> Dict[str, Any]:
        try:
            import requests
            response = requests.post(url, data=form, timeout=20)
        except Exception as exc:
            raise GoogleWorkspaceError(f"Could not reach Google authentication: {exc}") from exc
        data = self._response_json(response)
        if not response.ok:
            detail = data.get("error_description") or data.get("error") or response.reason
            raise GoogleWorkspaceError(f"Google authentication failed ({response.status_code}): {detail}")
        return data

    def _api_request(
        self,
        method: str,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        access_token = self._access_token()
        try:
            import requests
            response = requests.request(
                method,
                url,
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=25,
            )
        except Exception as exc:
            raise GoogleWorkspaceError(f"Could not reach Google: {exc}") from exc
        data = self._response_json(response)
        if not response.ok:
            error = data.get("error", {})
            detail = error.get("message") if isinstance(error, dict) else str(error)
            raise GoogleWorkspaceError(
                f"Google API request failed ({response.status_code}): {detail or response.reason}"
            )
        return data

    def list_gmail(self, max_results: int = 20) -> List[Dict[str, Any]]:
        count = max(1, min(50, int(max_results)))
        page = self._api_request(
            "GET",
            f"{self.API_BASE}/messages",
            params={"q": "in:inbox", "maxResults": count},
        )
        threads = []
        for item in page.get("messages", []):
            message_id = str(item.get("id") or "")
            if not message_id:
                continue
            metadata = self._api_request(
                "GET",
                f"{self.API_BASE}/messages/{urllib.parse.quote(message_id, safe='')}",
                params={
                    "format": "metadata",
                    "metadataHeaders": ["From", "Subject", "Date", "Message-ID", "References"],
                },
            )
            headers = {
                str(header.get("name", "")).lower(): str(header.get("value", ""))
                for header in metadata.get("payload", {}).get("headers", [])
            }
            sender_name, sender_email = parseaddr(headers.get("from", ""))
            threads.append({
                "id": message_id,
                "thread_id": str(metadata.get("threadId") or item.get("threadId") or ""),
                "sender_name": sender_name or sender_email or "Unknown sender",
                "email": sender_email,
                "subject": headers.get("subject") or "(No subject)",
                "date": headers.get("date") or "",
                "snippet": str(metadata.get("snippet") or ""),
                "last_message": str(metadata.get("snippet") or ""),
                "message_id": headers.get("message-id") or "",
                "references": headers.get("references") or "",
                "unread": "UNREAD" in metadata.get("labelIds", []),
            })
        return threads

    @staticmethod
    def _decode_body(data: str) -> str:
        padded = data + ("=" * (-len(data) % 4))
        try:
            return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
        except (ValueError, UnicodeEncodeError):
            return ""

    def get_gmail_message(self, message_id: str) -> Dict[str, Any]:
        if not message_id or not all(ch.isalnum() or ch in "_-" for ch in message_id):
            raise GoogleWorkspaceError("Invalid Gmail message ID.")
        message = self._api_request(
            "GET",
            f"{self.API_BASE}/messages/{urllib.parse.quote(message_id, safe='')}",
            params={"format": "full"},
        )
        headers = {
            str(header.get("name", "")).lower(): str(header.get("value", ""))
            for header in message.get("payload", {}).get("headers", [])
        }
        plain_body: Optional[str] = None
        html_body: Optional[str] = None

        def find_body(part: Dict[str, Any]) -> None:
            nonlocal plain_body, html_body
            mime_type = str(part.get("mimeType") or "").lower()
            data = part.get("body", {}).get("data")
            if data and mime_type in {"text/plain", "text/html"}:
                decoded = self._decode_body(str(data))
                if mime_type == "text/plain" and plain_body is None:
                    plain_body = decoded
                elif mime_type == "text/html" and html_body is None:
                    html_body = decoded
            for child in part.get("parts", []):
                find_body(child)

        find_body(message.get("payload", {}))
        sender_name, sender_email = parseaddr(headers.get("from", ""))
        return {
            "id": str(message.get("id") or message_id),
            "thread_id": str(message.get("threadId") or ""),
            "sender_name": sender_name or sender_email or "Unknown sender",
            "email": sender_email,
            "subject": headers.get("subject") or "(No subject)",
            "date": headers.get("date") or "",
            "body": (
                plain_body
                if plain_body is not None
                else self._html_to_text(html_body) if html_body else str(message.get("snippet") or "")
            )[:30000],
        }

    @staticmethod
    def _html_to_text(value: str) -> str:
        without_active_content = re.sub(
            r"(?is)<(script|style)\b.*?</\1\s*>", "", value
        )
        with_line_breaks = re.sub(
            r"(?i)<(?:br\s*/?|/(?:p|div|li|tr|h[1-6]))\s*>", "\n", without_active_content
        )
        return html.unescape(re.sub(r"<[^>]+>", "", with_line_breaks)).replace("\xa0", " ").strip()

    @staticmethod
    def _raw_message(
        recipient: str,
        subject: str,
        body: str,
        message_id: Optional[str] = None,
        references: Optional[str] = None,
    ) -> str:
        message = EmailMessage()
        message["To"] = recipient
        message["Subject"] = subject
        if message_id:
            message["In-Reply-To"] = message_id
            message["References"] = " ".join(filter(None, (references, message_id)))
        message.set_content(body)
        return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii").rstrip("=")

    def create_gmail_draft(
        self,
        recipient: str,
        subject: str,
        body: str,
        thread_id: Optional[str] = None,
        message_id: Optional[str] = None,
        references: Optional[str] = None,
    ) -> str:
        message: Dict[str, Any] = {"raw": self._raw_message(recipient, subject, body, message_id, references)}
        if thread_id:
            message["threadId"] = thread_id
        result = self._api_request(
            "POST",
            f"{self.API_BASE}/drafts",
            body={"message": message},
        )
        draft_id = str(result.get("id") or "")
        if not draft_id:
            raise GoogleWorkspaceError("Gmail did not return a draft ID.")
        return draft_id

    def update_gmail_draft(
        self,
        draft_id: str,
        recipient: str,
        subject: str,
        body: str,
        thread_id: Optional[str] = None,
        message_id: Optional[str] = None,
        references: Optional[str] = None,
    ) -> None:
        if not draft_id or not all(ch.isalnum() or ch in "_-" for ch in draft_id):
            raise GoogleWorkspaceError("Invalid Gmail draft ID.")
        message: Dict[str, Any] = {
            "raw": self._raw_message(recipient, subject, body, message_id, references)
        }
        if thread_id:
            message["threadId"] = thread_id
        self._api_request(
            "PUT",
            f"{self.API_BASE}/drafts/{urllib.parse.quote(draft_id, safe='')}",
            body={"id": draft_id, "message": message},
        )

    def send_gmail_draft(self, draft_id: str) -> Dict[str, Any]:
        if not draft_id or not all(ch.isalnum() or ch in "_-" for ch in draft_id):
            raise GoogleWorkspaceError("Invalid Gmail draft ID.")
        sent_message = self._api_request(
            "POST",
            f"{self.API_BASE}/drafts/send",
            body={"id": draft_id},
        )
        if not sent_message.get("id"):
            raise GoogleWorkspaceError("Gmail did not confirm the sent message ID.")
        return sent_message

    def discard_gmail_draft(self, draft_id: str) -> None:
        if not draft_id or not all(ch.isalnum() or ch in "_-" for ch in draft_id):
            raise GoogleWorkspaceError("Invalid Gmail draft ID.")
        self._api_request("DELETE", f"{self.API_BASE}/drafts/{urllib.parse.quote(draft_id, safe='')}")

    @staticmethod
    def _google_datetime(value: Dict[str, Any]) -> str:
        if value.get("date"):
            parsed = datetime.fromisoformat(str(value["date"]))
        elif value.get("dateTime"):
            raw = str(value["dateTime"]).replace("Z", "+00:00")
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo:
                parsed = parsed.astimezone().replace(tzinfo=None)
        else:
            raise GoogleWorkspaceError("Google Calendar returned an event without a start or end time.")
        return parsed.isoformat()

    @staticmethod
    def _calendar_event(event: Dict[str, Any]) -> Dict[str, Any]:
        event_id = str(event.get("id") or "")
        if not event_id:
            raise GoogleWorkspaceError("Google Calendar returned an event without an ID.")
        return {
            "id": f"gcal_{event_id}",
            "title": str(event.get("summary") or "(No title)"),
            "start": GoogleWorkspaceManager._google_datetime(event.get("start", {})),
            "end": GoogleWorkspaceManager._google_datetime(event.get("end", {})),
            "notes": str(event.get("description") or ""),
            "doc_link": str(event.get("htmlLink") or ""),
            "htmlLink": str(event.get("htmlLink") or ""),
            "status": "cancelled" if event.get("status") == "cancelled" else "confirmed",
            "created_at": str(event.get("created") or ""),
            "provider": "google",
        }

    @staticmethod
    def _google_event_datetime(value: datetime) -> str:
        local = value.astimezone() if value.tzinfo is None else value
        return local.isoformat()

    def list_calendar_events(self, scope: str = "all") -> List[Dict[str, Any]]:
        now = datetime.now().astimezone()
        params: Dict[str, Any] = {
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": 250,
        }
        if scope == "today":
            day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            params["timeMin"] = day_start.isoformat()
            params["timeMax"] = (day_start + timedelta(days=1)).isoformat()
        else:
            params["timeMin"] = now.isoformat()

        events: List[Dict[str, Any]] = []
        while True:
            page = self._api_request(
                "GET",
                f"{self.CALENDAR_API_BASE}/calendars/primary/events",
                params=params,
            )
            events.extend(self._calendar_event(event) for event in page.get("items", []))
            token = page.get("nextPageToken")
            if not token or len(events) >= 1000:
                break
            params["pageToken"] = token
        return events

    def create_calendar_event(
        self,
        title: str,
        start: datetime,
        end: datetime,
        notes: str = "",
    ) -> Dict[str, Any]:
        event = {
            "summary": title,
            "description": notes,
            "start": {"dateTime": self._google_event_datetime(start)},
            "end": {"dateTime": self._google_event_datetime(end)},
        }
        created = self._api_request(
            "POST",
            f"{self.CALENDAR_API_BASE}/calendars/primary/events",
            body=event,
        )
        return self._calendar_event(created)

    def move_calendar_event(self, event_id: str, start: datetime, end: datetime) -> Dict[str, Any]:
        raw_id = event_id.removeprefix("gcal_")
        if not raw_id or not all(ch.isalnum() or ch in "_-" for ch in raw_id):
            raise GoogleWorkspaceError("Invalid Google Calendar event ID.")
        updated = self._api_request(
            "PATCH",
            f"{self.CALENDAR_API_BASE}/calendars/primary/events/{urllib.parse.quote(raw_id, safe='')}",
            body={
                "start": {"dateTime": self._google_event_datetime(start)},
                "end": {"dateTime": self._google_event_datetime(end)},
            },
        )
        return self._calendar_event(updated)

    def delete_calendar_event(self, event_id: str) -> None:
        raw_id = event_id.removeprefix("gcal_")
        if not raw_id or not all(ch.isalnum() or ch in "_-" for ch in raw_id):
            raise GoogleWorkspaceError("Invalid Google Calendar event ID.")
        self._api_request(
            "DELETE",
            f"{self.CALENDAR_API_BASE}/calendars/primary/events/{urllib.parse.quote(raw_id, safe='')}",
        )
