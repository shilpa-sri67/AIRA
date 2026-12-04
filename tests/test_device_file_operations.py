import os
import tempfile
import unittest
from unittest.mock import patch

import aira_tools
from aira_tools import DeviceSystemManager


class DeviceFileOperationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace = os.path.join(self.temp_dir.name, "AIRA")
        self.incoming = os.path.join(self.workspace, "Incoming")
        os.makedirs(self.incoming)
        self.device = DeviceSystemManager(self.workspace)
        self.source = os.path.join(self.incoming, "report.txt")
        with open(self.source, "w", encoding="utf-8") as file:
            file.write("report")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_move_is_limited_to_allowed_folders_and_does_not_overwrite(self):
        outside = os.path.join(self.temp_dir.name, "outside.txt")
        with open(outside, "w", encoding="utf-8") as file:
            file.write("outside")

        rejected = self.device.move_file(outside, "AIRA Workspace")
        self.assertFalse(rejected["success"])
        self.assertTrue(os.path.isfile(outside))

        pending = self.device.move_file(self.source, "AIRA Workspace")
        self.assertTrue(pending["needs_confirm"])
        self.assertTrue(os.path.isfile(self.source))

        moved = self.device.move_file(self.source, "AIRA Workspace", confirmed=True)
        self.assertTrue(moved["success"])
        self.assertTrue(os.path.isfile(os.path.join(self.workspace, "report.txt")))

        collision_source = os.path.join(self.incoming, "collision.txt")
        collision_target = os.path.join(self.workspace, "collision.txt")
        with open(collision_source, "w", encoding="utf-8") as file:
            file.write("source")
        with open(collision_target, "w", encoding="utf-8") as file:
            file.write("target")
        collision = self.device.move_file(collision_source, self.workspace, confirmed=True)
        self.assertFalse(collision["success"])
        self.assertTrue(os.path.isfile(collision_source))

    def test_delete_requires_confirmation_and_uses_recycle_bin(self):
        with patch.object(self.device, "_send_to_recycle_bin") as recycle:
            pending = self.device.delete_file(self.source)
            self.assertTrue(pending["needs_confirm"])
            recycle.assert_not_called()

            deleted = self.device.delete_file(self.source, confirmed=True)
            self.assertTrue(deleted["success"])
            recycle.assert_called_once_with(os.path.realpath(self.source))

    def test_file_open_and_app_launch_reject_unlisted_targets(self):
        outside = os.path.join(self.temp_dir.name, "outside.txt")
        with open(outside, "w", encoding="utf-8") as file:
            file.write("outside")

        self.assertFalse(self.device.open_file_by_path(outside)["success"])
        self.assertFalse(self.device.open_file_by_path(self.source + "\0invalid")["success"])
        self.assertFalse(self.device.open_allowlisted_target("unknown utility")["success"])
        self.assertFalse(self.device.open_allowlisted_target("https://[")["success"])
        self.assertFalse(self.device.close_allowlisted_app("explorer")["success"])

        with patch.object(self.device, "open_target", return_value={"success": True}) as launch:
            self.device.open_allowlisted_target("Google Chrome")
        launch.assert_called_once_with("chrome")

        with patch.object(self.device, "_index_start_menu_apps", return_value={"unrelated mail utility": "app.lnk"}), patch.object(
            self.device, "_index_start_apps", return_value={"unrelated mail utility": ("Unrelated Mail Utility", "app.id")}
        ):
            self.assertFalse(self.device.open_allowlisted_target("Outlook")["success"])

    def test_spotify_chatgpt_and_whatsapp_open_to_expected_destinations(self):
        with patch.object(self.device, "_index_start_menu_apps", return_value={}), patch.object(
            self.device, "_index_start_apps", return_value={"spotify": ("Spotify", "spotify.appid")}
        ), patch.object(aira_tools.subprocess, "Popen") as launch:
            spotify = self.device.open_allowlisted_target("Spotify")
            chatgpt = self.device.open_allowlisted_target("ChatGPT")
            whatsapp = self.device.open_allowlisted_target("WhatsApp")

        self.assertTrue(spotify["success"])
        self.assertEqual(launch.call_args_list[0].args[0], ["explorer.exe", "shell:AppsFolder\\spotify.appid"])
        self.assertEqual(chatgpt["url"], "https://chatgpt.com")
        self.assertEqual(whatsapp["url"], "https://web.whatsapp.com")

        with patch.object(self.device, "_index_start_menu_apps", return_value={}), patch.object(
            self.device, "_index_start_apps", return_value={}
        ), patch.object(aira_tools.os, "startfile") as open_url:
            fallback = self.device.open_allowlisted_target("Spotify")
        self.assertTrue(fallback["success"])
        self.assertEqual(fallback["url"], "https://open.spotify.com")
        open_url.assert_called_once_with("https://open.spotify.com")

if __name__ == "__main__":
    unittest.main()
