import base64
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from aira_tools import CalendarManager, CommunicationManager
from google_workspace import GoogleWorkspaceError, GoogleWorkspaceManager


class GoogleWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write_credentials(self):
        path = os.path.join(self.temp_dir.name, "google_credentials.json")
        with open(path, "w", encoding="utf-8") as file:
            json.dump({
                "web": {
                    "client_id": "test-client",
                    "client_secret": "test-secret",
                    "redirect_uris": ["http://127.0.0.1:8000/api/google/oauth/callback"],
                }
            }, file)
        return path

    def test_oauth_uses_pkce_and_rejects_mismatched_state(self):
        self._write_credentials()
        manager = GoogleWorkspaceManager(self.temp_dir.name)

        url = manager.begin_oauth()
        params = parse_qs(urlparse(url).query)

        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["client_id"], ["test-client"])
        self.assertTrue(params["code_challenge"][0])
        with self.assertRaises(GoogleWorkspaceError):
            manager.finish_oauth("authorization-code", "wrong-state")

        valid_url = manager.begin_oauth()
        valid_state = parse_qs(urlparse(valid_url).query)["state"][0]
        with patch.object(manager, "_post_form", return_value={
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_in": 3600,
            "scope": "gmail.readonly",
        }):
            manager.finish_oauth("authorization-code", valid_state)
        with open(manager.token_path, "r", encoding="utf-8") as file:
            saved_token = json.load(file)
        self.assertEqual(saved_token["refresh_token"], "refresh-token")
        self.assertGreater(saved_token["expires_at"], 0)

    def test_google_draft_is_only_sent_after_approval_and_failed_send_is_retryable(self):
        workspace = Mock(spec=GoogleWorkspaceManager)
        workspace.has_token.return_value = True
        workspace.list_gmail.return_value = []
        workspace.create_gmail_draft.return_value = "draft-123"
        workspace.send_gmail_draft.side_effect = [
            GoogleWorkspaceError("temporary API error"),
            {"id": "sent-message-123"},
        ]
        comms = CommunicationManager(self.temp_dir.name, workspace)

        with patch.object(comms, "_compose_body", return_value="Hello Alex,\\n\\nDesign review update."), patch(
            "aira_tools.webbrowser.open", return_value=True
        ) as open_browser:
            result = comms.start_or_reply_draft(
                "send email to alex@example.com about design review",
                user_name="Shilpa",
            )

            self.assertEqual(result["details"]["google_draft_id"], "draft-123")
            workspace.send_gmail_draft.assert_not_called()
            open_browser.assert_not_called()

            failed_send = comms.handle_draft_confirmation("yes")
            self.assertEqual(failed_send["task_type"], "email")
            self.assertEqual(comms.active_draft["google_draft_id"], "draft-123")
            self.assertEqual(comms.tasks_store.load(), [])

            successful_send = comms.handle_draft_confirmation("yes")
            open_browser.assert_called_once()

        self.assertEqual(successful_send["details"]["status"], "sent")
        self.assertEqual(successful_send["details"]["gmail_message_id"], "sent-message-123")
        self.assertIsNone(comms.active_draft)
        self.assertEqual(len(comms.tasks_store.load()), 1)

    def test_unconnected_email_opens_gmail_composer_and_does_not_claim_sent(self):
        comms = CommunicationManager(self.temp_dir.name)
        with patch.object(comms, "_compose_body", return_value="Hello Alex,\\n\\nI will be late."), patch(
            "aira_tools.webbrowser.open", return_value=True
        ) as open_browser:
            draft_result = comms.start_or_reply_draft(
                "send email to alex@example.com saying I will be late",
                user_name="Shilpa",
            )

            draft = draft_result["details"]
            gmail_url = draft["gmail_url"]
            params = parse_qs(urlparse(gmail_url).query)
            self.assertEqual(urlparse(gmail_url).netloc, "mail.google.com")
            self.assertEqual(params["to"], ["alex@example.com"])
            self.assertEqual(params["su"], ["I will be late"])
            open_browser.assert_not_called()

            result = comms.handle_draft_confirmation("yes")
            open_browser.assert_called_once_with(gmail_url, new=2)

        self.assertEqual(result["details"]["status"], "opened_in_gmail")
        self.assertIn("Click Send in Gmail", result["feedback"])
        self.assertNotEqual(result["details"]["status"], "sent")

    def test_reads_gmail_html_as_plain_text_without_active_markup(self):
        manager = GoogleWorkspaceManager(self.temp_dir.name)
        body_data = base64.urlsafe_b64encode(
            b"<p>Hello&nbsp;Shilpa</p><script>ignore this</script>"
        ).decode("ascii").rstrip("=")
        message = {
            "id": "message-123",
            "threadId": "thread-123",
            "payload": {
                "mimeType": "text/html",
                "headers": [
                    {"name": "From", "value": "Alex <alex@example.com>"},
                    {"name": "Subject", "value": "Project update"},
                ],
                "body": {"data": body_data},
            },
        }
        with patch.object(manager, "_api_request", return_value=message):
            result = manager.get_gmail_message("message-123")

        self.assertEqual(result["sender_name"], "Alex")
        self.assertEqual(result["subject"], "Project update")
        self.assertEqual(result["body"], "Hello Shilpa")

    def test_calendar_keeps_local_events_and_routes_google_event_changes(self):
        workspace = Mock(spec=GoogleWorkspaceManager)
        workspace.has_token.return_value = True
        start = datetime.now() + timedelta(days=3)
        google_event = {
            "id": "gcal_google-event",
            "title": "Google event",
            "start": start.isoformat(),
            "end": (start + timedelta(minutes=30)).isoformat(),
            "status": "confirmed",
            "provider": "google",
        }
        workspace.list_calendar_events.return_value = [google_event]
        workspace.create_calendar_event.return_value = {
            **google_event,
            "id": "gcal_created-event",
            "title": "New event",
        }
        workspace.move_calendar_event.return_value = {
            **google_event,
            "start": (start + timedelta(hours=1)).isoformat(),
        }
        calendar = CalendarManager(self.temp_dir.name, workspace)
        local_event = {
            "id": "local-event",
            "title": "Local event",
            "start": start.isoformat(),
            "end": (start + timedelta(minutes=30)).isoformat(),
            "status": "confirmed",
        }
        calendar.cal_store.save([local_event])

        events = calendar.list_events("all")
        self.assertEqual({event["id"] for event in events}, {"local-event", "gcal_google-event"})

        created = calendar.create_event("New event", start + timedelta(days=1))
        self.assertFalse(created["conflict"])
        workspace.create_calendar_event.assert_called_once()
        self.assertEqual(calendar.cal_store.load(), [local_event])

        move = calendar.confirm_move({
            "move_target_id": "gcal_google-event",
            "new_start": (start + timedelta(hours=1)).isoformat(),
            "new_end": (start + timedelta(hours=1, minutes=30)).isoformat(),
        })
        self.assertEqual(move["status"], "ok")
        workspace.move_calendar_event.assert_called_once()

        deleted = calendar.delete_event("gcal_google-event")
        self.assertEqual(deleted["status"], "ok")
        workspace.delete_calendar_event.assert_called_once_with("gcal_google-event")
        self.assertEqual(calendar.cal_store.load(), [local_event])


if __name__ == "__main__":
    unittest.main()
