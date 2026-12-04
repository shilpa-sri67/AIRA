import json
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from aira_tools import TodoListManager, TodoStoreError
from aira_orchestrator import AiraOrchestrator
from spotify_playback import SpotifyPlaybackError, SpotifyPlaybackManager


class TodoListTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.manager = TodoListManager(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_todos_persist_and_support_complete_undo_and_delete(self):
        todo = self.manager.add_todo("  Buy   groceries  ")
        pending = self.manager.add_todo("Call the dentist")
        self.assertEqual(todo["title"], "Buy groceries")
        self.assertFalse(todo["completed"])

        completed = self.manager.set_completed(todo["id"], True)
        self.assertTrue(completed["completed"])
        self.assertIsNotNone(completed["completed_at"])
        self.assertEqual(
            [item["title"] for item in self.manager.list_todos()],
            ["Call the dentist", "Buy groceries"],
        )

        undone = self.manager.set_completed(todo["id"], False)
        self.assertFalse(undone["completed"])
        self.assertIsNone(undone["completed_at"])
        self.assertTrue(self.manager.delete_todo(todo["id"]))
        self.assertTrue(self.manager.delete_todo(pending["id"]))
        self.assertEqual(self.manager.list_todos(), [])

    def test_corrupt_storage_is_reported_instead_of_returning_empty_list(self):
        with open(self.manager.path, "w", encoding="utf-8") as file:
            file.write("{invalid json")
        with self.assertRaises(TodoStoreError):
            self.manager.list_todos()

    def test_chat_add_list_and_complete_todos(self):
        orchestrator = AiraOrchestrator(self.temp_dir.name, Mock(), Mock())

        added = orchestrator.process("add buy groceries to my to-do list")
        self.assertEqual(added["task_type"], "todo")
        self.assertEqual(added["details"]["todo"]["title"], "buy groceries")

        listed = orchestrator.process("show my to-do list")
        self.assertIn("buy groceries", listed["feedback"])

        completed = orchestrator.process("complete task buy groceries")
        self.assertEqual(completed["details"]["action"], "completed")
        self.assertTrue(completed["details"]["todo"]["completed"])


class SpotifyPlaybackTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.manager = SpotifyPlaybackManager(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_pkce_connection_rejects_bad_state_and_saves_tokens(self):
        self.manager.set_client_id("test-client-id")
        url = self.manager.begin_oauth()
        params = parse_qs(urlparse(url).query)
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["client_id"], ["test-client-id"])
        self.assertEqual(params["redirect_uri"], [self.manager.REDIRECT_URI])

        with self.assertRaises(SpotifyPlaybackError):
            self.manager.finish_oauth("authorization-code", "wrong-state")

        valid_state = parse_qs(urlparse(self.manager.begin_oauth()).query)["state"][0]
        with patch.object(self.manager, "_post_form", return_value={
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_in": 3600,
        }):
            self.manager.finish_oauth("authorization-code", valid_state)

        self.assertTrue(self.manager.status()["connected"])
        with open(self.manager.token_path, "r", encoding="utf-8") as file:
            saved = json.load(file)
        self.assertEqual(saved["refresh_token"], "refresh-token")
        self.assertGreater(saved["expires_at"], 0)

    def test_play_searches_track_and_starts_it_on_an_available_device(self):
        self.manager.set_client_id("test-client-id")
        with open(self.manager.token_path, "w", encoding="utf-8") as file:
            json.dump({"access_token": "access-token", "expires_at": 9999999999}, file)
        responses = {
            "/search?q=Levitating&type=track&limit=5": {
                "tracks": {"items": [{
                    "name": "Levitating",
                    "uri": "spotify:track:123",
                    "artists": [{"name": "Dua Lipa"}],
                    "album": {"name": "Future Nostalgia"},
                    "external_urls": {"spotify": "https://open.spotify.com/track/123"},
                }]}
            },
            "/me/player/devices": {
                "devices": [{"id": "device-1", "name": "Desktop", "is_active": True}]
            },
        }

        with patch.object(self.manager, "_api_request", side_effect=lambda method, path, body=None: (
            {} if method == "PUT" else responses[path]
        )) as request:
            result = self.manager.play_track("Levitating")

        self.assertEqual(result["track"], "Levitating")
        self.assertIn("Playing Levitating by Dua Lipa", result["feedback"])
        self.assertEqual(request.call_args_list[-1].args, (
            "PUT",
            "/me/player/play?device_id=device-1",
            {"uris": ["spotify:track:123"]},
        ))

    def test_chat_routes_spotify_playback_and_surfaces_setup_errors(self):
        orchestrator = AiraOrchestrator(self.temp_dir.name, Mock(), Mock())
        with patch.object(orchestrator.spotify, "play_track", return_value={
            "type": "spotify_playback",
            "success": True,
            "feedback": "Playing Levitating on Spotify.",
        }) as play_track:
            result = orchestrator.process("play Levitating on Spotify")
        play_track.assert_called_once_with("Levitating")
        self.assertEqual(result["task_type"], "spotify_playback")

        with patch.object(orchestrator.spotify, "play_track", side_effect=SpotifyPlaybackError("Connect Spotify first.")):
            failed = orchestrator.process("play Levitating on Spotify")
        self.assertIn("Connect Spotify first", failed["feedback"])


if __name__ == "__main__":
    unittest.main()
